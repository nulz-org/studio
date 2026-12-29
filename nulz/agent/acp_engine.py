"""Unified ACP v1 engine adapter for Antigravity, Cursor, OpenCode, and Kimi Code."""

from __future__ import annotations

import logging
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

from nulz import PRODUCT_SLUG, __version__
from nulz.agent.acp_protocol import (
    AcpTurnBuffer,
    _build_acp_mcp_servers,
    _extract_acp_usage,  # noqa: F401
    _parse_acp_config_options,
    handle_acp_server_request,
)
from nulz.agent.claude_engine import ClaudeEngine
from nulz.agent.cli_discovery import (
    build_cli_command,
    build_subprocess_env,
    resolve_engine_binary_info,
    spawn_cli_process,
)
from nulz.agent.codex_engine import CodexEngine
from nulz.agent.cursor_context import (
    find_cursor_store_db,
    read_cursor_context_usage,
)
from nulz.agent.engine import (
    AgentEngine,
    CompactionResult,
    EngineConfig,
    EngineError,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
    McpServerEndpoint,
    looks_like_missing_thread,
)
from nulz.agent.opencode_context import OpenCodeHttpHelper
from nulz.agent.rpc import StdioJsonRpcClient
from nulz.agent.types import ContextUsage, ModelCatalog, ModelOption

_logger = logging.getLogger(__name__)

ACP_ENGINES: frozenset[str] = frozenset({"antigravity", "cursor", "opencode", "kimi"})
KEEPALIVE_TTL_S = 7200.0
_CANCEL_SETTLE_GRACE_S = 0.25


def _reject_stale_server_request(method: str, _params: dict[str, Any]) -> dict[str, Any]:
    if method == "session/request_permission":
        return {"outcome": {"outcome": "cancelled"}}
    return {}


def _should_recycle_after_error(rpc: StdioJsonRpcClient, error: Exception) -> bool:
    if not rpc.alive:
        return True
    msg = str(error).lower()
    return any(
        needle in msg
        for needle in ("idle timeout", "timed out", "failed writing", "not running", "closed")
    )


