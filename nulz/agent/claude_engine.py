"""Claude Code CLI engine adapter over `claude --input-format stream-json --output-format stream-json`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any

from tools.can_dashboard.agent.cli_discovery import (
    build_cli_command,
    build_subprocess_env,
    resolve_engine_binary,
    resolve_engine_binary_info,
    spawn_cli_process,
    terminate_process_tree,
)
from tools.can_dashboard.agent.engine import (
    CompactionResult,
    EngineConfig,
    EngineError,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
    McpServerEndpoint,
    is_tool_allowed_by_policy,
    looks_like_missing_thread,
    parse_tool_permission_request,
)
from tools.can_dashboard.agent.types import ContextUsage, ModelCatalog, ModelOption

READ_ONLY_DISALLOWED = "Bash,Edit,Write,NotebookEdit"
MCP_ONLY_DISALLOWED = "Bash,Edit,Write,NotebookEdit,Read,Glob,Grep,WebFetch,WebSearch"


def _write_mcp_config_file(
    mcp_servers: tuple[McpServerEndpoint, ...],
) -> tuple[Path, CallableCleanup]:
    fd, tmp_name = tempfile.mkstemp(prefix="vq-claude-mcp-", suffix=".json")
    path = Path(tmp_name)
    doc: dict[str, Any] = {"mcpServers": {}}
    for ep in mcp_servers:
        doc["mcpServers"][ep.name] = {
            "type": "http",
            "url": ep.url,
            "headers": {"Authorization": f"Bearer {ep.bearer_token}"},
        }
    if sys.platform != "win32":
        os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)

    def _cleanup() -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    return path, _cleanup


CallableCleanup = Any


def _extract_model_usage(result_event: dict[str, Any]) -> ContextUsage | None:
    model_usage = result_event.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        first = next(iter(model_usage.values()))
        if isinstance(first, dict):
            inp = int(first.get("inputTokens", 0) or 0)
            out = int(first.get("outputTokens", 0) or 0)
            cache_read = int(first.get("cacheReadInputTokens", 0) or 0)
            cache_create = int(first.get("cacheCreationInputTokens", 0) or 0)
            window = int(first.get("contextWindow", 0) or 0)
            used = inp + cache_read + cache_create + out
            return ContextUsage(
                used_tokens=used,
                window_tokens=window,
                input_tokens=inp,
                output_tokens=out,
                cached_tokens=cache_read,
                source="claude",
            )
    usage = result_event.get("usage")
    if isinstance(usage, dict):
        inp = int(usage.get("input_tokens", 0) or 0)
        out = int(usage.get("output_tokens", 0) or 0)
        cached = int(usage.get("cache_read_input_tokens", 0) or 0)
        return ContextUsage(
            used_tokens=inp + cached + out,
            window_tokens=int(usage.get("context_window", 200_000) or 200_000),
            input_tokens=inp,
            output_tokens=out,
            cached_tokens=cached,
            source="claude",
        )
    return None


class ClaudeEngine:
    """Claude Code CLI adapter using bidirectional stream-json over stdio."""

    engine_name = "claude"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_proc = None
        self._cancel_event = threading.Event()

    def _build_args(
        self,
        config: EngineConfig,
        *,
        mcp_config_path: Path | None,
        thread_id: str | None,
        system_prompt: str,
        read_only: bool,
    ) -> list[str]:
        args = [
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
        ]
        if config.model:
            args.extend(["--model", config.model])
        if thread_id:
            args.extend(["--resume", thread_id])
        if system_prompt:
            args.extend(["--append-system-prompt", system_prompt])
        if mcp_config_path is not None:
            args.extend(["--mcp-config", str(mcp_config_path)])
            if config.mcp_scope == "dashboard_only":
                args.append("--strict-mcp-config")
        if config.cli_tool_policy == "mcp_only":
            args.extend(["--disallowedTools", MCP_ONLY_DISALLOWED])
        elif config.cli_tool_policy == "read_only" or read_only:
            args.extend(["--disallowedTools", READ_ONLY_DISALLOWED])
        return args

    def _write_json(self, proc, payload: dict[str, Any]) -> None:
        if proc.stdin is None or proc.poll() is not None:
            return
        raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        proc.stdin.write(raw)
        proc.stdin.flush()

    def list_models(self, config: EngineConfig) -> ModelCatalog:
        resolved = resolve_engine_binary_info(
            self.engine_name, configured_path=config.binary_override
        )
        if resolved is None:
            raise EngineError(
                "Claude CLI binary ('claude') was not found. Configure its path in Agent Settings."
            )
        binary = resolved.path
        binary_source = resolved.source
        args = [
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        cmd = build_cli_command(binary, args)
        env = build_subprocess_env(extra_env=config.extra_env)
        proc = spawn_cli_process(cmd, cwd=config.cwd, env=env)
        models: list[ModelOption] = []
        default_model = ""
        try:
            self._write_json(
                proc,
                {
                    "type": "control_request",
                    "request_id": "init-1",
                    "request": {"subtype": "initialize"},
                },
            )
            self._write_json(
                proc,
                {
                    "type": "control_request",
                    "request_id": "models-1",
                    "request": {"subtype": "supported_models"},
                },
            )
            deadline = time.monotonic() + 15.0
            assert proc.stdout is not None
            while time.monotonic() < deadline:
                line = proc.stdout.readline()
                if not line:
                    break
                try:
                    ev = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("type") == "control_response":
                    resp = ev.get("response") or {}
                    req_id = resp.get("request_id") or ev.get("request_id")
                    inner = resp.get("response") if isinstance(resp.get("response"), dict) else resp
                    raw_models = (
                        inner.get("models")
                        or inner.get("supported_models")
                        or (inner if isinstance(inner, list) else None)
                    )
                    if isinstance(raw_models, list) and (req_id == "models-1" or raw_models):
                        for item in raw_models:
                            if not isinstance(item, dict):
                                continue
                            mid = str(item.get("value") or item.get("id") or item.get("model") or "").strip()
                            if not mid:
                                continue
                            name = str(item.get("displayName") or item.get("name") or mid)
                            ctx = item.get("contextWindow") or item.get("context_window") or 200_000
                            efforts = tuple(
                                str(e) for e in (item.get("efforts") or item.get("supportedEfforts") or ())
                            )
                            models.append(
                                ModelOption(
                                    id=mid,
                                    name=name,
                                    context_window=int(ctx),
                                    efforts=efforts,
                                    supports_images=True,
                                )
                            )
                        if models:
                            default_model = models[0].id
                        break
        finally:
            terminate_process_tree(proc)

        return ModelCatalog(
            engine=self.engine_name,
            models=tuple(models),
            default_model=default_model,
            binary_path=binary,
            binary_source=binary_source,
        )

    def run_turn(
        self,
        config: EngineConfig,
        request: EngineTurnRequest,
        callbacks: EngineTurnCallbacks | None = None,
    ) -> EngineTurnResult:
        cb = callbacks or EngineTurnCallbacks()
        self._cancel_event.clear()
        binary = resolve_engine_binary(
            self.engine_name, configured_path=config.binary_override
        )
        if not binary:
            raise EngineError(
                "Claude CLI binary ('claude') was not found. Configure its path in Agent Settings."
            )

        mcp_path: Path | None = None
        cleanup = lambda: None
        if request.mcp_servers:
            mcp_path, cleanup = _write_mcp_config_file(request.mcp_servers)

        args = self._build_args(
            config,
            mcp_config_path=mcp_path,
            thread_id=request.thread_id,
            system_prompt=request.system_prompt,
            read_only=request.read_only,
        )
        cmd = build_cli_command(binary, args)
        env = build_subprocess_env(extra_env=config.extra_env)
        proc = spawn_cli_process(cmd, cwd=config.cwd, env=env)
        with self._lock:
            self._active_proc = proc

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        session_id: str | None = request.thread_id
        usage: ContextUsage | None = None
        error_msg: str | None = None
        stopped = False
        last_activity = [time.monotonic()]
        done = threading.Event()
        stderr_lines: list[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    stderr_lines.append(line)

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        def _reader() -> None:
            nonlocal session_id, usage, error_msg, stopped
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    last_activity[0] = time.monotonic()
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    ev_type = ev.get("type")
                    if ev.get("session_id"):
                        session_id = str(ev["session_id"])

                    if ev_type == "control_request":
                        req_id = ev.get("request_id")
                        req_body = ev.get("request") or {}
                        subtype = req_body.get("subtype")
                        if subtype == "can_use_tool":
                            t_name = str(req_body.get("tool_name") or req_body.get("toolName") or "")
                            mcp_names = tuple(ep.name for ep in request.mcp_servers)
                            allowed = is_tool_allowed_by_policy(
                                t_name,
                                config.cli_tool_policy,
                                read_only_turn=request.read_only,
                                known_mcp_tools=request.known_mcp_tools,
                                mcp_server_names=mcp_names,
                            )
                            deny_msg = f"Tool {t_name!r} blocked by cli_tool_policy={config.cli_tool_policy!r}"
                            if not allowed and request.on_permission_request is not None and not request.read_only:
                                perm_req = parse_tool_permission_request(
                                    tool_name=t_name,
                                    raw_input=req_body.get("input"),
                                    known_mcp_tools=request.known_mcp_tools,
                                    mcp_server_names=mcp_names,
                                )
                                can_prompt = (
                                    config.cli_tool_policy != "mcp_only"
                                    or (perm_req.is_mcp and config.mcp_scope == "inherit_harness")
                                )
                                if can_prompt:
                                    decision = request.on_permission_request(perm_req)
                                    allowed = bool(decision.allowed)
                                    if not allowed and decision.note:
                                        deny_msg = decision.note
                            self._write_json(
                                proc,
                                {
                                    "type": "control_response",
                                    "response": {
                                        "subtype": "success",
                                        "request_id": req_id,
                                        "response": {
                                            "behavior": "allow" if allowed else "deny",
                                            "message": (
                                                "Allowed by dashboard policy"
                                                if allowed
                                                else deny_msg
                                            ),
                                        },
                                    },
                                },
                            )
                    elif ev_type == "stream_event":
                        inner = ev.get("event") or {}
                        if inner.get("type") == "content_block_delta":
                            delta = inner.get("delta") or {}
                            if delta.get("type") == "text_delta" and delta.get("text"):
                                chunk = str(delta["text"])
                                text_parts.append(chunk)
                                cb.on_text_delta(chunk)
                            elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                                chunk = str(delta["thinking"])
                                thinking_parts.append(chunk)
                                cb.on_thinking_delta(chunk)
                    elif ev_type == "assistant":
                        msg = ev.get("message") or {}
                        if not text_parts and isinstance(msg.get("content"), list):
                            for blk in msg["content"]:
                                if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                                    chunk = str(blk["text"])
                                    text_parts.append(chunk)
                                    cb.on_text_delta(chunk)
                    elif ev_type == "result":
                        parsed_usage = _extract_model_usage(ev)
                        if parsed_usage is not None:
                            usage = parsed_usage
                            cb.on_context_usage(parsed_usage)
                        if ev.get("is_error"):
                            error_msg = str(ev.get("result") or ev.get("error") or "Claude CLI error")
                        else:
                            res_text = ev.get("result")
                            if isinstance(res_text, str) and res_text and not text_parts:
                                text_parts.append(res_text)
                                cb.on_text_delta(res_text)
                        done.set()
                        break
            finally:
                done.set()

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()

        try:
            content_blocks: list[dict[str, Any]] = [{"type": "text", "text": request.prompt}]
            for img in request.images:
                if img.base64_data:
                    content_blocks.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": img.mime_type or "image/png",
                                "data": img.base64_data,
                            },
                        }
                    )
            self._write_json(
                proc,
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": content_blocks if len(content_blocks) > 1 else request.prompt,
                    },
                },
            )
            while not done.is_set():
                if self._cancel_event.is_set():
                    stopped = True
                    break
                if request.is_waiting_for_user():
                    last_activity[0] = time.monotonic()
                elif time.monotonic() - last_activity[0] > request.idle_timeout_s:
                    raise EngineError(
                        f"Claude CLI idle timeout after {request.idle_timeout_s:.0f}s."
                    )
                done.wait(timeout=0.1)
        finally:
            with self._lock:
                self._active_proc = None
            terminate_process_tree(proc)
            cleanup()

        if error_msg:
            raise EngineError(
                error_msg,
                recoverable_thread=bool(request.thread_id) and looks_like_missing_thread(error_msg),
            )
        if not text_parts and not stopped and proc.returncode not in (0, None):
            tail = "\n".join(stderr_lines[-8:])
            raise EngineError(
                f"Claude CLI exited with code {proc.returncode}: {tail}",
                recoverable_thread=bool(request.thread_id) and looks_like_missing_thread(tail),
            )

        return EngineTurnResult(
            text="".join(text_parts),
            thinking="".join(thinking_parts),
            thread_id=session_id,
            context_usage=usage,
            stopped=stopped,
        )

    def compact(
        self,
        config: EngineConfig,
        *,
        thread_id: str | None,
        mcp_servers: tuple[McpServerEndpoint, ...] = (),
        system_prompt: str = "",
        current_usage: ContextUsage | None = None,
    ) -> CompactionResult:
        if not thread_id:
            return CompactionResult(ok=False, detail="No active Claude session to compact.")
        result = self.run_turn(
            config,
            EngineTurnRequest(
                prompt="/compact",
                system_prompt=system_prompt,
                thread_id=thread_id,
                mcp_servers=mcp_servers,
                read_only=True,
                idle_timeout_s=120.0,
            ),
        )
        return CompactionResult(
            ok=not result.stopped,
            thread_id=result.thread_id or thread_id,
            summary=result.text,
            before_usage=current_usage,
            after_usage=result.context_usage,
            detail="Claude session compacted via /compact.",
        )

    def cancel(self) -> None:
        self._cancel_event.set()
        with self._lock:
            proc = self._active_proc
        if proc is not None and proc.poll() is None:
            try:
                self._write_json(
                    proc,
                    {
                        "type": "control_request",
                        "request_id": "interrupt-1",
                        "request": {"subtype": "interrupt"},
                    },
                )
            except OSError:
                pass
            terminate_process_tree(proc, grace_s=0.5)

    def close(self) -> None:
        self.cancel()
