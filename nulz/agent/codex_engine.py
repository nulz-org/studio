"""Codex CLI engine adapter over `codex app-server --listen stdio://`."""

from __future__ import annotations

import json
import logging
import shutil
import tempfile
import threading
import time
import tomllib
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

from nulz import PRODUCT_SLUG, __version__
from nulz.agent.cli_discovery import (
    build_cli_command,
    build_subprocess_env,
    resolve_engine_binary_info,
    spawn_cli_process,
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
from nulz.agent.rpc import StdioJsonRpcClient
from nulz.agent.types import ContextUsage, ModelCatalog, ModelOption
from nulz.brand import MCP_DASHBOARD_SERVER_NAME

_logger = logging.getLogger(__name__)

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


def _link_or_copy_codex_files(src_home: Path, rt_home: Path) -> None:
    for filename in ("auth.json", "models_cache.json"):
        src_file = src_home / filename
        if not src_file.is_file():
            continue
        dst_file = rt_home / filename
        try:
            dst_file.symlink_to(src_file)
        except OSError:
            with suppress(OSError):
                shutil.copy2(src_file, dst_file)


def _read_inherited_codex_config(src_home: Path, mcp_scope: str) -> tuple[str, set[str]]:
    if mcp_scope != "inherit_harness":
        return "", set()
    src_cfg = src_home / "config.toml"
    if not src_cfg.is_file():
        return "", set()
    try:
        existing_toml = src_cfg.read_text(encoding="utf-8")
        parsed = tomllib.loads(existing_toml)
        mcp_tbl = parsed.get("mcp_servers")
        names: set[str] = {str(k) for k in mcp_tbl} if isinstance(mcp_tbl, dict) else set()
    except (OSError, tomllib.TOMLDecodeError):
        return "", set()
    return existing_toml, names


def _prepare_runtime_codex_home(
    *,
    mcp_servers: tuple[McpServerEndpoint, ...],
    mcp_scope: str,
    user_codex_home: Path | None = None,
) -> tuple[tempfile.TemporaryDirectory[str], dict[str, str]]:
    """Create an isolated runtime CODEX_HOME merging user config and dashboard MCP servers."""
    src_home = user_codex_home or (Path.home() / ".codex")
    temp_dir = tempfile.TemporaryDirectory(prefix="nulz-codex-home-")
    rt_home = Path(temp_dir.name)
    _link_or_copy_codex_files(src_home, rt_home)

    existing_toml, existing_mcp_names = _read_inherited_codex_config(src_home, mcp_scope)
    env_overrides: dict[str, str] = {"CODEX_HOME": str(rt_home)}
    blocks: list[str] = []
    if existing_toml.strip():
        blocks.append(existing_toml.rstrip())

    for ep in mcp_servers:
        # Inject primary workbench MCP server; optional plugin servers only if absent.
        if ep.name != MCP_DASHBOARD_SERVER_NAME and ep.name in existing_mcp_names:
            continue
        env_var = f"NULZ_MCP_TOKEN_{ep.name.upper()}"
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


def _parse_codex_model_option(
    item: dict[str, Any],
    cache: dict[str, dict[str, Any]],
) -> tuple[ModelOption, bool] | None:
    if item.get("hidden") is True:
        return None
    mid = str(item.get("id") or item.get("model") or item.get("slug") or "").strip()
    if not mid:
        return None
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
                isinstance(t, dict) and str(t.get("id") or "").lower() in {"fast", "priority"}
                for t in service_tiers
            )
        )
    )
    option = ModelOption(
        id=mid,
        name=name,
        context_window=int(ctx) if isinstance(ctx, (int, float)) and ctx > 0 else None,
        efforts=tuple(efforts),
        default_effort=default_eff,
        supports_fast=supports_fast,
        supports_images=True,
    )
    return option, bool(item.get("isDefault"))


