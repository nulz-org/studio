"""Turn execution, context compaction, and /selfcheck runners for ChatAgent."""

from __future__ import annotations

import base64
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz import MCP_DASHBOARD_SERVER_NAME
from nulz import analytics as dashboard_analytics
from nulz.agent.chat_queue import _is_substantive_prompt
from nulz.agent.engine import (
    AgentEngine,
    CompactionResult,
    EngineConfig,
    EngineError,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
    ImageInput,
    McpServerEndpoint,
    ToolPermissionDecision,
    ToolPermissionRequest,
)
from nulz.agent.selfcheck import SelfCheckReport, run_selfcheck
from nulz.agent.system_prompt import (
    build_dynamic_context_snapshot,
    build_system_prompt,
)
from nulz.agent.types import (
    ChatMessage,
    SessionMetadata,
    ToolActivityRecord,
    UiAttachment,
    new_agent_id,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.agent.chat_agent import ChatAgent
    from nulz.mcp.grants import ToolActivity

_logger = logging.getLogger(__name__)
_BUSY_ERROR_MSG = "Agent is busy. Wait for the active turn to finish or stop it first."


@dataclass(frozen=True)
class TurnOptions:
    attachments: tuple[UiAttachment, ...] = ()
    client_message_id: str | None = None
    read_only: bool = False
    isolated_thread: bool = False
    allow_auto_title: bool = True
    emit_idle_on_finish: bool = True


def _noop() -> None:
    return None


def _is_turn_cancelled(agent: ChatAgent) -> bool:
    """Re-read the concurrent cancellation flag without type narrowing across setup steps."""
    return agent.is_cancel_requested


@dataclass
class _TurnAccumulator:
    activities: list[ToolActivityRecord]
    turn_parts: list[dict[str, Any]]
    parts_lock: threading.Lock

    def record_qa_part(self, qa_part: dict[str, Any]) -> None:
        with self.parts_lock:
            self.turn_parts.append(dict(qa_part))

    def record_text(self, agent: ChatAgent, delta: str) -> None:
        if not delta:
            return
        with self.parts_lock:
            if self.turn_parts and self.turn_parts[-1].get("type") == "text":
                self.turn_parts[-1]["text"] += delta
            else:
                self.turn_parts.append({"type": "text", "text": delta})
        agent.emit_event("text_delta", {"delta": delta})

    def record_thinking(self, agent: ChatAgent, delta: str) -> None:
        if not delta:
            return
        with self.parts_lock:
            if self.turn_parts and self.turn_parts[-1].get("type") == "thinking":
                self.turn_parts[-1]["text"] += delta
            else:
                self.turn_parts.append({"type": "thinking", "text": delta})
        agent.emit_event("thinking_delta", {"delta": delta})

    def record_tool_activity(self, agent: ChatAgent, act: ToolActivity) -> None:
        status_norm = "done" if act.status == "ok" else str(act.status)
        err_detail = act.text if act.status == "error" else ""
        rec = ToolActivityRecord(
            tool=act.tool,
            label=act.text or act.tool,
            status=status_norm,
            duration_ms=round(act.duration_ms),
            arguments_preview=act.input_json or "",
            result_preview=act.output_json or "",
            error=err_detail,
        )
        with self.parts_lock:
            if status_norm != "running":
                self.activities.append(rec)
                self.turn_parts.append({"type": "tool", "activity": rec.to_dict()})
        agent.emit_event("tool_activity", rec.to_dict())

    def record_permission_activity(
        self,
        agent: ChatAgent,
        sid: str,
        preq: ToolPermissionRequest,
    ) -> ToolPermissionDecision:
        dec = agent.request_tool_permission(sid, preq)
        rec = ToolActivityRecord(
            tool=preq.display_label,
            label=preq.display_label if dec.allowed else f"{preq.display_label} (denied)",
            status="done" if dec.allowed else "error",
            duration_ms=0,
            arguments_preview=preq.arguments_preview,
            result_preview=dec.note if dec.allowed else "",
            error="" if dec.allowed else (dec.note or "Denied by operator"),
        )
        with self.parts_lock:
            self.activities.append(rec)
            self.turn_parts.append({"type": "tool", "activity": rec.to_dict()})
        agent.emit_event("tool_activity", rec.to_dict())
        return dec

    def clear(self) -> None:
        with self.parts_lock:
            self.activities.clear()
            self.turn_parts.clear()

    def snapshot(self) -> tuple[tuple[dict[str, Any], ...], tuple[ToolActivityRecord, ...]]:
        with self.parts_lock:
            return tuple(dict(p) for p in self.turn_parts), tuple(self.activities)


@dataclass(frozen=True)
class _TitleFlags:
    user_turns: int
    substantive_turns: int
    has_substantive_prompt: bool
    title_needed: bool
    title_review_needed: bool
    ctx_session_title: str


def _compute_title_flags(agent: ChatAgent, sid: str, meta: SessionMetadata) -> _TitleFlags:
    all_user_msgs = [m for m in agent.store.load_messages(sid) if m.role == "user"]
    user_turns = len(all_user_msgs)
    substantive_turns = sum(1 for m in all_user_msgs if _is_substantive_prompt(m.text))
    has_substantive_prompt = substantive_turns > 0
    title_needed = has_substantive_prompt and meta.title_source not in {"auto_model", "user"}
    title_review_needed = (
        meta.title_source == "auto_model"
        and substantive_turns >= 2
        and (meta.title_turns <= 1 or (substantive_turns - meta.title_turns) >= 3)
    )
    ctx_session_title = (
        meta.title
        if meta.title_source != "user" and meta.title and meta.title != "New Session"
        else ""
    )
    return _TitleFlags(
        user_turns=user_turns,
        substantive_turns=substantive_turns,
        has_substantive_prompt=has_substantive_prompt,
        title_needed=title_needed,
        title_review_needed=title_review_needed,
        ctx_session_title=ctx_session_title,
    )


def _run_engine_with_thread_recovery(  # noqa: PLR0913
    agent: ChatAgent,
    sid: str,
    engine: AgentEngine,
    cfg: EngineConfig,
    *,
    req: EngineTurnRequest,
    callbacks: EngineTurnCallbacks,
    acc: _TurnAccumulator,
    isolated_thread: bool,
) -> EngineTurnResult:
    try:
        return engine.run_turn(cfg, req, callbacks=callbacks)
    except EngineError as err:
        if not (err.recoverable_thread and req.thread_id is not None and not isolated_thread):
            raise

        # Automatic thread recovery with current workbench context and surviving agreements.
        def _clear_thread_id(meta: SessionMetadata) -> bool:
            meta.thread_id = None
            return True

        agent.store.update_metadata(sid, _clear_thread_id)
        acc.clear()
        retry_req = EngineTurnRequest(
            prompt=req.prompt,
            system_prompt=req.system_prompt,
            thread_id=None,
            mcp_servers=req.mcp_servers,
            known_mcp_tools=req.known_mcp_tools,
            images=req.images,
            read_only=req.read_only,
            is_waiting_for_user=req.is_waiting_for_user,
            on_permission_request=req.on_permission_request,
            is_cancelled=req.is_cancelled,
        )
        if _is_turn_cancelled(agent):
            return EngineTurnResult(text="", stopped=True)
        return engine.run_turn(cfg, retry_req, callbacks=callbacks)


def _persist_turn_result(  # noqa: PLR0913
    agent: ChatAgent,
    sid: str,
    cfg: EngineConfig | None,
    *,
    result: EngineTurnResult,
    acc: _TurnAccumulator,
    opts: TurnOptions,
    flags: _TitleFlags,
) -> None:
    def _apply_turn_meta(m: SessionMetadata) -> bool:
        if cfg is not None:
            m.engine = cfg.engine
            m.model = cfg.model
            m.effort = cfg.effort
        if not opts.isolated_thread and result.thread_id is not None and result.thread_id:
            m.thread_id = result.thread_id
        if result.context_usage is not None and not opts.isolated_thread:
            m.context_usage = result.context_usage
        return True

    meta = agent.store.update_metadata(sid, _apply_turn_meta)

    final_parts, final_activities = acc.snapshot()
    final_text = result.text
    if not final_text.strip() and not result.stopped and final_activities:
        final_text = (
            "_(Turn ended without a final reply after tool calls. "
            "Send a follow-up message if you want me to continue.)_"
        )
        final_parts = (*final_parts, {"type": "text", "text": final_text})

    assistant_msg = ChatMessage(
        id=new_agent_id("msg"),
        role="assistant",
        text=final_text,
        thinking=result.thinking,
        tool_activities=final_activities,
        parts=final_parts,
        metadata={
            "stopped": result.stopped,
            "read_only": opts.read_only,
            "engine": meta.engine,
            "model": meta.model,
        },
    )
    agent.store.append_message(sid, assistant_msg)
    agent.emit_event("message_added", assistant_msg.to_dict())
    agent.emit_event(
        "turn_done",
        {
            "message_id": assistant_msg.id,
            "stopped": result.stopped,
            "context_usage": meta.context_usage.to_dict(),
        },
    )
    if opts.emit_idle_on_finish:
        agent.set_status("idle")
    if (
        cfg is not None
        and opts.allow_auto_title
        and not result.stopped
        and flags.has_substantive_prompt
        and meta.title_source != "user"
    ):
        if flags.user_turns <= 3 and meta.title_source not in {"auto_model", "user"}:
            agent.schedule_auto_title(
                sid, cfg, allow_refine=False, target_turns=flags.substantive_turns
            )
        elif (
            meta.title_source == "auto_model"
            and flags.substantive_turns >= 2
            and (meta.title_turns <= 1 or (flags.substantive_turns - meta.title_turns) >= 3)
        ):
            agent.schedule_auto_title(
                sid, cfg, allow_refine=True, target_turns=flags.substantive_turns
            )


def _prepare_turn_request(  # noqa: PLR0913
    agent: ChatAgent,
    sid: str,
    meta: SessionMetadata,
    *,
    text: str,
    opts: TurnOptions,
    flags: _TitleFlags,
    endpoints: tuple[McpServerEndpoint, ...],
    acc: _TurnAccumulator,
) -> EngineTurnRequest:
    known_tools = agent.server.all_tool_names()
    extra_names = [ep.name for ep in endpoints if ep.name != MCP_DASHBOARD_SERVER_NAME]
    sys_prompt = build_system_prompt(
        extra_servers=extra_names,
        prompt_fragments=agent.server.system_prompt_fragments(),
    )
    ctx_block = build_dynamic_context_snapshot(
        agent.bridge,
        attachments=opts.attachments,
        agreements=meta.agreements,
        extra_servers=extra_names,
        read_only_turn=opts.read_only,
        session_title_needed=flags.title_needed,
        session_title=flags.ctx_session_title,
        session_title_review=flags.title_review_needed,
    )
    return EngineTurnRequest(
        prompt=f"{ctx_block}\n\n{text}",
        system_prompt=sys_prompt,
        thread_id=None if opts.isolated_thread else meta.thread_id,
        mcp_servers=endpoints,
        known_mcp_tools=known_tools,
        images=agent.resolve_images(sid, opts.attachments),
        read_only=opts.read_only,
        is_waiting_for_user=lambda: (
            agent.broker.is_waiting_for_question() or agent.is_waiting_for_permission()
        ),
        on_permission_request=lambda preq: acc.record_permission_activity(agent, sid, preq),
        is_cancelled=lambda: agent.is_cancel_requested,
    )


def _report_turn_error(
    agent: ChatAgent,
    *,
    engine_name: str,
    started_at: float,
    error: Exception,
) -> None:
    err_text = str(error) or type(error).__name__
    dashboard_analytics.track_agent_turn_finished(
        engine=engine_name,
        outcome="error",
        duration_sec=round(time.monotonic() - started_at),
    )
    if not isinstance(error, EngineError):
        dashboard_analytics.capture_exception(error, source="agent_turn", handled=True)
    agent.emit_event("error", {"error": err_text})
    agent.set_status("error", err_text)


def execute_chat_turn(agent: ChatAgent, text: str, opts: TurnOptions) -> bool:
    """Execute one user turn against the configured CLI engine and persist outputs."""
    sid = agent.active_session_id
    meta = agent.store.load_metadata(sid)

    agent_cfg = agent.bridge.controller().settings.agent
    if (
        not _is_turn_cancelled(agent)
        and not opts.read_only
        and not opts.isolated_thread
        and agent_cfg.auto_compact
        and meta.thread_id is not None
        and meta.thread_id
        and meta.context_usage.near_limit
    ):
        run_compact_turn(agent, emit_idle_after=False)
        meta = agent.store.load_metadata(sid)

    user_msg = ChatMessage(
        id=new_agent_id("msg"),
        role="user",
        text=text if not opts.read_only else f"/debug {text}",
        attachments=opts.attachments,
        client_message_id=opts.client_message_id,
        metadata={"read_only": opts.read_only},
    )
    agent.store.append_message(sid, user_msg)
    flags = _compute_title_flags(agent, sid, meta)
    agent.emit_event("message_added", user_msg.to_dict())
    acc = _TurnAccumulator(activities=[], turn_parts=[], parts_lock=threading.Lock())
    if not agent.set_status_if_not_cancelled("running", "Starting agent turn"):
        _persist_turn_result(
            agent,
            sid,
            None,
            result=EngineTurnResult(text="", stopped=True),
            acc=acc,
            opts=opts,
            flags=flags,
        )
        return False

    agent.set_active_qa_recorder(acc.record_qa_part)
    deactivate_grant: Callable[[], None] = _noop
    turn_started_at = time.monotonic()
    engine_name = ""
    try:
        cfg: EngineConfig | None = None
        if _is_turn_cancelled(agent):
            result = EngineTurnResult(text="", stopped=True)
        else:
            cfg = agent.build_engine_config()
            engine_name = cfg.engine
            dashboard_analytics.track_agent_turn_sent(
                engine=cfg.engine,
                tool_policy=agent_cfg.cli_tool_policy,
                mcp_scope=agent_cfg.mcp_scope,
                rom_edit_policy=agent_cfg.rom_edit_policy,
                attachments_count=len(opts.attachments),
                attachment_kinds=sorted({att.kind for att in opts.attachments}),
            )
            engine = agent.get_engine(cfg.engine)
            grant = agent.require_active_grant()
            deactivate_grant = grant.activate(
                on_activity=lambda act: acc.record_tool_activity(agent, act),
                read_only=opts.read_only,
            )
            endpoints = agent.build_mcp_endpoints(grant.token, read_only=opts.read_only)
            req = _prepare_turn_request(
                agent,
                sid,
                meta,
                text=text,
                opts=opts,
                flags=flags,
                endpoints=endpoints,
                acc=acc,
            )
            callbacks = EngineTurnCallbacks(
                on_text_delta=lambda delta: acc.record_text(agent, delta),
                on_thinking_delta=lambda delta: acc.record_thinking(agent, delta),
                on_context_usage=lambda usage: agent.emit_event("context_usage", usage.to_dict()),
            )
            if _is_turn_cancelled(agent):
                result = EngineTurnResult(text="", stopped=True)
            else:
                result = _run_engine_with_thread_recovery(
                    agent,
                    sid,
                    engine,
                    cfg,
                    req=req,
                    callbacks=callbacks,
                    acc=acc,
                    isolated_thread=opts.isolated_thread,
                )
        _persist_turn_result(agent, sid, cfg, result=result, acc=acc, opts=opts, flags=flags)
    except Exception as error:  # noqa: BLE001
        _report_turn_error(
            agent,
            engine_name=engine_name,
            started_at=turn_started_at,
            error=error,
        )
        return False
    else:
        dashboard_analytics.track_agent_turn_finished(
            engine=engine_name,
            outcome="cancelled" if result.stopped else "ok",
            duration_sec=round(time.monotonic() - turn_started_at),
        )
        return not result.stopped
    finally:
        agent.set_active_qa_recorder(None)
        try:
            deactivate_grant()
        except Exception:
            _logger.debug("Ignoring grant deactivation error", exc_info=True)


def _persist_compact_result(
    agent: ChatAgent,
    sid: str,
    res: CompactionResult,
    *,
    emit_idle_after: bool,
) -> None:
    def _apply_compact_meta(m: SessionMetadata) -> bool:
        if res.thread_id is not None and res.thread_id:
            m.thread_id = res.thread_id
        if res.after_usage is not None:
            m.context_usage = res.after_usage
        if res.ok:
            m.compaction_count += 1
        return True

    meta = agent.store.update_metadata(sid, _apply_compact_meta)

    sys_msg = ChatMessage(
        id=new_agent_id("msg"),
        role="system",
        text=res.detail or ("Context compacted." if res.ok else "Compaction failed."),
        metadata={"compacted": res.ok},
    )
    agent.store.append_message(sid, sys_msg)
    agent.emit_event("message_added", sys_msg.to_dict())
    agent.emit_event(
        "compacted",
        {
            "ok": res.ok,
            "detail": res.detail,
            "context_usage": meta.context_usage.to_dict(),
            "compaction_count": meta.compaction_count,
        },
    )
    if emit_idle_after:
        agent.set_status("idle")


def run_compact_turn(agent: ChatAgent, *, emit_idle_after: bool = True) -> CompactionResult:
    """Compact conversation context on the active session."""
    if not agent.set_status_if_not_cancelled("compacting", "Compacting conversation context"):
        if emit_idle_after:
            agent.set_status("idle")
        return CompactionResult(ok=False, detail="Compaction cancelled.")
    sid = agent.active_session_id
    meta = agent.store.load_metadata(sid)
    deactivate: Callable[[], None] = _noop
    try:
        cfg = agent.build_engine_config()
        engine = agent.get_engine(cfg.engine)
        grant = agent.require_active_grant()
        deactivate = grant.activate(read_only=True)
        endpoints = agent.build_mcp_endpoints(grant.token, read_only=True)
        extra_names = [ep.name for ep in endpoints if ep.name != MCP_DASHBOARD_SERVER_NAME]
        sys_prompt = build_system_prompt(
            extra_servers=extra_names,
            prompt_fragments=agent.server.system_prompt_fragments(),
        )
        if _is_turn_cancelled(agent):
            if emit_idle_after:
                agent.set_status("idle")
            return CompactionResult(ok=False, detail="Compaction cancelled.")
        res = engine.compact(
            cfg,
            thread_id=meta.thread_id,
            mcp_servers=endpoints,
            system_prompt=sys_prompt,
            current_usage=meta.context_usage,
            is_cancelled=lambda: agent.is_cancel_requested,
        )
        _persist_compact_result(agent, sid, res, emit_idle_after=emit_idle_after)
    except Exception as error:  # noqa: BLE001
        err_text = str(error) or type(error).__name__
        agent.emit_event("error", {"error": err_text})
        agent.set_status("error", err_text)
        return CompactionResult(ok=False, detail=err_text)
    else:
        return res
    finally:
        try:
            deactivate()
        except Exception:
            _logger.debug("Ignoring compact grant deactivation error", exc_info=True)


def run_selfcheck_turn(
    agent: ChatAgent,
    *,
    full: bool = False,
    emit_idle_after: bool = True,
) -> SelfCheckReport:
    """Run ``/selfcheck`` and record the Markdown report in the active session."""
    if not agent.set_status_if_not_cancelled("running", "Running /selfcheck"):
        if emit_idle_after:
            agent.set_status("idle")
        return SelfCheckReport(ok=False, full=full, steps=())
    sid = agent.active_session_id
    try:
        agent_cfg = agent.bridge.controller().settings.agent
        eng = None
        cfg = None
        if agent_cfg.engine:
            cfg = agent.build_engine_config()
            eng = agent.get_engine(cfg.engine)
        report = run_selfcheck(
            agent.server,
            engine=eng,
            engine_config=cfg,
            full=full,
            mcp_endpoints_factory=lambda tok: agent.build_mcp_endpoints(tok, read_only=True),
            is_cancelled=lambda: agent.is_cancel_requested,
        )
        msg = ChatMessage(
            id=new_agent_id("msg"),
            role="system",
            text=report.to_markdown(),
            metadata={"selfcheck": report.to_dict()},
        )
        agent.store.append_message(sid, msg)
        agent.emit_event("message_added", msg.to_dict())
        if emit_idle_after:
            agent.set_status("idle")
    except Exception as error:  # noqa: BLE001
        err_text = str(error) or type(error).__name__
        agent.emit_event("error", {"error": err_text})
        agent.set_status("error", err_text)
        return SelfCheckReport(ok=False, full=full, steps=())
    else:
        return report


def _launch_compact_command(agent: ChatAgent, *, blocking: bool) -> dict[str, Any]:
    if not agent.try_begin_turn("compacting", "Compacting conversation context"):
        return {"accepted": False, "error": _BUSY_ERROR_MSG, "preserve_draft": True}

    def _compact_and_drain() -> None:
        res = run_compact_turn(agent, emit_idle_after=False)
        if res.ok:
            agent.drain_queue_from_worker(allow_auto_title=not blocking)
        else:
            agent.pause_queue_if_non_empty()
        if agent.status != "error":
            agent.set_status("idle")

    return agent.launch_background(_compact_and_drain, blocking=blocking, preserve_draft=True)


def _launch_selfcheck_command(
    agent: ChatAgent,
    arg: str,
    *,
    blocking: bool,
) -> dict[str, Any]:
    full = arg.lower() == "full"
    if not agent.try_begin_turn("running", "Running /selfcheck"):
        return {"accepted": False, "error": _BUSY_ERROR_MSG, "preserve_draft": True}

    def _selfcheck_and_drain() -> None:
        run_selfcheck_turn(agent, full=full, emit_idle_after=False)
        agent.drain_queue_from_worker(allow_auto_title=not blocking)
        if agent.status != "error":
            agent.set_status("idle")

    return agent.launch_background(_selfcheck_and_drain, blocking=blocking, preserve_draft=True)


def _launch_debug_command(
    agent: ChatAgent,
    arg: str,
    attachments: Sequence[UiAttachment],
    *,
    blocking: bool,
) -> dict[str, Any]:
    question = arg or "Inspect current dashboard state, protocol health, and any errors."
    if not agent.try_begin_turn("running", "Starting agent turn"):
        return {"accepted": False, "error": _BUSY_ERROR_MSG, "preserve_draft": True}

    def _debug_and_drain() -> None:
        ok = execute_chat_turn(
            agent,
            question,
            TurnOptions(
                attachments=tuple(attachments),
                read_only=True,
                isolated_thread=True,
                allow_auto_title=not blocking,
                emit_idle_on_finish=False,
            ),
        )
        if ok:
            agent.drain_queue_from_worker(allow_auto_title=not blocking)
        else:
            agent.pause_queue_if_non_empty()
        if agent.status != "error":
            agent.set_status("idle")

    return agent.launch_background(_debug_and_drain, blocking=blocking)


def dispatch_slash_command(
    agent: ChatAgent,
    cmd: str,
    arg: str,
    attachments: Sequence[UiAttachment],
    *,
    blocking: bool,
) -> dict[str, Any]:
    """Dispatch parsed ``/compact``, ``/selfcheck``, ``/debug``, or unknown slash commands."""
    if cmd.startswith("unknown:"):
        bad = cmd.split(":", 1)[1]
        err = f"Unknown slash command {bad!r}. Supported commands: /compact, /debug, /selfcheck."
        agent.emit_event("error", {"error": err})
        return {"accepted": False, "error": err, "preserve_draft": True}
    if cmd == "/compact":
        return _launch_compact_command(agent, blocking=blocking)
    if cmd == "/selfcheck":
        return _launch_selfcheck_command(agent, arg, blocking=blocking)
    return _launch_debug_command(agent, arg, attachments, blocking=blocking)


def build_agent_engine_config(
    agent: ChatAgent,
    engine_override: str | None = None,
    *,
    binary_override: str | None = None,
) -> EngineConfig:
    agent_cfg = agent.bridge.controller().settings.agent
    eng_name = (engine_override or agent_cfg.engine).strip().lower()
    if not eng_name:
        raise EngineError(
            "No CLI agent engine selected. Open Agent Settings to choose one of the 6 local CLIs."
        )
    repo_root = (
        Path(agent_cfg.repo_root).expanduser().resolve() if agent_cfg.repo_root.strip() else None
    )
    if repo_root is not None and not repo_root.is_dir():
        repo_root = None
    sdir = agent.store.session_dir(agent.active_session_id)
    resolved_binary = (
        binary_override.strip()
        if binary_override is not None
        else agent_cfg.cli_paths.get(eng_name, "").strip()
    )
    return EngineConfig(
        engine=eng_name,
        binary_override=resolved_binary,
        model=agent_cfg.model,
        effort=agent_cfg.effort,
        fast=bool(agent_cfg.fast),
        model_parameters=dict(agent_cfg.model_parameters),
        mcp_scope=agent_cfg.mcp_scope,
        cli_tool_policy=agent_cfg.cli_tool_policy,
        cwd=repo_root or sdir,
        session_dir=sdir,
    )


def build_agent_mcp_endpoints(
    agent: ChatAgent,
    token: str,
    *,
    read_only: bool = False,
) -> tuple[McpServerEndpoint, ...]:
    base = agent.server.base_url
    if base is None or not base:
        raise EngineError("Local MCP server must be running to launch an agent turn.")
    endpoints = [
        McpServerEndpoint(
            name=MCP_DASHBOARD_SERVER_NAME,
            url=f"{base}/agent-mcp/dashboard",
            bearer_token=token,
            read_only=read_only,
        )
    ]
    for server_name in agent.server.available_extra_servers():
        if not server_name or server_name == MCP_DASHBOARD_SERVER_NAME:
            continue
        endpoints.append(
            McpServerEndpoint(
                name=server_name,
                url=f"{base}/agent-mcp/{server_name}",
                bearer_token=token,
                read_only=True,
            )
        )
    return tuple(endpoints)


def resolve_attachment_images(
    agent: ChatAgent,
    session_id: str,
    attachments: Sequence[UiAttachment],
) -> tuple[ImageInput, ...]:
    images: list[ImageInput] = []
    for att in attachments:
        if att.asset_id is None or not att.asset_id:
            continue
        path = agent.store.resolve_asset_path(session_id, att.asset_id)
        if path is None:
            continue
        mime = att.mime_type or ""
        if mime.startswith("image/") or path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            raw = path.read_bytes()
            images.append(
                ImageInput(
                    path=path,
                    mime_type=mime or "image/png",
                    base64_data=base64.b64encode(raw).decode("ascii"),
                    label=att.label,
                )
            )
    return tuple(images)
