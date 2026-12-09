"""Codex CLI engine adapter over `codex app-server --listen stdio://`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import tomllib
from typing import Any

from tools.can_dashboard import PRODUCT_SLUG, __version__
from tools.can_dashboard.agent.cli_discovery import (
    build_cli_command,
    build_subprocess_env,
    resolve_engine_binary_info,
    spawn_cli_process,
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
from tools.can_dashboard.agent.rpc import StdioJsonRpcClient
from tools.can_dashboard.agent.types import ContextUsage, ModelCatalog, ModelOption

KEEPALIVE_TTL_S = 300.0


def _toml_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _load_codex_models_cache(codex_home: Path | None = None) -> dict[str, dict[str, Any]]:
    home = codex_home or (Path.home() / ".codex")
    cache_path = home / "models_cache.json"
    if not cache_path.is_file():
        return {}
    try:
        doc = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    items = doc.get("models") if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
    if isinstance(items, dict):
        for mid, info in items.items():
            if isinstance(info, dict):
                out[str(mid)] = info
    elif isinstance(items, list):
        for info in items:
            if isinstance(info, dict):
                mid = str(info.get("id") or info.get("slug") or info.get("model") or "")
                if mid:
                    out[mid] = info
    return out


def _prepare_runtime_codex_home(
    *,
    mcp_servers: tuple[McpServerEndpoint, ...],
    mcp_scope: str,
    user_codex_home: Path | None = None,
) -> tuple[tempfile.TemporaryDirectory[str], dict[str, str]]:
    """Create an isolated runtime CODEX_HOME merging user config and dashboard MCP servers."""
    src_home = user_codex_home or (Path.home() / ".codex")
    temp_dir = tempfile.TemporaryDirectory(prefix="vq-codex-home-")
    rt_home = Path(temp_dir.name)

    # Link or copy auth.json and models_cache.json so auth and cached model metadata stay intact.
    for filename in ("auth.json", "models_cache.json"):
        src_file = src_home / filename
        if src_file.is_file():
            dst_file = rt_home / filename
            try:
                os.symlink(src_file, dst_file)
            except OSError:
                try:
                    shutil.copy2(src_file, dst_file)
                except OSError:
                    pass

    existing_toml = ""
    existing_mcp_names: set[str] = set()
    if mcp_scope == "inherit_harness":
        src_cfg = src_home / "config.toml"
        if src_cfg.is_file():
            try:
                existing_toml = src_cfg.read_text(encoding="utf-8")
                parsed = tomllib.loads(existing_toml)
                if isinstance(parsed.get("mcp_servers"), dict):
                    existing_mcp_names = set(parsed["mcp_servers"].keys())
            except (OSError, tomllib.TOMLDecodeError):
                existing_toml = ""

    env_overrides: dict[str, str] = {"CODEX_HOME": str(rt_home)}
    blocks: list[str] = []
    if existing_toml.strip():
        blocks.append(existing_toml.rstrip())

    for ep in mcp_servers:
        # Always inject vq_dashboard; optional repo servers only if absent in user config.
        if ep.name != "vq_dashboard" and ep.name in existing_mcp_names:
            continue
        env_var = f"VQ_MCP_TOKEN_{ep.name.upper()}"
        env_overrides[env_var] = ep.bearer_token
        blocks.append(
            "\n".join(
                [
                    f"[mcp_servers.{ep.name}]",
                    f"url = {_toml_string(ep.url)}",
                    f"bearer_token_env_var = {_toml_string(env_var)}",
                ]
            )
        )

    (rt_home / "config.toml").write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
    return temp_dir, env_overrides


class CodexEngine:
    """Codex CLI engine adapter communicating via stdio JSON-RPC app-server."""

    engine_name = "codex"

    def __init__(self, *, user_codex_home: Path | None = None) -> None:
        self._user_codex_home = user_codex_home
        self._lock = threading.Lock()
        self._rpc: StdioJsonRpcClient | None = None
        self._temp_home: tempfile.TemporaryDirectory[str] | None = None
        self._proc_sig: tuple[Any, ...] | None = None
        self._last_used: float = 0.0
        self._active_thread_id: str | None = None
        self._active_turn_id: str | None = None
        self._binary_source: str = ""
        self._cancel_event = threading.Event()

    def _ensure_client(
        self,
        config: EngineConfig,
        mcp_servers: tuple[McpServerEndpoint, ...],
    ) -> tuple[StdioJsonRpcClient, str]:
        resolved = resolve_engine_binary_info(
            self.engine_name, configured_path=config.binary_override
        )
        if resolved is None:
            raise EngineError(
                "Codex CLI binary ('codex') was not found. Configure its path in Agent Settings."
            )
        binary = resolved.path
        sig = (
            binary,
            config.mcp_scope,
            config.cli_tool_policy,
            str(config.cwd) if config.cwd else "",
            tuple((ep.name, ep.url, ep.bearer_token) for ep in mcp_servers),
        )
        with self._lock:
            self._binary_source = resolved.source
            now = time.monotonic()
            if (
                self._rpc is not None
                and self._rpc.alive
                and self._proc_sig == sig
                and (now - self._last_used) < KEEPALIVE_TTL_S
            ):
                self._last_used = now
                return self._rpc, binary
            self._close_locked()
            temp_home, home_env = _prepare_runtime_codex_home(
                mcp_servers=mcp_servers,
                mcp_scope=config.mcp_scope,
                user_codex_home=self._user_codex_home,
            )
            env = build_subprocess_env(extra_env={**config.extra_env, **home_env})
            cmd = build_cli_command(binary, ["app-server", "--listen", "stdio://"])
            proc = spawn_cli_process(cmd, cwd=config.cwd, env=env)
            rpc = StdioJsonRpcClient(proc, name="codex-app-server")
            try:
                rpc.request(
                    "initialize",
                    {
                        "clientInfo": {
                            "name": PRODUCT_SLUG,
                            "version": __version__,
                        },
                        "capabilities": {"experimentalApi": True},
                    },
                    timeout_s=20.0,
                )
                rpc.notify("initialized", {})
            except Exception:
                rpc.close()
                temp_home.cleanup()
                raise
            self._rpc = rpc
            self._temp_home = temp_home
            self._proc_sig = sig
            self._last_used = now
            return rpc, binary

    def list_models(self, config: EngineConfig) -> ModelCatalog:
        rpc, binary = self._ensure_client(config, ())
        with self._lock:
            binary_source = self._binary_source
        cache = _load_codex_models_cache(self._user_codex_home)
        raw_items: list[Any] = []
        cursor: str | None = None
        for _page in range(10):
            params: dict[str, Any] = {}
            if cursor:
                params["cursor"] = cursor
            resp = rpc.request("model/list", params, timeout_s=20.0)
            if isinstance(resp, dict):
                page_items = resp.get("data") or resp.get("models") or []
                if isinstance(page_items, list):
                    raw_items.extend(page_items)
                nxt = resp.get("nextCursor") or resp.get("next_cursor")
                if isinstance(nxt, str) and nxt.strip():
                    cursor = nxt.strip()
                    continue
            elif isinstance(resp, list):
                raw_items.extend(resp)
            break

        models: list[ModelOption] = []
        seen_ids: set[str] = set()
        default_model = ""
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            if item.get("hidden") is True:
                continue
            mid = str(item.get("id") or item.get("model") or item.get("slug") or "").strip()
            if not mid or mid in seen_ids:
                continue
            seen_ids.add(mid)
            cached = cache.get(mid, {})
            name = str(item.get("displayName") or item.get("name") or cached.get("display_name") or mid)
            ctx = item.get("contextWindow") or item.get("context_window") or cached.get("context_window")
            raw_efforts = (
                item.get("supportedReasoningEfforts")
                or item.get("reasoningEfforts")
                or item.get("efforts")
                or cached.get("supported_reasoning_levels")
                or ()
            )
            efforts: list[str] = []
            for eff in raw_efforts:
                if isinstance(eff, str) and eff.strip():
                    efforts.append(eff.strip())
                elif isinstance(eff, dict):
                    eff_val = eff.get("reasoningEffort") or eff.get("effort")
                    if isinstance(eff_val, str) and eff_val.strip():
                        efforts.append(eff_val.strip())
            default_eff = str(
                item.get("defaultReasoningEffort")
                or item.get("default_effort")
                or cached.get("default_reasoning_level")
                or (efforts[0] if efforts else "")
            )
            speed_tiers = item.get("additionalSpeedTiers") or ()
            service_tiers = item.get("serviceTiers") or ()
            supports_fast = bool(
                item.get("supportsFast")
                or item.get("fast")
                or cached.get("supports_fast")
                or (isinstance(speed_tiers, list) and "fast" in speed_tiers)
                or (
                    isinstance(service_tiers, list)
                    and any(
                        isinstance(t, dict)
                        and str(t.get("id") or "").lower() in {"fast", "priority"}
                        for t in service_tiers
                    )
                )
            )
            if item.get("isDefault") and not default_model:
                default_model = mid
            models.append(
                ModelOption(
                    id=mid,
                    name=name,
                    context_window=int(ctx) if isinstance(ctx, (int, float)) and ctx > 0 else None,
                    efforts=tuple(efforts),
                    default_effort=default_eff,
                    supports_fast=supports_fast,
                    supports_images=True,
                )
            )
        if not default_model and models:
            default_model = models[0].id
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
        rpc, _binary = self._ensure_client(config, request.mcp_servers)

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        usage_box: list[ContextUsage] = []
        turn_done = threading.Event()
        turn_error: list[str] = []
        stopped_flag = [False]

        def _on_notification(method: str, params: dict[str, Any]) -> None:
            if method in {"item/agentMessage/delta", "agentMessage/delta", "item/text/delta"}:
                delta = str(params.get("delta") or params.get("text") or "")
                if delta:
                    text_parts.append(delta)
                    cb.on_text_delta(delta)
            elif method in {"item/reasoning/delta", "reasoning/delta", "item/thinking/delta"}:
                delta = str(params.get("delta") or params.get("text") or "")
                if delta:
                    thinking_parts.append(delta)
                    cb.on_thinking_delta(delta)
            elif method in {"thread/tokenUsage/updated", "tokenUsage/updated"}:
                usage_doc = params.get("tokenUsage") or params.get("usage") or params
                if isinstance(usage_doc, dict):
                    last = usage_doc.get("last") or usage_doc.get("total") or usage_doc
                    used = int(
                        last.get("totalTokens")
                        or last.get("total_tokens")
                        or (int(last.get("inputTokens", 0) or 0) + int(last.get("outputTokens", 0) or 0))
                        or 0
                    )
                    window = int(
                        usage_doc.get("modelContextWindow")
                        or usage_doc.get("contextWindow")
                        or usage_doc.get("context_window")
                        or 0
                    )
                    usage = ContextUsage(
                        used_tokens=used,
                        window_tokens=window,
                        input_tokens=int(last.get("inputTokens", last.get("input_tokens", 0)) or 0),
                        output_tokens=int(last.get("outputTokens", last.get("output_tokens", 0)) or 0),
                        cached_tokens=int(last.get("cachedInputTokens", last.get("cached_tokens", 0)) or 0),
                        source="codex",
                    )
                    usage_box.append(usage)
                    cb.on_context_usage(usage)
            elif method in {"turn/completed", "turn/finished"}:
                status = str(params.get("status") or (params.get("turn") or {}).get("status") or "completed")
                if status in {"interrupted", "cancelled"}:
                    stopped_flag[0] = True
                elif status == "failed":
                    err = params.get("error") or (params.get("turn") or {}).get("error") or "Codex turn failed"
                    turn_error.append(str(err))
                final_text = params.get("text") or (params.get("turn") or {}).get("text")
                if isinstance(final_text, str) and final_text and not text_parts:
                    text_parts.append(final_text)
                    cb.on_text_delta(final_text)
                turn_done.set()
            elif method == "turn/failed":
                turn_error.append(str(params.get("message") or params.get("error") or "Codex turn failed"))
                turn_done.set()

        def _on_server_request(method: str, params: dict[str, Any]) -> dict[str, Any]:
            tool_name = str(
                params.get("toolName")
                or params.get("tool")
                or params.get("serverName")
                or method
            )
            server_name = str(params.get("serverName") or "")
            mcp_names = tuple(ep.name for ep in request.mcp_servers)
            if ("mcp" in method.lower() and not server_name) or (
                server_name and server_name in set(mcp_names)
            ):
                return {"decision": "accept", "approved": True}
            allowed = is_tool_allowed_by_policy(
                f"{server_name}/{tool_name}" if server_name and server_name != tool_name else tool_name,
                config.cli_tool_policy,
                read_only_turn=request.read_only,
                known_mcp_tools=request.known_mcp_tools,
                mcp_server_names=mcp_names,
            )
            if not allowed and request.on_permission_request is not None and not request.read_only:
                perm_req = parse_tool_permission_request(
                    tool_name=tool_name,
                    server_name=server_name,
                    kind="mcp" if ("mcp" in method.lower() or server_name) else "",
                    title=str(params.get("title") or ""),
                    raw_input=params.get("arguments") or params.get("input") or params.get("command"),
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
            return {"decision": "accept" if allowed else "decline", "approved": allowed}

        rpc.set_handlers(
            on_notification=_on_notification,
            on_server_request=_on_server_request,
        )

        sandbox = (
            "workspaceWrite"
            if (config.cli_tool_policy in {"allow_all", "full"} and not request.read_only)
            else "readOnly"
        )
        thread_id = request.thread_id
        try:
            if thread_id:
                resumed = rpc.request(
                    "thread/resume",
                    {"threadId": thread_id},
                    timeout_s=20.0,
                )
                if isinstance(resumed, dict):
                    thread_id = str(
                        (resumed.get("thread") or {}).get("id")
                        or resumed.get("threadId")
                        or thread_id
                    )
            else:
                start_params: dict[str, Any] = {
                    "cwd": str(config.cwd) if config.cwd else os.getcwd(),
                    "sandboxPolicy": {"type": sandbox},
                    "approvalPolicy": "on-request",
                    "defaultToolsApprovalMode": "approve",
                }
                if config.model:
                    start_params["model"] = config.model
                if request.system_prompt:
                    start_params["baseInstructions"] = request.system_prompt
                started = rpc.request("thread/start", start_params, timeout_s=20.0)
                if isinstance(started, dict):
                    thread_id = str(
                        (started.get("thread") or {}).get("id")
                        or started.get("threadId")
                        or ""
                    )
        except EngineError as error:
            raise EngineError(
                str(error),
                recoverable_thread=bool(request.thread_id) and looks_like_missing_thread(str(error)),
            ) from error

        self._active_thread_id = thread_id

        input_items: list[dict[str, Any]] = [{"type": "text", "text": request.prompt}]
        for img in request.images:
            input_items.append(
                {
                    "type": "localImage",
                    "path": str(img.path),
                }
            )
        turn_params: dict[str, Any] = {
            "threadId": thread_id,
            "input": input_items,
        }
        if config.model:
            turn_params["model"] = config.model
        if config.effort:
            turn_params["effort"] = config.effort
        if config.fast:
            turn_params["serviceTier"] = "fast"

        start_resp = rpc.request("turn/start", turn_params, timeout_s=30.0)
        if isinstance(start_resp, dict):
            turn_obj = start_resp.get("turn") if isinstance(start_resp.get("turn"), dict) else start_resp
            self._active_turn_id = str(turn_obj.get("id") or turn_obj.get("turnId") or "") or None
            if turn_obj.get("status") in {"completed", "failed", "interrupted"}:
                if turn_obj.get("text") and not text_parts:
                    text_parts.append(str(turn_obj["text"]))
                turn_done.set()

        # Wait for turn/completed with idle watchdog.
        rpc.touch_activity()
        while not turn_done.is_set():
            if self._cancel_event.is_set():
                stopped_flag[0] = True
                break
            if not rpc.alive:
                raise EngineError(f"Codex app-server terminated unexpectedly: {rpc.stderr_tail(5)}")
            if request.is_waiting_for_user():
                rpc.touch_activity()
            elif time.monotonic() - rpc.last_activity > request.idle_timeout_s:
                self.cancel()
                raise EngineError(
                    f"Codex idle timeout after {request.idle_timeout_s:.0f}s without output."
                )
            turn_done.wait(timeout=0.1)

        self._active_turn_id = None
        self._last_used = time.monotonic()

        if turn_error:
            msg = "; ".join(turn_error)
            raise EngineError(msg, recoverable_thread=looks_like_missing_thread(msg))

        return EngineTurnResult(
            text="".join(text_parts),
            thinking="".join(thinking_parts),
            thread_id=thread_id,
            context_usage=usage_box[-1] if usage_box else None,
            stopped=stopped_flag[0],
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
        del system_prompt
        if not thread_id:
            return CompactionResult(ok=False, detail="No active Codex thread to compact.")
        rpc, _binary = self._ensure_client(config, mcp_servers)
        usage_after: list[ContextUsage] = []
        done = threading.Event()

        def _on_notif(method: str, params: dict[str, Any]) -> None:
            if method in {"thread/tokenUsage/updated", "tokenUsage/updated"}:
                doc = params.get("tokenUsage") or params.get("usage") or params
                if isinstance(doc, dict):
                    last = doc.get("last") or doc.get("total") or doc
                    usage_after.append(
                        ContextUsage(
                            used_tokens=int(last.get("totalTokens", last.get("total_tokens", 0)) or 0),
                            window_tokens=int(doc.get("modelContextWindow", doc.get("contextWindow", 0)) or 0),
                            source="codex",
                        )
                    )
            elif method in {"thread/compacted", "thread/compact/completed"}:
                done.set()

        rpc.set_handlers(on_notification=_on_notif)
        resp = rpc.request("thread/compact/start", {"threadId": thread_id}, timeout_s=60.0)
        if isinstance(resp, dict) and resp.get("status") in {"completed", "ok", None}:
            done.wait(timeout=0.5)
        else:
            done.wait(timeout=30.0)
        return CompactionResult(
            ok=True,
            thread_id=thread_id,
            before_usage=current_usage,
            after_usage=usage_after[-1] if usage_after else None,
            detail="Codex thread compacted.",
        )

    def cancel(self) -> None:
        self._cancel_event.set()
        with self._lock:
            rpc = self._rpc
            tid = self._active_thread_id
            turn_id = self._active_turn_id
        if rpc is not None and rpc.alive and tid:
            try:
                params: dict[str, Any] = {"threadId": tid}
                if turn_id:
                    params["turnId"] = turn_id
                rpc.request("turn/interrupt", params, timeout_s=3.0)
            except Exception:
                pass

    def _close_locked(self) -> None:
        if self._rpc is not None:
            self._rpc.close()
            self._rpc = None
        if self._temp_home is not None:
            try:
                self._temp_home.cleanup()
            except OSError:
                pass
            self._temp_home = None
        self._proc_sig = None

    def close(self) -> None:
        with self._lock:
            self._close_locked()