def _parse_codex_usage(params: dict[str, Any]) -> ContextUsage | None:
    usage_doc = params.get("tokenUsage") or params.get("usage") or params
    if not isinstance(usage_doc, dict):
        return None
    last = usage_doc.get("last") or usage_doc.get("total") or usage_doc
    if not isinstance(last, dict):
        return None
    inp = int(last.get("inputTokens", last.get("input_tokens", 0)) or 0)
    out = int(last.get("outputTokens", last.get("output_tokens", 0)) or 0)
    used = int(last.get("totalTokens") or last.get("total_tokens") or (inp + out) or 0)
    window = int(
        usage_doc.get("modelContextWindow")
        or usage_doc.get("contextWindow")
        or usage_doc.get("context_window")
        or 0
    )
    return ContextUsage(
        used_tokens=used,
        window_tokens=window,
        input_tokens=inp,
        output_tokens=out,
        cached_tokens=int(last.get("cachedInputTokens", last.get("cached_tokens", 0)) or 0),
        source="codex",
    )


@dataclass
class _CodexTurnState:
    callbacks: EngineTurnCallbacks
    text_parts: list[str] = field(default_factory=list)
    thinking_parts: list[str] = field(default_factory=list)
    usage_box: list[ContextUsage] = field(default_factory=list)
    turn_done: threading.Event = field(default_factory=threading.Event)
    turn_error: list[str] = field(default_factory=list)
    stopped: bool = False

    def _handle_turn_completed(self, params: dict[str, Any]) -> None:
        raw_turn = params.get("turn")
        turn_dict: dict[str, Any] = raw_turn if isinstance(raw_turn, dict) else {}
        status = str(params.get("status") or turn_dict.get("status") or "completed")
        if status in {"interrupted", "cancelled"}:
            self.stopped = True
        elif status == "failed":
            err = params.get("error") or turn_dict.get("error") or "Codex turn failed"
            self.turn_error.append(str(err))
        final_text = params.get("text") or turn_dict.get("text")
        if isinstance(final_text, str) and final_text and not self.text_parts:
            self.text_parts.append(final_text)
            self.callbacks.on_text_delta(final_text)
        self.turn_done.set()

    def handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method in {"item/agentMessage/delta", "agentMessage/delta", "item/text/delta"}:
            delta = str(params.get("delta") or params.get("text") or "")
            if delta:
                self.text_parts.append(delta)
                self.callbacks.on_text_delta(delta)
        elif method in {"item/reasoning/delta", "reasoning/delta", "item/thinking/delta"}:
            delta = str(params.get("delta") or params.get("text") or "")
            if delta:
                self.thinking_parts.append(delta)
                self.callbacks.on_thinking_delta(delta)
        elif method in {"thread/tokenUsage/updated", "tokenUsage/updated"}:
            usage = _parse_codex_usage(params)
            if usage is not None:
                self.usage_box.append(usage)
                self.callbacks.on_context_usage(usage)
        elif method in {"turn/completed", "turn/finished"}:
            self._handle_turn_completed(params)
        elif method == "turn/failed":
            self.turn_error.append(
                str(params.get("message") or params.get("error") or "Codex turn failed")
            )
            self.turn_done.set()


