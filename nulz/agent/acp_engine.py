"""Unified ACP v1 engine adapter for Antigravity, Cursor, OpenCode, and Kimi Code."""

from __future__ import annotations

import os
from pathlib import Path
import threading
import time
from typing import Any

from tools.can_dashboard import PRODUCT_SLUG, __version__
from tools.can_dashboard.agent.cli_discovery import (
    build_cli_command,
    build_subprocess_env,
    resolve_engine_binary_info,
    spawn_cli_process,
)
from tools.can_dashboard.agent.cursor_context import (
    find_cursor_store_db,
    read_cursor_context_usage,
)
from tools.can_dashboard.agent.engine import (
    AgentEngine,
    CompactionResult,
    EngineConfig,
    EngineError,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
    McpServerEndpoint,
    ToolPermissionRequest,
    is_tool_allowed_by_policy,
    looks_like_missing_thread,
    parse_tool_permission_request,
)
from tools.can_dashboard.agent.opencode_context import OpenCodeHttpHelper
from tools.can_dashboard.agent.rpc import StdioJsonRpcClient
from tools.can_dashboard.agent.types import (
    ContextUsage,
    ModelCatalog,
    ModelOption,
    ModelParameterSpec,
)

ACP_ENGINES: frozenset[str] = frozenset({"antigravity", "cursor", "opencode", "kimi"})
KEEPALIVE_TTL_S = 300.0


def _build_acp_mcp_servers(
    mcp_servers: tuple[McpServerEndpoint, ...],
) -> list[dict[str, Any]]:
    return [
        {
            "name": ep.name,
            "type": "http",
            "url": ep.url,
            "headers": [
                {"name": "Authorization", "value": f"Bearer {ep.bearer_token}"}
            ],
        }
        for ep in mcp_servers
    ]


def _parse_acp_config_options(
    config_options: Any,
    *,
    supports_images: bool = False,
) -> tuple[list[ModelOption], str]:
    """Parse ACP v1 ``configOptions`` into ModelOption items with effort/parameters."""
    if not isinstance(config_options, list):
        return [], ""
    model_entries: list[dict[str, Any]] = []
    default_model = ""
    efforts: list[str] = []
    default_effort = ""
    extra_params: list[ModelParameterSpec] = []

    for opt in config_options:
        if not isinstance(opt, dict):
            continue
        opt_id = str(opt.get("id") or "").strip()
        opt_cat = str(opt.get("category") or opt_id).strip().lower()
        cur_val = str(opt.get("currentValue") or opt.get("default") or "").strip()
        raw_vals = opt.get("options") or opt.get("values") or []

        flat_vals: list[dict[str, Any]] = []
        for item in raw_vals:
            if isinstance(item, dict) and isinstance(item.get("options"), list):
                flat_vals.extend(v for v in item["options"] if isinstance(v, dict))
            elif isinstance(item, dict):
                flat_vals.append(item)
            elif isinstance(item, str):
                flat_vals.append({"value": item, "name": item})

        if opt_cat == "model" or opt_id == "model":
            model_entries = flat_vals
            if cur_val:
                default_model = cur_val
        elif opt_cat in {"thought_level", "reasoning_effort", "effort"} or opt_id in {
            "thought_level",
            "reasoning_effort",
            "effort",
        }:
            efforts = [str(v.get("value") or v.get("id") or "") for v in flat_vals if v.get("value") or v.get("id")]
            default_effort = cur_val or (efforts[0] if efforts else "")
            if efforts:
                extra_params.append(
                    ModelParameterSpec(
                        id=opt_id or "thought_level",
                        name=str(opt.get("name") or "Effort"),
                        values=tuple(efforts),
                        default=default_effort,
                    )
                )
        elif flat_vals and opt_id:
            vals = tuple(
                str(v.get("value") or v.get("id") or "")
                for v in flat_vals
                if v.get("value") or v.get("id")
            )
            if vals:
                extra_params.append(
                    ModelParameterSpec(
                        id=opt_id,
                        name=str(opt.get("name") or opt_id),
                        values=vals,
                        default=cur_val or vals[0],
                    )
                )

    models: list[ModelOption] = []
    for entry in model_entries:
        mid = str(entry.get("value") or entry.get("id") or "").strip()
        if not mid:
            continue
        name = str(entry.get("name") or entry.get("displayName") or mid)
        ctx = entry.get("contextWindow") or entry.get("context_window")
        models.append(
            ModelOption(
                id=mid,
                name=name,
                context_window=int(ctx) if isinstance(ctx, (int, float)) and ctx > 0 else None,
                efforts=tuple(efforts),
                default_effort=default_effort,
                supports_images=supports_images,
                parameters=tuple(extra_params),
            )
        )
    if not default_model and models:
        default_model = models[0].id
    return models, default_model


