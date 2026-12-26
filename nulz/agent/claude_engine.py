"""Claude Code CLI engine adapter over `claude --input-format stream-json --output-format`."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.agent.cli_discovery import (
    build_cli_command,
    build_subprocess_env,
    command_has_cmd_unsafe_args,
    resolve_engine_binary,
    resolve_engine_binary_info,
    spawn_cli_process,
    terminate_process_tree,
)
from nulz.agent.engine import (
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
from nulz.agent.types import ContextUsage, ModelCatalog, ModelOption

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable

READ_ONLY_DISALLOWED = "Bash,Edit,Write,NotebookEdit"
MCP_ONLY_DISALLOWED = "Bash,Edit,Write,NotebookEdit,Read,Glob,Grep,WebFetch,WebSearch"

CallableCleanup = Any


def _noop() -> None:
    return None


def _write_mcp_config_file(
    mcp_servers: tuple[McpServerEndpoint, ...],
) -> tuple[Path, Callable[[], None]]:
    fd, tmp_name = tempfile.mkstemp(prefix="nulz-claude-mcp-", suffix=".json")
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
        with suppress(OSError):
            path.unlink(missing_ok=True)

    return path, _cleanup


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
            return ContextUsage(
                used_tokens=inp + cache_read + cache_create + out,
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


def _parse_claude_models_response(ev: dict[str, Any]) -> list[ModelOption] | None:
    if ev.get("type") != "control_response":
        return None
    raw_resp = ev.get("response")
    resp: dict[str, Any] = raw_resp if isinstance(raw_resp, dict) else {}
    req_id = resp.get("request_id") or ev.get("request_id")
    nested = resp.get("response")
    if isinstance(nested, dict):
        raw_models: Any = nested.get("models") or nested.get("supported_models")
    elif isinstance(nested, list):
        raw_models = nested
    else:
        raw_models = resp.get("models") or resp.get("supported_models")
    if not isinstance(raw_models, list) or not (req_id == "models-1" or raw_models):
        return None
    models: list[ModelOption] = []
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("value") or item.get("id") or item.get("model") or "").strip()
        if not mid:
            continue
        name = str(item.get("displayName") or item.get("name") or mid)
        ctx = item.get("contextWindow") or item.get("context_window") or 200_000
        efforts = tuple(str(e) for e in (item.get("efforts") or item.get("supportedEfforts") or ()))
        models.append(
            ModelOption(
                id=mid,
                name=name,
                context_window=int(ctx),
                efforts=efforts,
                supports_images=True,
            )
        )
    return models


@dataclass
class _ClaudeTurnState:
    session_id: str | None
    callbacks: EngineTurnCallbacks
    text_parts: list[str] = field(default_factory=list)
    thinking_parts: list[str] = field(default_factory=list)
    usage: ContextUsage | None = None
    error_msg: str | None = None
    stopped: bool = False
    last_activity: float = field(default_factory=time.monotonic)
    done: threading.Event = field(default_factory=threading.Event)


def _validate_claude_command(binary: str, cmd: list[str]) -> None:
    if command_has_cmd_unsafe_args(cmd):
        raise EngineError(
            f"Claude CLI '{binary}' is a Windows .cmd/.bat wrapper that could not be "
            "unwrapped to a direct Node.js entrypoint (either the wrapper format is "
            "unsupported, such as a custom or environment-mutating shim, or node.exe "
            "was not found on PATH); cmd.exe truncates multi-line --append-system-prompt "
            "arguments. Install the native claude.exe binary or configure a supported "
            "Node.js entrypoint in Agent Settings."
        )


def _drain_stderr_lines(
    proc: subprocess.Popen[bytes],
    stderr_lines: list[str],
) -> None:
    if proc.stderr is None:
        return
    for raw in proc.stderr:
        line = raw.decode("utf-8", errors="replace").rstrip()
        if line:
            stderr_lines.append(line)


class ClaudeEngine:
    """Claude Code CLI adapter using bidirectional stream-json over stdio."""

    engine_name = "claude"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_proc: subprocess.Popen[bytes] | None = None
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
        if thread_id is not None and thread_id:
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

    def _write_json(self, proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> None:
        if proc.stdin is None or proc.poll() is not None:
            return
        raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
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
        env = build_subprocess_env(extra_env=config.extra_env)
        cmd = build_cli_command(binary, args, env=env)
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
            stdout = proc.stdout
            while stdout is not None and time.monotonic() < deadline:
                line = stdout.readline()
                if not line:
                    break
                try:
                    ev = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                parsed = _parse_claude_models_response(ev)
                if parsed is not None:
                    models = parsed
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

    def _handle_can_use_tool(
        self,
        proc: subprocess.Popen[bytes],
        ev: dict[str, Any],
        config: EngineConfig,
        request: EngineTurnRequest,
    ) -> None:
        req_id = ev.get("request_id")
        raw_body = ev.get("request")
        req_body: dict[str, Any] = raw_body if isinstance(raw_body, dict) else {}
        if req_body.get("subtype") != "can_use_tool":
            return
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
            can_prompt = config.cli_tool_policy != "mcp_only" or (
                perm_req.is_mcp and config.mcp_scope == "inherit_harness"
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
                        "message": "Allowed by dashboard policy" if allowed else deny_msg,
                    },
                },
            },
        )

    def _handle_content_block_delta(self, ev: dict[str, Any], state: _ClaudeTurnState) -> None:
        inner = ev.get("event")
        if not isinstance(inner, dict) or inner.get("type") != "content_block_delta":
            return
        delta = inner.get("delta")
        if not isinstance(delta, dict):
            return
        if delta.get("type") == "text_delta" and delta.get("text"):
            chunk = str(delta["text"])
            state.text_parts.append(chunk)
            state.callbacks.on_text_delta(chunk)
        elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
            chunk = str(delta["thinking"])
            state.thinking_parts.append(chunk)
            state.callbacks.on_thinking_delta(chunk)

    def _handle_assistant_event(self, ev: dict[str, Any], state: _ClaudeTurnState) -> None:
        msg = ev.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if state.text_parts or not isinstance(content, list):
            return
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                chunk = str(blk["text"])
                state.text_parts.append(chunk)
                state.callbacks.on_text_delta(chunk)

    def _handle_result_event(self, ev: dict[str, Any], state: _ClaudeTurnState) -> None:
        parsed_usage = _extract_model_usage(ev)
        if parsed_usage is not None:
            state.usage = parsed_usage
            state.callbacks.on_context_usage(parsed_usage)
        if ev.get("is_error"):
            state.error_msg = str(ev.get("result") or ev.get("error") or "Claude CLI error")
        else:
            res_text = ev.get("result")
            if isinstance(res_text, str) and res_text and not state.text_parts:
                state.text_parts.append(res_text)
                state.callbacks.on_text_delta(res_text)
        state.done.set()

    def _handle_stream_event(
        self,
        proc: subprocess.Popen[bytes],
        ev: dict[str, Any],
        config: EngineConfig,
        request: EngineTurnRequest,
        state: _ClaudeTurnState,
    ) -> bool:
        if ev.get("session_id"):
            state.session_id = str(ev["session_id"])
        ev_type = ev.get("type")
        if ev_type == "control_request":
            self._handle_can_use_tool(proc, ev, config, request)
        elif ev_type == "stream_event":
            self._handle_content_block_delta(ev, state)
        elif ev_type == "assistant":
            self._handle_assistant_event(ev, state)
        elif ev_type == "result":
            self._handle_result_event(ev, state)
            return True
        return False

    def _build_user_content(self, request: EngineTurnRequest) -> str | list[dict[str, Any]]:
        content_blocks: list[dict[str, Any]] = [{"type": "text", "text": request.prompt}]
        content_blocks.extend(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": img.mime_type or "image/png",
                    "data": img.base64_data,
                },
            }
            for img in request.images
            if img.base64_data
        )
        return content_blocks if len(content_blocks) > 1 else request.prompt

    def _start_turn_readers(
        self,
        proc: subprocess.Popen[bytes],
        config: EngineConfig,
        request: EngineTurnRequest,
        state: _ClaudeTurnState,
        stderr_lines: list[str],
    ) -> None:
        def _reader() -> None:
            stdout = proc.stdout
            try:
                if stdout is None:
                    return
                for raw in stdout:
                    state.last_activity = time.monotonic()
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and self._handle_stream_event(
                        proc, ev, config, request, state
                    ):
                        break
            finally:
                state.done.set()

        threading.Thread(target=_drain_stderr_lines, args=(proc, stderr_lines), daemon=True).start()
        threading.Thread(target=_reader, daemon=True).start()

    def _is_cancelled(self, request: EngineTurnRequest) -> bool:
        return self._cancel_event.is_set() or (
            request.is_cancelled is not None and request.is_cancelled()
        )

    def _wait_for_turn_done(
        self,
        request: EngineTurnRequest,
        state: _ClaudeTurnState,
    ) -> None:
        while not state.done.is_set():
            if self._is_cancelled(request):
                state.stopped = True
                break
            if request.is_waiting_for_user():
                state.last_activity = time.monotonic()
            elif time.monotonic() - state.last_activity > request.idle_timeout_s:
                raise EngineError(f"Claude CLI idle timeout after {request.idle_timeout_s:.0f}s.")
            state.done.wait(timeout=0.1)
        if self._is_cancelled(request):
            state.stopped = True

    def _send_prompt_and_wait(
        self,
        proc: subprocess.Popen[bytes],
        request: EngineTurnRequest,
        state: _ClaudeTurnState,
    ) -> None:
        try:
            self._write_json(
                proc,
                {
                    "type": "user",
                    "message": {"role": "user", "content": self._build_user_content(request)},
                },
            )
        except OSError:
            if self._is_cancelled(request):
                state.stopped = True
                return
            raise
        self._wait_for_turn_done(request, state)

    def run_turn(
        self,
        config: EngineConfig,
        request: EngineTurnRequest,
        callbacks: EngineTurnCallbacks | None = None,
    ) -> EngineTurnResult:
        cb = callbacks or EngineTurnCallbacks()
        self._cancel_event.clear()
        if self._is_cancelled(request):
            return EngineTurnResult(text="", thread_id=request.thread_id, stopped=True)
        binary = resolve_engine_binary(self.engine_name, configured_path=config.binary_override)
        if binary is None or not binary:
            raise EngineError(
                "Claude CLI binary ('claude') was not found. Configure its path in Agent Settings."
            )

        mcp_path: Path | None = None
        cleanup: Callable[[], None] = _noop
        if request.mcp_servers:
            mcp_path, cleanup = _write_mcp_config_file(request.mcp_servers)

        try:
            args = self._build_args(
                config,
                mcp_config_path=mcp_path,
                thread_id=request.thread_id,
                system_prompt=request.system_prompt,
                read_only=request.read_only,
            )
            env = build_subprocess_env(extra_env=config.extra_env)
            cmd = build_cli_command(binary, args, env=env)
            _validate_claude_command(binary, cmd)
            if self._is_cancelled(request):
                cleanup()
                return EngineTurnResult(text="", thread_id=request.thread_id, stopped=True)
            proc = spawn_cli_process(cmd, cwd=config.cwd, env=env)
        except BaseException:
            cleanup()
            raise
        with self._lock:
            self._active_proc = proc

        state = _ClaudeTurnState(session_id=request.thread_id, callbacks=cb)
        stderr_lines: list[str] = []

        try:
            if self._is_cancelled(request):
                state.stopped = True
            else:
                self._start_turn_readers(proc, config, request, state, stderr_lines)
                self._send_prompt_and_wait(proc, request, state)
        finally:
            with self._lock:
                self._active_proc = None
            terminate_process_tree(proc)
            cleanup()

        has_thread = request.thread_id is not None and bool(request.thread_id)
        if not state.stopped and state.error_msg is not None and state.error_msg:
            raise EngineError(
                state.error_msg,
                recoverable_thread=has_thread and looks_like_missing_thread(state.error_msg),
            )
        if not state.text_parts and not state.stopped and proc.returncode not in (0, None):
            tail = "\n".join(stderr_lines[-8:])
            raise EngineError(
                f"Claude CLI exited with code {proc.returncode}: {tail}",
                recoverable_thread=has_thread and looks_like_missing_thread(tail),
            )

        return EngineTurnResult(
            text="".join(state.text_parts),
            thinking="".join(state.thinking_parts),
            thread_id=state.session_id,
            context_usage=state.usage,
            stopped=state.stopped,
        )

    def compact(  # noqa: PLR0913
        self,
        config: EngineConfig,
        *,
        thread_id: str | None,
        mcp_servers: tuple[McpServerEndpoint, ...] = (),
        system_prompt: str = "",
        current_usage: ContextUsage | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> CompactionResult:
        if thread_id is None or not thread_id:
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
                is_cancelled=is_cancelled,
            ),
        )
        return CompactionResult(
            ok=not result.stopped,
            thread_id=result.thread_id or thread_id,
            summary=result.text,
            before_usage=current_usage,
            after_usage=result.context_usage,
            detail=(
                "Claude session compaction cancelled."
                if result.stopped
                else "Claude session compacted via /compact."
            ),
        )

    def cancel(self) -> None:
        self._cancel_event.set()
        with self._lock:
            proc = self._active_proc
        if proc is not None and proc.poll() is None:
            with suppress(OSError):
                self._write_json(
                    proc,
                    {
                        "type": "control_request",
                        "request_id": "interrupt-1",
                        "request": {"subtype": "interrupt"},
                    },
                )
            terminate_process_tree(proc, grace_s=0.5)

    def close(self) -> None:
        self.cancel()