class AcpEngine:
    """ACP v1 JSON-RPC engine adapter for Antigravity, Cursor, OpenCode, and Kimi Code."""

    def __init__(
        self,
        engine_name: str,
        *,
        cursor_store_base: Path | None = None,
        opencode_http_url: str | None = None,
        keepalive_ttl_s: float | None = None,
    ) -> None:
        if engine_name not in ACP_ENGINES:
            raise ValueError(f"Unsupported ACP engine: {engine_name!r}")
        self.engine_name = engine_name
        self._cursor_store_base = cursor_store_base
        self._opencode_http = (
            OpenCodeHttpHelper(base_url=opencode_http_url) if engine_name == "opencode" else None
        )
        self._keepalive_ttl_s = (
            max(0.0, float(keepalive_ttl_s)) if keepalive_ttl_s is not None else None
        )
        self._lock = threading.Lock()
        self._close_epoch = 0
        self._rpc: StdioJsonRpcClient | None = None
        self._proc_sig: tuple[Any, ...] | None = None
        self._last_used: float = 0.0
        self._active_session_id: str | None = None
        self._active_mcp_sig: tuple[tuple[str, str, str], ...] | None = None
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

    def _spawn_initialized_rpc(
        self,
        binary: str,
        args: list[str],
        env_extra: dict[str, str],
        cwd: Path | None,
    ) -> StdioJsonRpcClient:
        env = build_subprocess_env(extra_env=env_extra)
        cmd = build_cli_command(binary, args, env=env)
        proc = spawn_cli_process(cmd, cwd=cwd, env=env)
        rpc = StdioJsonRpcClient(proc, name=f"{self.engine_name}-acp")
        try:
            rpc.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": PRODUCT_SLUG, "version": __version__},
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
        return rpc

    def _ensure_client(self, config: EngineConfig) -> tuple[StdioJsonRpcClient, str, str]:
        resolved = resolve_engine_binary_info(
            self.engine_name, configured_path=config.binary_override
        )
        if resolved is None:
            raise EngineError(
                f"{self.engine_name!r} CLI binary was not found. "
                "Configure its path in Agent Settings."
            )
        binary = resolved.path
        binary_source = resolved.source
        args, env_extra = self._spawn_args_and_env(config)
        sig = (binary, tuple(args), config.mcp_scope, str(config.cwd) if config.cwd else "")
        with self._lock:
            now = time.monotonic()
            ttl = KEEPALIVE_TTL_S if self._keepalive_ttl_s is None else self._keepalive_ttl_s
            if (
                self._rpc is not None
                and self._rpc.alive
                and self._proc_sig == sig
                and (now - self._last_used) < ttl
            ):
                self._last_used = now
                return self._rpc, binary, binary_source
            spawn_epoch = self._close_epoch
            stale_rpc = self._detach_rpc_locked()
        if stale_rpc is not None:
            stale_rpc.close()

        rpc = self._spawn_initialized_rpc(binary, args, env_extra, config.cwd)
        closing_extra: StdioJsonRpcClient | None = None
        closed_race = False
        chosen = rpc
        with self._lock:
            if self._close_epoch != spawn_epoch:
                closed_race = True
                closing_extra = rpc
            elif self._rpc is not None and self._rpc.alive and self._proc_sig == sig:
                chosen = self._rpc
                closing_extra = rpc
            else:
                closing_extra = self._detach_rpc_locked()
                self._rpc = rpc
                self._proc_sig = sig
                self._last_used = time.monotonic()
        if closing_extra is not None:
            closing_extra.close()
        if closed_race:
            raise EngineError(f"{self.engine_name} ACP engine closed during initialization.")
        return chosen, binary, binary_source

    def _new_acp_session(
        self,
        rpc: StdioJsonRpcClient,
        config: EngineConfig,
        mcp_servers: tuple[McpServerEndpoint, ...],
    ) -> tuple[str, list[dict[str, Any]]]:
        resp = rpc.request(
            "session/new",
            {
                "cwd": str(config.cwd) if config.cwd else str(Path.cwd()),
                "mcpServers": _build_acp_mcp_servers(mcp_servers),
            },
            timeout_s=20.0,
        )
        if not isinstance(resp, dict) or not resp.get("sessionId"):
            raise EngineError(f"{self.engine_name} ACP session/new returned invalid response.")
        sid = str(resp["sessionId"])
        raw_opts = resp.get("configOptions")
        opts: list[dict[str, Any]] = (
            [opt for opt in raw_opts if isinstance(opt, dict)] if isinstance(raw_opts, list) else []
        )
        self._last_config_options = opts
        return sid, opts

    def _list_cursor_models(
        self,
        rpc: StdioJsonRpcClient,
        binary: str,
        binary_source: str,
    ) -> ModelCatalog | None:
        try:
            resp = rpc.request("cursor/list_available_models", {}, timeout_s=15.0)
        except EngineError:
            return None
        raw = (
            resp.get("models")
            if isinstance(resp, dict)
            else (resp if isinstance(resp, list) else None)
        )
        if not isinstance(raw, list) or not raw:
            return None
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
        if not models:
            return None
        return ModelCatalog(
            engine=self.engine_name,
            models=tuple(models),
            default_model=models[0].id,
            binary_path=binary,
            binary_source=binary_source,
        )

    def list_models(self, config: EngineConfig) -> ModelCatalog:
        rpc, binary, binary_source = self._ensure_client(config)
        supports_images = self.engine_name == "antigravity"

        if self.engine_name == "cursor":
            cursor_cat = self._list_cursor_models(rpc, binary, binary_source)
            if cursor_cat is not None:
                return cursor_cat

        if self.engine_name == "opencode" and self._opencode_http is not None:
            url = self._opencode_http.ensure_started(
                binary, cwd=config.cwd, extra_env=config.extra_env, timeout_s=6.0
            )
            if url is not None and url:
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
        models, default_model = _parse_acp_config_options(opts, supports_images=supports_images)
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
        updates: dict[str, str] = {k: v for k, v in config.model_parameters.items() if v}
        if config.model:
            updates["model"] = config.model
        if config.effort:
            effort_key = "thought_level"
            for opt in self._last_config_options:
                if opt.get("id") in {"thought_level", "reasoning_effort", "effort"}:
                    effort_key = str(opt["id"])
                    break
            updates[effort_key] = config.effort

        for config_id, value in updates.items():
            with suppress(EngineError):
                rpc.request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": config_id, "value": value},
                    timeout_s=10.0,
                )

    def _is_cancelled(self, request: EngineTurnRequest) -> bool:
        return self._cancel_event.is_set() or (
            request.is_cancelled is not None and request.is_cancelled()
        )

    def _prepare_acp_session(
        self,
        rpc: StdioJsonRpcClient,
        binary: str,
        config: EngineConfig,
        request: EngineTurnRequest,
        buf: AcpTurnBuffer,
    ) -> tuple[StdioJsonRpcClient, str, str]:
        mcp_sig = tuple((ep.name, ep.url, ep.bearer_token) for ep in request.mcp_servers)
        session_id = request.thread_id
        if session_id is not None and session_id:
            mcp_changed = self._active_mcp_sig is not None and mcp_sig != self._active_mcp_sig
            if session_id == self._active_session_id and mcp_changed:
                self._recycle_rpc(rpc)
                rpc, binary, _source = self._ensure_client(config)
                rpc.set_handlers(
                    on_notification=buf.handle_notification,
                    on_server_request=lambda m, p: handle_acp_server_request(m, p, config, request),
                )
            if session_id != self._active_session_id or mcp_changed:
                try:
                    rpc.request(
                        "session/load",
                        {
                            "sessionId": session_id,
                            "cwd": str(config.cwd) if config.cwd else str(Path.cwd()),
                            "mcpServers": _build_acp_mcp_servers(request.mcp_servers),
                        },
                        timeout_s=20.0,
                    )
                except EngineError as err:
                    rpc.set_handlers(
                        on_notification=None,
                        on_server_request=_reject_stale_server_request,
                    )
                    if looks_like_missing_thread(str(err)):
                        raise EngineError(str(err), recoverable_thread=True) from err
                    raise
        else:
            session_id, _opts = self._new_acp_session(rpc, config, request.mcp_servers)

        with self._lock:
            self._active_session_id = session_id
            self._active_mcp_sig = mcp_sig
        if self._is_cancelled(request):
            return rpc, binary, session_id
        self._apply_config_options(rpc, session_id, config)
        return rpc, binary, session_id

    def _build_prompt_blocks(self, request: EngineTurnRequest) -> list[dict[str, Any]]:
        has_thread = request.thread_id is not None and bool(request.thread_id)
        full_text = (
            f"{request.system_prompt}\n\n{request.prompt}"
            if (request.system_prompt and not has_thread)
            else request.prompt
        )
        prompt_blocks: list[dict[str, Any]] = [{"type": "text", "text": full_text}]
        if request.images:
            if self.engine_name == "antigravity":
                prompt_blocks.extend(
                    {
                        "type": "image",
                        "data": img.base64_data,
                        "mimeType": img.mime_type or "image/png",
                    }
                    for img in request.images
                    if img.base64_data
                )
            else:
                paths = "\n".join(f"- Attached image: {img.path}" for img in request.images)
                prompt_blocks[0]["text"] += f"\n\n{paths}"
        return prompt_blocks

    def _fallback_context_usage(
        self,
        session_id: str,
        binary: str,
        config: EngineConfig,
        cb: EngineTurnCallbacks,
    ) -> ContextUsage | None:
        if not session_id:
            return None
        usage: ContextUsage | None = None
        if self.engine_name == "cursor":
            db = find_cursor_store_db(session_id, base_dir=self._cursor_store_base)
            if db is not None:
                usage = read_cursor_context_usage(db)
        elif self.engine_name == "opencode" and self._opencode_http is not None:
            http_url = self._opencode_http.base_url or self._opencode_http.ensure_started(
                binary, cwd=config.cwd, extra_env=config.extra_env, timeout_s=4.0
            )
            if http_url is not None and http_url:
                usage = self._opencode_http.get_context_usage(session_id)
        if usage is not None:
            cb.on_context_usage(usage)
        return usage

    def _await_prompt_response(
        self,
        rpc: StdioJsonRpcClient,
        request: EngineTurnRequest,
        fut: Any,  # noqa: ANN401
    ) -> tuple[Any, bool]:
        if self._is_cancelled(request):
            self.cancel()
            return {}, True
        try:
            resp = rpc.wait_with_idle_watchdog(
                fut,
                idle_timeout_s=request.idle_timeout_s,
                is_waiting_for_user=request.is_waiting_for_user,
                cancel_event=self._cancel_event,
                is_cancelled=request.is_cancelled,
            )
        except EngineError as error:
            if self._is_cancelled(request):
                self.cancel()
                return {}, True
            has_thread = request.thread_id is not None and bool(request.thread_id)
            raise EngineError(
                str(error),
                recoverable_thread=has_thread and looks_like_missing_thread(str(error)),
            ) from error
        return resp, False

    def _execute_prompt_turn(
        self,
        rpc: StdioJsonRpcClient,
        binary: str,
        config: EngineConfig,
        request: EngineTurnRequest,
        buf: AcpTurnBuffer,
    ) -> tuple[Any, bool, str, str]:
        active_rpc = rpc
        should_recycle = False
        clean_finish = False
        session_id = request.thread_id or ""
        active_rpc.set_handlers(
            on_notification=buf.handle_notification,
            on_server_request=lambda m, p: handle_acp_server_request(m, p, config, request),
        )
        try:
            active_rpc, binary, session_id = self._prepare_acp_session(
                active_rpc, binary, config, request, buf
            )
            if self._is_cancelled(request):
                clean_finish = active_rpc.alive
                return {}, True, session_id, binary
            prompt_blocks = self._build_prompt_blocks(request)
            buf.prompt_active = True
            _req_id, fut = active_rpc.request_async(
                "session/prompt",
                {"sessionId": session_id, "prompt": prompt_blocks},
            )
            resp, stopped = self._await_prompt_response(active_rpc, request, fut)
            if stopped:
                with suppress(Exception):
                    fut.result(timeout=_CANCEL_SETTLE_GRACE_S)
                should_recycle = not fut.done() or not active_rpc.alive
                clean_finish = not should_recycle
            else:
                clean_finish = active_rpc.alive
        except Exception as err:
            should_recycle = _should_recycle_after_error(active_rpc, err)
            raise
        finally:
            buf.prompt_active = False
            active_rpc.set_handlers(
                on_notification=None,
                on_server_request=_reject_stale_server_request,
            )
            if should_recycle:
                self._recycle_rpc(active_rpc)
            elif clean_finish:
                with self._lock:
                    if self._rpc is active_rpc:
                        self._last_used = time.monotonic()
        return resp, stopped, session_id, binary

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
        rpc, binary, _source = self._ensure_client(config)
        if self._is_cancelled(request):
            return EngineTurnResult(text="", thread_id=request.thread_id, stopped=True)
        buf = AcpTurnBuffer(
            engine_name=self.engine_name,
            callbacks=cb,
            text_parts=[],
            thinking_parts=[],
            usage_box=[],
        )
        resp, stopped, session_id, binary = self._execute_prompt_turn(
            rpc, binary, config, request, buf
        )

        if isinstance(resp, dict):
            if resp.get("stopReason") in {"cancelled", "interrupted"}:
                stopped = True
            resp_text = resp.get("text")
            if isinstance(resp_text, str) and resp_text and not buf.text_parts:
                buf.text_parts.append(resp_text)
                cb.on_text_delta(resp_text)

        usage = buf.usage_box[-1] if buf.usage_box else None
        if usage is None and not stopped:
            usage = self._fallback_context_usage(session_id, binary, config, cb)

        return EngineTurnResult(
            text="".join(buf.text_parts),
            thinking="".join(buf.thinking_parts),
            thread_id=session_id,
            context_usage=usage,
            stopped=stopped,
        )

    def _compact_cursor(  # noqa: PLR0913
        self,
        config: EngineConfig,
        thread_id: str,
        mcp_servers: tuple[McpServerEndpoint, ...],
        system_prompt: str,
        current_usage: ContextUsage | None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> CompactionResult:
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
                is_cancelled=is_cancelled,
            ),
        )
        if summary_turn.stopped or (is_cancelled is not None and is_cancelled()):
            return CompactionResult(
                ok=False,
                thread_id=thread_id,
                before_usage=current_usage,
                detail="Cursor session compaction cancelled.",
            )
        rpc, _binary, _source = self._ensure_client(config)
        new_sid, _opts = self._new_acp_session(rpc, config, mcp_servers)
        with self._lock:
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
                is_cancelled=is_cancelled,
            ),
        )
        return CompactionResult(
            ok=not seed_turn.stopped,
            thread_id=new_sid,
            summary=summary_turn.text,
            before_usage=current_usage,
            after_usage=seed_turn.context_usage,
            detail=(
                "Cursor session compaction cancelled."
                if seed_turn.stopped
                else "Cursor session compacted into a fresh session with handoff summary."
            ),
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
            return CompactionResult(
                ok=False, detail=f"No active {self.engine_name} session to compact."
            )
        if is_cancelled is not None and is_cancelled():
            return CompactionResult(
                ok=False,
                thread_id=thread_id,
                before_usage=current_usage,
                detail=f"{self.engine_name} session compaction cancelled.",
            )

        if self.engine_name == "cursor":
            return self._compact_cursor(
                config,
                thread_id,
                mcp_servers,
                system_prompt,
                current_usage,
                is_cancelled=is_cancelled,
            )

        if self.engine_name == "opencode" and self._opencode_http is not None:
            _rpc, binary, _source = self._ensure_client(config)
            http_url = self._opencode_http.base_url or self._opencode_http.ensure_started(
                binary, cwd=config.cwd, extra_env=config.extra_env, timeout_s=6.0
            )
            if http_url is not None and http_url:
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

        res = self.run_turn(
            config,
            EngineTurnRequest(
                prompt="/compact",
                thread_id=thread_id,
                mcp_servers=mcp_servers,
                read_only=True,
                idle_timeout_s=120.0,
                is_cancelled=is_cancelled,
            ),
        )
        after_usage = res.context_usage
        if (
            self.engine_name == "kimi"
            and after_usage is None
            and not res.stopped
            and not (is_cancelled is not None and is_cancelled())
        ):
            usage_res = self.run_turn(
                config,
                EngineTurnRequest(
                    prompt="/usage",
                    thread_id=thread_id,
                    mcp_servers=mcp_servers,
                    read_only=True,
                    idle_timeout_s=30.0,
                    is_cancelled=is_cancelled,
                ),
            )
            after_usage = usage_res.context_usage
        return CompactionResult(
            ok=not res.stopped,
            thread_id=res.thread_id or thread_id,
            summary=res.text,
            before_usage=current_usage,
            after_usage=after_usage,
            detail=(
                f"{self.engine_name} session compaction cancelled."
                if res.stopped
                else f"{self.engine_name} session compacted via /compact."
            ),
        )

    def cancel(self) -> None:
        self._cancel_event.set()
        with self._lock:
            rpc = self._rpc
            sid = self._active_session_id
        if rpc is not None and rpc.alive and sid is not None and sid:
            try:
                rpc.notify("session/cancel", {"sessionId": sid})
            except Exception:
                _logger.debug("Ignoring ACP session/cancel error", exc_info=True)

    def _detach_rpc_locked(
        self,
        *,
        only_if: StdioJsonRpcClient | None = None,
    ) -> StdioJsonRpcClient | None:
        rpc = self._rpc
        if only_if is not None and rpc is not only_if:
            return None
        self._rpc = None
        self._active_session_id = None
        self._active_mcp_sig = None
        self._proc_sig = None
        return rpc

    def _recycle_rpc(self, target: StdioJsonRpcClient) -> None:
        with self._lock:
            detached = self._detach_rpc_locked(only_if=target)
        (detached or target).close()

    def close(self) -> None:
        with self._lock:
            self._close_epoch += 1
            rpc = self._detach_rpc_locked()
        if rpc is not None:
            rpc.close()
        if self._opencode_http is not None:
            self._opencode_http.close()


def create_engine(
    engine_name: str,
    **kwargs: Any,  # noqa: ANN401
) -> AgentEngine:
    """Instantiate one of the 6 local CLI engine adapters."""
    name = engine_name.strip().lower()
    if name == "codex":
        return CodexEngine(**kwargs)
    if name == "claude":
        return ClaudeEngine()
    if name in ACP_ENGINES:
        return AcpEngine(name, **kwargs)
    raise EngineError(f"Unknown CLI engine: {engine_name!r}")