def _handle_codex_server_request(
    method: str,
    params: dict[str, Any],
    config: EngineConfig,
    request: EngineTurnRequest,
) -> dict[str, Any]:
    tool_name = str(
        params.get("toolName") or params.get("tool") or params.get("serverName") or method
    )
    server_name = str(params.get("serverName") or "")
    mcp_names = tuple(ep.name for ep in request.mcp_servers)
    if ("mcp" in method.lower() and not server_name) or (
        server_name and server_name in set(mcp_names)
    ):
        return {"decision": "accept", "approved": True}
    qualified = (
        f"{server_name}/{tool_name}" if server_name and server_name != tool_name else tool_name
    )
    allowed = is_tool_allowed_by_policy(
        qualified,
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
        can_prompt = config.cli_tool_policy != "mcp_only" or (
            perm_req.is_mcp and config.mcp_scope == "inherit_harness"
        )
        if can_prompt:
            decision = request.on_permission_request(perm_req)
            allowed = bool(decision.allowed)
    return {"decision": "accept" if allowed else "decline", "approved": allowed}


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
        self._interrupted_turn_id: str | None = None
        self._cancel_event = threading.Event()

    def _ensure_client(
        self,
        config: EngineConfig,
        mcp_servers: tuple[McpServerEndpoint, ...],
    ) -> tuple[StdioJsonRpcClient, str, str]:
        resolved = resolve_engine_binary_info(
            self.engine_name, configured_path=config.binary_override
        )
        if resolved is None:
            raise EngineError(
                "Codex CLI binary ('codex') was not found. Configure its path in Agent Settings."
            )
        binary = resolved.path
        binary_source = resolved.source
        sig = (
            binary,
            config.mcp_scope,
            config.cli_tool_policy,
            str(config.cwd) if config.cwd else "",
            tuple((ep.name, ep.url, ep.bearer_token) for ep in mcp_servers),
        )
        with self._lock:
            now = time.monotonic()
            if (
                self._rpc is not None
                and self._rpc.alive
                and self._proc_sig == sig
                and (now - self._last_used) < KEEPALIVE_TTL_S
            ):
                self._last_used = now
                return self._rpc, binary, binary_source
            self._close_locked()
            temp_home, home_env = _prepare_runtime_codex_home(
                mcp_servers=mcp_servers,
                mcp_scope=config.mcp_scope,
                user_codex_home=self._user_codex_home,
            )
            env = build_subprocess_env(extra_env={**config.extra_env, **home_env})
            cmd = build_cli_command(binary, ["app-server", "--listen", "stdio://"], env=env)
            proc = spawn_cli_process(cmd, cwd=config.cwd, env=env)
            rpc = StdioJsonRpcClient(proc, name="codex-app-server")
            try:
                rpc.request(
                    "initialize",
                    {
                        "clientInfo": {"name": PRODUCT_SLUG, "version": __version__},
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
            return rpc, binary, binary_source

    def _fetch_raw_model_items(self, rpc: StdioJsonRpcClient) -> list[Any]:
        raw_items: list[Any] = []
        cursor: str | None = None
        for _page in range(10):
            params: dict[str, Any] = {}
            if cursor is not None and cursor:
                params["cursor"] = cursor
            resp = rpc.request("model/list", params, timeout_s=20.0)
            if isinstance(resp, dict):
                page_items = resp.get("data") or resp.get("models") or []
                if isinstance(page_items, list):
                    raw_items.extend(page_items)
                nxt: object = resp.get("nextCursor") or resp.get("next_cursor")
                if isinstance(nxt, str) and nxt.strip():
                    cursor = nxt.strip()
                    continue
            elif isinstance(resp, list):
                raw_items.extend(resp)
            break
        return raw_items

    def list_models(self, config: EngineConfig) -> ModelCatalog:
        rpc, binary, binary_source = self._ensure_client(config, ())
        cache = _load_codex_models_cache(self._user_codex_home)
        raw_items = self._fetch_raw_model_items(rpc)

        models: list[ModelOption] = []
        seen_ids: set[str] = set()
        default_model = ""
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            parsed = _parse_codex_model_option(item, cache)
            if parsed is None:
                continue
            option, is_default = parsed
            if option.id in seen_ids:
                continue
            seen_ids.add(option.id)
            if is_default and not default_model:
                default_model = option.id
            models.append(option)
        if not default_model and models:
            default_model = models[0].id
        return ModelCatalog(
            engine=self.engine_name,
            models=tuple(models),
            default_model=default_model,
            binary_path=binary,
            binary_source=binary_source,
        )

    def _ensure_codex_thread(
        self,
        rpc: StdioJsonRpcClient,
        config: EngineConfig,
        request: EngineTurnRequest,
    ) -> str | None:
        sandbox = (
            "workspaceWrite"
            if (config.cli_tool_policy in {"allow_all", "full"} and not request.read_only)
            else "readOnly"
        )
        thread_id = request.thread_id
        try:
            if thread_id is not None and thread_id:
                resumed = rpc.request("thread/resume", {"threadId": thread_id}, timeout_s=20.0)
                if isinstance(resumed, dict):
                    thr = resumed.get("thread")
                    thr_id = thr.get("id") if isinstance(thr, dict) else None
                    thread_id = str(thr_id or resumed.get("threadId") or thread_id)
            else:
                start_params: dict[str, Any] = {
                    "cwd": str(config.cwd) if config.cwd else str(Path.cwd()),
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
                    thr = started.get("thread")
                    thr_id = thr.get("id") if isinstance(thr, dict) else None
                    thread_id = str(thr_id or started.get("threadId") or "")
        except EngineError as error:
            has_thread = request.thread_id is not None and bool(request.thread_id)
            raise EngineError(
                str(error),
                recoverable_thread=has_thread and looks_like_missing_thread(str(error)),
            ) from error
        return thread_id

    def _is_cancelled_fn(self, is_cancelled: Callable[[], bool] | None) -> bool:
        return self._cancel_event.is_set() or (is_cancelled is not None and is_cancelled())

    def _is_cancelled(self, request: EngineTurnRequest) -> bool:
        return self._is_cancelled_fn(request.is_cancelled)

    def _needs_interrupt(self) -> bool:
        with self._lock:
            turn_id = self._active_turn_id
            interrupted_id = self._interrupted_turn_id
        return not self._cancel_event.is_set() or (
            turn_id is not None and turn_id != interrupted_id
        )

    def _wait_for_compact_done(
        self,
        done: threading.Event,
        timeout_s: float,
        is_cancelled: Callable[[], bool] | None,
    ) -> bool:
        deadline = time.monotonic() + timeout_s
        while not done.is_set():
            if self._is_cancelled_fn(is_cancelled):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            done.wait(timeout=min(0.1, remaining))
        return self._is_cancelled_fn(is_cancelled)

    def _wait_for_codex_turn(
        self,
        rpc: StdioJsonRpcClient,
        request: EngineTurnRequest,
        state: _CodexTurnState,
    ) -> None:
        rpc.touch_activity()
        while not state.turn_done.is_set():
            if self._is_cancelled(request):
                if self._needs_interrupt():
                    self.cancel()
                state.stopped = True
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
            state.turn_done.wait(timeout=0.1)

    def _record_turn_start(
        self,
        start_resp: Any,  # noqa: ANN401
        state: _CodexTurnState,
    ) -> None:
        if not isinstance(start_resp, dict):
            return
        raw_turn = start_resp.get("turn")
        turn_obj: dict[str, Any] = raw_turn if isinstance(raw_turn, dict) else start_resp
        with self._lock:
            self._active_turn_id = str(turn_obj.get("id") or turn_obj.get("turnId") or "") or None
        if turn_obj.get("status") in {"completed", "failed", "interrupted"}:
            if turn_obj.get("text") and not state.text_parts:
                state.text_parts.append(str(turn_obj["text"]))
            state.turn_done.set()

    def _finish_codex_turn(
        self,
        rpc: StdioJsonRpcClient,
        request: EngineTurnRequest,
        state: _CodexTurnState,
    ) -> None:
        if self._is_cancelled(request):
            if not state.turn_done.is_set() and self._needs_interrupt():
                self.cancel()
            state.stopped = True
            return
        self._wait_for_codex_turn(rpc, request, state)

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
        rpc, _binary, _source = self._ensure_client(config, request.mcp_servers)
        if self._is_cancelled(request):
            return EngineTurnResult(text="", thread_id=request.thread_id, stopped=True)
        state = _CodexTurnState(callbacks=cb)
        rpc.set_handlers(
            on_notification=state.handle_notification,
            on_server_request=lambda m, p: _handle_codex_server_request(m, p, config, request),
        )

        thread_id = self._ensure_codex_thread(rpc, config, request)
        with self._lock:
            self._active_thread_id = thread_id

        try:
            if self._is_cancelled(request):
                return EngineTurnResult(text="", thread_id=thread_id, stopped=True)
            input_items: list[dict[str, Any]] = [{"type": "text", "text": request.prompt}]
            input_items.extend(
                {"type": "localImage", "path": str(img.path)} for img in request.images
            )
            turn_params: dict[str, Any] = {"threadId": thread_id, "input": input_items}
            if config.model:
                turn_params["model"] = config.model
            if config.effort:
                turn_params["effort"] = config.effort
            if config.fast:
                turn_params["serviceTier"] = "fast"

            start_resp = rpc.request("turn/start", turn_params, timeout_s=30.0)
            self._record_turn_start(start_resp, state)
            self._finish_codex_turn(rpc, request, state)
        finally:
            with self._lock:
                self._active_turn_id = None
                self._active_thread_id = None
                self._interrupted_turn_id = None
            self._last_used = time.monotonic()

        if state.turn_error:
            msg = "; ".join(state.turn_error)
            raise EngineError(msg, recoverable_thread=looks_like_missing_thread(msg))

        return EngineTurnResult(
            text="".join(state.text_parts),
            thinking="".join(state.thinking_parts),
            thread_id=thread_id,
            context_usage=state.usage_box[-1] if state.usage_box else None,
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
        del system_prompt
        self._cancel_event.clear()
        if thread_id is None or not thread_id:
            return CompactionResult(ok=False, detail="No active Codex thread to compact.")
        if self._is_cancelled_fn(is_cancelled):
            return CompactionResult(
                ok=False,
                thread_id=thread_id,
                detail="Codex compaction cancelled.",
            )
        rpc, _binary, _source = self._ensure_client(config, mcp_servers)
        if self._is_cancelled_fn(is_cancelled):
            return CompactionResult(
                ok=False,
                thread_id=thread_id,
                detail="Codex compaction cancelled.",
            )
        usage_after: list[ContextUsage] = []
        done = threading.Event()

        def _on_notif(method: str, params: dict[str, Any]) -> None:
            if method in {"thread/tokenUsage/updated", "tokenUsage/updated"}:
                usage = _parse_codex_usage(params)
                if usage is not None:
                    usage_after.append(usage)
            elif method in {"thread/compacted", "thread/compact/completed"}:
                done.set()

        rpc.set_handlers(on_notification=_on_notif)
        resp = rpc.request("thread/compact/start", {"threadId": thread_id}, timeout_s=60.0)
        wait_s = (
            0.5
            if isinstance(resp, dict) and resp.get("status") in {"completed", "ok", None}
            else 30.0
        )
        cancelled = self._wait_for_compact_done(done, wait_s, is_cancelled)
        return CompactionResult(
            ok=not cancelled,
            thread_id=thread_id,
            before_usage=current_usage,
            after_usage=usage_after[-1] if usage_after else None,
            detail="Codex compaction cancelled." if cancelled else "Codex thread compacted.",
        )

    def cancel(self) -> None:
        self._cancel_event.set()
        with self._lock:
            rpc = self._rpc
            tid = self._active_thread_id
            turn_id = self._active_turn_id
            if rpc is not None and rpc.alive and turn_id is not None and turn_id:
                self._interrupted_turn_id = turn_id
        if rpc is not None and rpc.alive and tid is not None and tid:
            try:
                params: dict[str, Any] = {"threadId": tid}
                if turn_id is not None and turn_id:
                    params["turnId"] = turn_id
                rpc.request("turn/interrupt", params, timeout_s=3.0)
            except Exception:
                _logger.debug("Ignoring Codex turn/interrupt error", exc_info=True)

    def _close_locked(self) -> None:
        if self._rpc is not None:
            self._rpc.close()
            self._rpc = None
        if self._temp_home is not None:
            with suppress(OSError):
                self._temp_home.cleanup()
            self._temp_home = None
        self._proc_sig = None

    def close(self) -> None:
        with self._lock:
            self._close_locked()