def _extract_acp_usage(params: dict[str, Any], source: str) -> ContextUsage | None:
    update = params.get("update") if isinstance(params.get("update"), dict) else params
    used = update.get("used", update.get("usedTokens", update.get("totalTokens")))
    size = update.get("size", update.get("contextWindow", update.get("windowTokens", update.get("maxTokens"))))
    if used is None and size is None:
        return None
    return ContextUsage(
        used_tokens=int(used or 0),
        window_tokens=int(size or 0),
        input_tokens=int(update.get("inputTokens", 0) or 0),
        output_tokens=int(update.get("outputTokens", 0) or 0),
        cached_tokens=int(update.get("cachedTokens", 0) or 0),
        source=source,
    )


class AcpEngine:
    """ACP v1 JSON-RPC engine adapter for Antigravity, Cursor, OpenCode, and Kimi Code."""

    def __init__(
        self,
        engine_name: str,
        *,
        cursor_store_base: Path | None = None,
        opencode_http_url: str | None = None,
    ) -> None:
        if engine_name not in ACP_ENGINES:
            raise ValueError(f"Unsupported ACP engine: {engine_name!r}")
        self.engine_name = engine_name
        self._cursor_store_base = cursor_store_base
        self._opencode_http = (
            OpenCodeHttpHelper(base_url=opencode_http_url)
            if engine_name == "opencode"
            else None
        )
        self._lock = threading.Lock()
        self._rpc: StdioJsonRpcClient | None = None
        self._proc_sig: tuple[Any, ...] | None = None
        self._last_used: float = 0.0
        self._active_session_id: str | None = None
        self._active_mcp_sig: tuple[tuple[str, str, str], ...] | None = None
        self._binary_source: str = ""
        self._cancel_event = threading.Event()
        self._last_config_options: list[dict[str, Any]] = []

    def _spawn_args_and_env(self, config: EngineConfig) -> tuple[list[str], dict[str, str]]:
        args = ["acp"]
        env_extra = dict(config.extra_env)
        if self.engine_name == "antigravity" and config.mcp_scope == "dashboard_only":
            args.append("--include-default-customizations=false")
        if self.engine_name == "kimi":
            env_extra.setdefault("KIMI_CODE_TRUST_WORKSPACE", "1")
        return args, env_extra

    def _ensure_client(self, config: EngineConfig) -> tuple[StdioJsonRpcClient, str]:
        resolved = resolve_engine_binary_info(
            self.engine_name, configured_path=config.binary_override
        )
        if resolved is None:
            raise EngineError(
                f"{self.engine_name!r} CLI binary was not found. Configure its path in Agent Settings."
            )
        binary = resolved.path
        args, env_extra = self._spawn_args_and_env(config)
        sig = (
            binary,
            tuple(args),
            config.mcp_scope,
            str(config.cwd) if config.cwd else "",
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
            self._close_rpc_locked()
            cmd = build_cli_command(binary, args)
            env = build_subprocess_env(extra_env=env_extra)
            proc = spawn_cli_process(cmd, cwd=config.cwd, env=env)
            rpc = StdioJsonRpcClient(proc, name=f"{self.engine_name}-acp")
            try:
                rpc.request(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientInfo": {
                            "name": PRODUCT_SLUG,
                            "version": __version__,
                        },
                        "clientCapabilities": {
                            "fs": {"readTextFile": False, "writeTextFile": False},
                            "terminal": False,
                        },
                    },
                    timeout_s=20.0,
                )
            except Exception:
                rpc.close()
                raise
            self._rpc = rpc
            self._proc_sig = sig
            self._last_used = now
            return rpc, binary

    def _new_acp_session(
        self,
        rpc: StdioJsonRpcClient,
        config: EngineConfig,
        mcp_servers: tuple[McpServerEndpoint, ...],
    ) -> tuple[str, list[dict[str, Any]]]:
        resp = rpc.request(
            "session/new",
            {
                "cwd": str(config.cwd) if config.cwd else os.getcwd(),
                "mcpServers": _build_acp_mcp_servers(mcp_servers),
            },
            timeout_s=20.0,
        )
        if not isinstance(resp, dict) or not resp.get("sessionId"):
            raise EngineError(f"{self.engine_name} ACP session/new returned invalid response.")
        sid = str(resp["sessionId"])
        opts = resp.get("configOptions") if isinstance(resp.get("configOptions"), list) else []
        self._last_config_options = opts
        return sid, opts

    def list_models(self, config: EngineConfig) -> ModelCatalog:
        rpc, binary = self._ensure_client(config)
        with self._lock:
            binary_source = self._binary_source
        supports_images = self.engine_name == "antigravity"

        if self.engine_name == "cursor":
            try:
                resp = rpc.request("cursor/list_available_models", {}, timeout_s=15.0)
                raw = (
                    resp.get("models")
                    if isinstance(resp, dict)
                    else (resp if isinstance(resp, list) else None)
                )
                if isinstance(raw, list) and raw:
                    models = [
                        ModelOption(
                            id=str(m.get("id") or m.get("name") or ""),
                            name=str(m.get("displayName") or m.get("name") or m.get("id") or ""),
                            context_window=(
                                int(m["contextWindow"])
                                if isinstance(m.get("contextWindow"), (int, float))
                                else None
                            ),
                        )
                        for m in raw
                        if isinstance(m, dict) and (m.get("id") or m.get("name"))
                    ]
                    if models:
                        return ModelCatalog(
                            engine=self.engine_name,
                            models=tuple(models),
                            default_model=models[0].id,
                            binary_path=binary,
                            binary_source=binary_source,
                        )
            except EngineError:
                pass

        if self.engine_name == "opencode" and self._opencode_http is not None:
            url = self._opencode_http.ensure_started(
                binary, cwd=config.cwd, extra_env=config.extra_env, timeout_s=6.0
            )
            if url:
                http_models, http_default = self._opencode_http.list_models()
                if http_models:
                    return ModelCatalog(
                        engine=self.engine_name,
                        models=tuple(http_models),
                        default_model=http_default,
                        binary_path=binary,
                        binary_source=binary_source,
                    )

        _sid, opts = self._new_acp_session(rpc, config, ())
        models, default_model = _parse_acp_config_options(
            opts, supports_images=supports_images
        )
        return ModelCatalog(
            engine=self.engine_name,
            models=tuple(models),
            default_model=default_model,
            binary_path=binary,
            binary_source=binary_source,
        )

    def _apply_config_options(
        self,
        rpc: StdioJsonRpcClient,
        session_id: str,
        config: EngineConfig,
    ) -> None:
        updates: dict[str, str] = {}
        if config.model:
            updates["model"] = config.model
        if config.effort:
            effort_key = "thought_level"
            for opt in self._last_config_options:
                if isinstance(opt, dict) and opt.get("id") in {
                    "thought_level",
                    "reasoning_effort",
                    "effort",
                }:
                    effort_key = str(opt["id"])
                    break
            updates[effort_key] = config.effort
        for key, val in config.model_parameters.items():
            if val:
                updates[key] = val

        for config_id, value in updates.items():
            try:
                rpc.request(
                    "session/set_config_option",
                    {
                        "sessionId": session_id,
                        "configId": config_id,
                        "value": value,
                    },
                    timeout_s=10.0,
                )
            except EngineError:
                # Some ACP agents ignore unknown config options; keep going.
                pass

    def run_turn(
        self,
        config: EngineConfig,
        request: EngineTurnRequest,
        callbacks: EngineTurnCallbacks | None = None,
    ) -> EngineTurnResult:
        cb = callbacks or EngineTurnCallbacks()
        self._cancel_event.clear()
        rpc, binary = self._ensure_client(config)

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        usage_box: list[ContextUsage] = []
        # ACP session/load replays prior turns via session/update; ignore
        # message/thought/tool updates until session/prompt actually starts.
        prompt_active = False

        def _on_notification(method: str, params: dict[str, Any]) -> None:
            if method != "session/update":
                return
            update = params.get("update") if isinstance(params.get("update"), dict) else params
            kind = str(update.get("sessionUpdate") or update.get("type") or "")
            if kind == "usage_update":
                parsed = _extract_acp_usage(update, source=f"{self.engine_name}_acp")
                if parsed is not None:
                    usage_box.append(parsed)
                    cb.on_context_usage(parsed)
                return
            if not prompt_active:
                return
            content = update.get("content")
            chunk_text = ""
            if isinstance(content, dict) and content.get("type") == "text":
                chunk_text = str(content.get("text") or "")
            elif isinstance(update.get("text"), str):
                chunk_text = update["text"]

            if kind in {"agent_message_chunk", "message_chunk"} and chunk_text:
                text_parts.append(chunk_text)
                cb.on_text_delta(chunk_text)
            elif kind in {"agent_thought_chunk", "thought_chunk"} and chunk_text:
                thinking_parts.append(chunk_text)
                cb.on_thinking_delta(chunk_text)
            elif kind in {"tool_call", "tool_call_update"}:
                cb.on_tool_note(dict(update))

        def _on_server_request(method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "session/request_permission":
                tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
                meta = tool_call.get("_meta") if isinstance(tool_call.get("_meta"), dict) else {}
                candidates: list[str] = []
                for src in (tool_call, meta, params):
                    for key in ("name", "toolName", "tool_name", "serverName", "server", "title", "tool", "kind", "toolCallId"):
                        val = src.get(key)
                        if isinstance(val, str) and val.strip():
                            candidates.append(val.strip())
                mcp_servers_names = tuple(ep.name for ep in request.mcp_servers)
                allowed = any(
                    is_tool_allowed_by_policy(
                        cand,
                        config.cli_tool_policy,
                        read_only_turn=request.read_only,
                        known_mcp_tools=request.known_mcp_tools,
                        mcp_server_names=mcp_servers_names,
                    )
                    for cand in (candidates or [""])
                )
                if not allowed and request.on_permission_request is not None and not request.read_only:
                    def _pick(*keys: str) -> str:
                        for src in (tool_call, meta, params):
                            for k in keys:
                                val = src.get(k)
                                if isinstance(val, str) and val.strip():
                                    return val.strip()
                        return ""

                    raw_input = (
                        tool_call.get("rawInput")
                        if tool_call.get("rawInput") is not None
                        else (
                            tool_call.get("arguments")
                            if tool_call.get("arguments") is not None
                            else tool_call.get("input")
                        )
                    )
                    perm_req = parse_tool_permission_request(
                        tool_name=_pick("toolName", "tool_name", "name", "tool"),
                        server_name=_pick("serverName", "mcpServer", "server"),
                        kind=_pick("kind"),
                        title=_pick("title"),
                        raw_input=raw_input,
                        known_mcp_tools=request.known_mcp_tools,
                        mcp_server_names=mcp_servers_names,
                    )
                    can_prompt = (
                        config.cli_tool_policy != "mcp_only"
                        or (perm_req.is_mcp and config.mcp_scope == "inherit_harness")
                    )
                    if can_prompt:
                        decision = request.on_permission_request(perm_req)
                        allowed = bool(decision.allowed)

                options = params.get("options") if isinstance(params.get("options"), list) else []
                chosen_id = None
                if allowed:
                    for opt in options:
                        if isinstance(opt, dict) and str(opt.get("kind") or "").lower() == "allow_once":
                            chosen_id = opt.get("optionId")
                            break
                if chosen_id is None:
                    for opt in options:
                        if not isinstance(opt, dict):
                            continue
                        okind = str(opt.get("kind") or "").lower()
                        if allowed and "allow" in okind:
                            chosen_id = opt.get("optionId")
                            break
                        if not allowed and ("reject" in okind or "deny" in okind):
                            chosen_id = opt.get("optionId")
                            break
                if chosen_id is not None:
                    return {
                        "outcome": {
                            "outcome": "selected",
                            "optionId": chosen_id,
                        }
                    }
                return {
                    "outcome": {
                        "outcome": "selected" if allowed else "cancelled",
                        "optionId": "allow_once" if allowed else "reject_once",
                    }
                }
            return {}

        rpc.set_handlers(
            on_notification=_on_notification,
            on_server_request=_on_server_request,
        )

        mcp_sig = tuple(
            (ep.name, ep.url, ep.bearer_token) for ep in request.mcp_servers
        )
        session_id = request.thread_id
        try:
            if session_id:
                mcp_changed = (
                    self._active_mcp_sig is not None
                    and mcp_sig != self._active_mcp_sig
                )
                if session_id == self._active_session_id and mcp_changed:
                    # MCP endpoints/tokens changed while this session was live; restart
                    # the ACP process cleanly before session/load so fresh mcpServers attach.
                    with self._lock:
                        self._close_rpc_locked()
                    rpc, binary = self._ensure_client(config)
                    rpc.set_handlers(
                        on_notification=_on_notification,
                        on_server_request=_on_server_request,
                    )
                if session_id != self._active_session_id or mcp_changed:
                    try:
                        rpc.request(
                            "session/load",
                            {
                                "sessionId": session_id,
                                "cwd": str(config.cwd) if config.cwd else os.getcwd(),
                                "mcpServers": _build_acp_mcp_servers(request.mcp_servers),
                            },
                            timeout_s=20.0,
                        )
                    except EngineError as err:
                        if looks_like_missing_thread(str(err)):
                            raise EngineError(str(err), recoverable_thread=True) from err
                        raise
            else:
                session_id, _opts = self._new_acp_session(rpc, config, request.mcp_servers)
        except EngineError:
            raise

        self._active_session_id = session_id
        self._active_mcp_sig = mcp_sig
        self._apply_config_options(rpc, session_id, config)

        full_text = (
            f"{request.system_prompt}\n\n{request.prompt}"
            if (request.system_prompt and not request.thread_id)
            else request.prompt
        )
        prompt_blocks: list[dict[str, Any]] = [{"type": "text", "text": full_text}]
        if request.images:
            if self.engine_name == "antigravity":
                for img in request.images:
                    if img.base64_data:
                        prompt_blocks.append(
                            {
                                "type": "image",
                                "data": img.base64_data,
                                "mimeType": img.mime_type or "image/png",
                            }
                        )
            else:
                paths = "\n".join(f"- Attached image: {img.path}" for img in request.images)
                prompt_blocks[0]["text"] += f"\n\n{paths}"

        prompt_active = True
        _req_id, fut = rpc.request_async(
            "session/prompt",
            {
                "sessionId": session_id,
                "prompt": prompt_blocks,
            },
        )
        stopped = False
        try:
            resp = rpc.wait_with_idle_watchdog(
                fut,
                idle_timeout_s=request.idle_timeout_s,
                is_waiting_for_user=request.is_waiting_for_user,
                cancel_event=self._cancel_event,
            )
        except EngineError as error:
            if self._cancel_event.is_set():
                stopped = True
                resp = {}
            else:
                raise EngineError(
                    str(error),
                    recoverable_thread=bool(request.thread_id) and looks_like_missing_thread(str(error)),
                ) from error

        if isinstance(resp, dict):
            if resp.get("stopReason") in {"cancelled", "interrupted"}:
                stopped = True
            if isinstance(resp.get("text"), str) and resp["text"] and not text_parts:
                text_parts.append(resp["text"])
                cb.on_text_delta(resp["text"])

        usage = usage_box[-1] if usage_box else None
        if usage is None and self.engine_name == "cursor" and session_id:
            db = find_cursor_store_db(session_id, base_dir=self._cursor_store_base)
            if db is not None:
                usage = read_cursor_context_usage(db)
                if usage is not None:
                    cb.on_context_usage(usage)
        elif usage is None and self.engine_name == "opencode" and self._opencode_http is not None and session_id:
            if self._opencode_http.base_url or self._opencode_http.ensure_started(
                binary, cwd=config.cwd, extra_env=config.extra_env, timeout_s=4.0
            ):
                usage = self._opencode_http.get_context_usage(session_id)
                if usage is not None:
                    cb.on_context_usage(usage)

        self._last_used = time.monotonic()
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
            return CompactionResult(ok=False, detail=f"No active {self.engine_name} session to compact.")

        if self.engine_name == "cursor":
            # Cursor compacts via read-only summary turn -> fresh ACP session.
            summary_turn = self.run_turn(
                config,
                EngineTurnRequest(
                    prompt=(
                        "Produce a compact engineering handoff summary of our session so far: "
                        "active vehicle/ROM/replay facts, findings, decisions, and next steps. "
                        "Do not modify anything."
                    ),
                    thread_id=thread_id,
                    mcp_servers=mcp_servers,
                    read_only=True,
                    idle_timeout_s=120.0,
                ),
            )
            rpc, _binary = self._ensure_client(config)
            new_sid, _opts = self._new_acp_session(rpc, config, mcp_servers)
            self._active_session_id = new_sid
            seed_prompt = (
                f"{system_prompt}\n\n[Compacted Session Summary]\n{summary_turn.text}"
                if system_prompt
                else f"[Compacted Session Summary]\n{summary_turn.text}"
            )
            seed_turn = self.run_turn(
                config,
                EngineTurnRequest(
                    prompt=seed_prompt,
                    thread_id=new_sid,
                    mcp_servers=mcp_servers,
                    read_only=True,
                    idle_timeout_s=60.0,
                ),
            )
            return CompactionResult(
                ok=True,
                thread_id=new_sid,
                summary=summary_turn.text,
                before_usage=current_usage,
                after_usage=seed_turn.context_usage,
                detail="Cursor session compacted into a fresh session with handoff summary.",
            )

        if self.engine_name == "opencode" and self._opencode_http is not None:
            rpc, binary = self._ensure_client(config)
            del rpc
            if self._opencode_http.base_url or self._opencode_http.ensure_started(
                binary, cwd=config.cwd, extra_env=config.extra_env, timeout_s=6.0
            ):
                ok_http, detail = self._opencode_http.compact(thread_id)
                if ok_http:
                    after = self._opencode_http.get_context_usage(thread_id)
                    return CompactionResult(
                        ok=True,
                        thread_id=thread_id,
                        before_usage=current_usage,
                        after_usage=after,
                        detail=detail,
                    )

        # Antigravity, Kimi, and OpenCode fallback: /compact slash turn
        res = self.run_turn(
            config,
            EngineTurnRequest(
                prompt="/compact",
                thread_id=thread_id,
                mcp_servers=mcp_servers,
                read_only=True,
                idle_timeout_s=120.0,
            ),
        )
        after_usage = res.context_usage
        if self.engine_name == "kimi" and after_usage is None:
            usage_res = self.run_turn(
                config,
                EngineTurnRequest(
                    prompt="/usage",
                    thread_id=thread_id,
                    mcp_servers=mcp_servers,
                    read_only=True,
                    idle_timeout_s=30.0,
                ),
            )
            after_usage = usage_res.context_usage
        return CompactionResult(
            ok=not res.stopped,
            thread_id=res.thread_id or thread_id,
            summary=res.text,
            before_usage=current_usage,
            after_usage=after_usage,
            detail=f"{self.engine_name} session compacted via /compact.",
        )

    def cancel(self) -> None:
        self._cancel_event.set()
        with self._lock:
            rpc = self._rpc
            sid = self._active_session_id
        if rpc is not None and rpc.alive and sid:
            try:
                rpc.notify("session/cancel", {"sessionId": sid})
            except Exception:
                pass

    def _close_rpc_locked(self) -> None:
        if self._rpc is not None:
            self._rpc.close()
            self._rpc = None
        self._active_session_id = None
        self._active_mcp_sig = None
        self._proc_sig = None

    def close(self) -> None:
        with self._lock:
            self._close_rpc_locked()
        if self._opencode_http is not None:
            self._opencode_http.close()


def create_engine(engine_name: str, **kwargs: Any) -> AgentEngine:
    """Instantiate one of the 6 local CLI engine adapters."""
    from tools.can_dashboard.agent.claude_engine import ClaudeEngine
    from tools.can_dashboard.agent.codex_engine import CodexEngine

    name = engine_name.strip().lower()
    if name == "codex":
        return CodexEngine(**kwargs)
    if name == "claude":
        return ClaudeEngine()
    if name in ACP_ENGINES:
        return AcpEngine(name, **kwargs)
    raise EngineError(f"Unknown CLI engine: {engine_name!r}")
