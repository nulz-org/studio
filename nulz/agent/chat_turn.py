"""Turn execution, context compaction, and /selfcheck runners for ChatAgent."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from nulz import MCP_DASHBOARD_SERVER_NAME
from nulz import analytics as dashboard_analytics
from nulz.agent.acp_engine import ACP_ENGINES
from nulz.agent.acp_tool_activity import AcpToolActivityTracker
from nulz.agent.chat_queue import _is_substantive_prompt
from nulz.agent.engine import (
    AgentEngine,
    CompactionResult,
    EngineConfig,
    EngineError,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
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
    session_id: str | None = None
    attachments: tuple[UiAttachment, ...] = ()
    client_message_id: str | None = None
    read_only: bool = False
    isolated_thread: bool = False
    allow_auto_title: bool = True
    emit_idle_on_finish: bool = True


@dataclass
class _TurnAccumulator:
    sid: str
    activities: list[ToolActivityRecord]
    turn_parts: list[dict[str, Any]]
    parts_lock: threading.Lock
    acp_tracker: AcpToolActivityTracker = field(default_factory=AcpToolActivityTracker)
    supports_tool_notes: bool = False

    def configure_acp_tracker(
        self,
        *,
        known_mcp_tools: frozenset[str],
        local_mcp_servers: frozenset[str],
        supports_tool_notes: bool = False,
    ) -> None:
        with self.parts_lock:
            self.supports_tool_notes = supports_tool_notes
            self.acp_tracker.configure(
                known_mcp_tools=known_mcp_tools,
                local_mcp_servers=local_mcp_servers,
            )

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
            rt = agent.runtime_hub.stage_live_text(self.sid, delta)
        agent.runtime_hub.drain_runtime(rt)

    def record_thinking(self, agent: ChatAgent, delta: str) -> None:
        if not delta:
            return
        with self.parts_lock:
            if self.turn_parts and self.turn_parts[-1].get("type") == "thinking":
                self.turn_parts[-1]["text"] += delta
            else:
                self.turn_parts.append({"type": "thinking", "text": delta})
            rt = agent.runtime_hub.stage_live_thinking(self.sid, delta)
        agent.runtime_hub.drain_runtime(rt)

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
                matched_call_id = self.acp_tracker.mark_local_mcp_completed(
                    act.tool,
                    rec.arguments_preview,
                    status=status_norm,
                )
                if matched_call_id:
                    rec = replace(rec, call_id=matched_call_id)
                self.activities.append(rec)
                self.turn_parts.append({"type": "tool", "activity": rec.to_dict()})
            rt = agent.runtime_hub.stage_live_tool_activity(self.sid, rec)
        agent.runtime_hub.drain_runtime(rt)

    def record_tool_note(self, agent: ChatAgent, note: dict[str, Any]) -> None:
        rt = None
        with self.parts_lock:
            rec, should_persist = self.acp_tracker.record_note(note)
            if rec is not None and should_persist:
                self.activities.append(rec)
                self.turn_parts.append({"type": "tool", "activity": rec.to_dict()})
            if rec is not None:
                rt = agent.runtime_hub.stage_live_tool_activity(self.sid, rec)
        agent.runtime_hub.drain_runtime(rt)

    def record_permission_activity(
        self,
        agent: ChatAgent,
        preq: ToolPermissionRequest,
    ) -> ToolPermissionDecision:
        dec = agent.request_tool_permission(self.sid, preq)
        rt = None
        with self.parts_lock:
            if dec.allowed:
                if self.supports_tool_notes:
                    self.acp_tracker.on_permission_approved(preq)
                    rec = None
                else:
                    rec = self.acp_tracker.build_approved_record(preq)
            else:
                rec = self.acp_tracker.on_permission_denied(
                    preq,
                    dec.note or "Denied by operator",
                )
            if rec is not None:
                self.activities.append(rec)
                self.turn_parts.append({"type": "tool", "activity": rec.to_dict()})
                rt = agent.runtime_hub.stage_live_tool_activity(self.sid, rec)
        agent.runtime_hub.drain_runtime(rt)
        return dec

    def finalize(self, *, stopped: bool = False) -> None:
        with self.parts_lock:
            for rec in self.acp_tracker.finalize_pending(stopped=stopped):
                self.activities.append(rec)
                self.turn_parts.append({"type": "tool", "activity": rec.to_dict()})

    def clear(self, agent: ChatAgent) -> None:
        with self.parts_lock:
            self.activities.clear()
            self.turn_parts.clear()
            self.acp_tracker.clear()
        agent.runtime_hub.reset_live_turn(self.sid)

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
        acc.clear(agent)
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
        if agent.is_cancel_requested_for(sid):
            return EngineTurnResult(text="", stopped=True)
        return engine.run_turn(cfg, retry_req, callbacks=callbacks)


def _maybe_schedule_auto_title(  # noqa: PLR0913
    agent: ChatAgent,
    sid: str,
    cfg: EngineConfig | None,
    meta: SessionMetadata,
    *,
    result: EngineTurnResult,
    opts: TurnOptions,
    flags: _TitleFlags,
) -> None:
    if not (
        cfg is not None
        and opts.allow_auto_title
        and not result.stopped
        and flags.has_substantive_prompt
        and meta.title_source != "user"
    ):
        return
    if flags.user_turns <= 3 and meta.title_source not in {"auto_model", "user"}:
        agent.schedule_auto_title(
            sid, cfg, allow_refine=False, target_turns=flags.substantive_turns
        )
    elif (
        meta.title_source == "auto_model"
        and flags.substantive_turns >= 2
        and (meta.title_turns <= 1 or (flags.substantive_turns - meta.title_turns) >= 3)
    ):
        agent.schedule_auto_title(sid, cfg, allow_refine=True, target_turns=flags.substantive_turns)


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
    if agent.is_session_deleted(sid):
        return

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

    acc.finalize(stopped=result.stopped)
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
    agent.runtime_hub.persist_assistant_message_and_finish_turn(
        sid,
        assistant_msg,
        stopped=result.stopped,
        context_usage=meta.context_usage.to_dict(),
    )
    if opts.emit_idle_on_finish:
        agent.set_status("idle", session_id=sid)
    _maybe_schedule_auto_title(agent, sid, cfg, meta, result=result, opts=opts, flags=flags)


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
        is_waiting_for_user=lambda: agent.is_waiting_for_user(sid),
        on_permission_request=lambda preq: acc.record_permission_activity(agent, preq),
        is_cancelled=lambda: agent.is_cancel_requested_for(sid),
    )


def _report_turn_error(
    agent: ChatAgent,
    sid: str,
    *,
    engine_name: str,
    started_at: float,
    error: Exception,
) -> None:
    if agent.is_session_deleted(sid):
        return
    err_text = str(error) or type(error).__name__
    dashboard_analytics.track_agent_turn_finished(
        engine=engine_name or "none",
        outcome="error",
        duration_sec=round(time.monotonic() - started_at),
        error_kind=dashboard_analytics.classify_agent_error(error),
    )
    if not isinstance(error, EngineError):
        dashboard_analytics.capture_exception(error, source="agent_turn", handled=True)
    agent.runtime_hub.report_turn_error(sid, err_text)


def _maybe_auto_compact_before_turn(
    agent: ChatAgent, sid: str, meta: SessionMetadata, opts: TurnOptions
) -> SessionMetadata | None:
    agent_cfg = agent.bridge.controller().settings.agent
    should_compact = (
        not agent.is_cancel_requested_for(sid)
        and not opts.read_only
        and not opts.isolated_thread
        and agent_cfg.auto_compact
        and meta.thread_id is not None
        and bool(meta.thread_id)
        and meta.context_usage.near_limit
    )
    if not should_compact:
        return meta
    run_compact_turn(agent, emit_idle_after=False, session_id=sid)
    return None if agent.is_session_deleted(sid) else agent.store.load_metadata(sid)


def _run_configured_engine_turn(  # noqa: PLR0913
    agent: ChatAgent,
    sid: str,
    meta: SessionMetadata,
    cfg: EngineConfig,
    *,
    text: str,
    opts: TurnOptions,
    flags: _TitleFlags,
    acc: _TurnAccumulator,
) -> EngineTurnResult:
    agent_cfg = agent.bridge.controller().settings.agent
    dashboard_analytics.track_agent_turn_sent(
        engine=cfg.engine,
        tool_policy=agent_cfg.cli_tool_policy,
        mcp_scope=agent_cfg.mcp_scope,
        rom_edit_policy=agent_cfg.rom_edit_policy,
        attachments_count=len(opts.attachments),
        attachment_kinds=sorted({att.kind for att in opts.attachments}),
    )
    engine = agent.get_engine(cfg.engine, session_id=sid)
    grant = agent.require_session_grant(sid)
    deactivate = grant.activate(
        on_activity=lambda act: acc.record_tool_activity(agent, act), read_only=opts.read_only
    )
    try:
        endpoints = agent.build_mcp_endpoints(grant.token, read_only=opts.read_only)
        req = _prepare_turn_request(
            agent, sid, meta, text=text, opts=opts, flags=flags, endpoints=endpoints, acc=acc
        )
        acc.configure_acp_tracker(
            known_mcp_tools=req.known_mcp_tools,
            local_mcp_servers=frozenset(ep.name for ep in endpoints),
            supports_tool_notes=cfg.engine in ACP_ENGINES,
        )
        callbacks = EngineTurnCallbacks(
            on_text_delta=lambda delta: acc.record_text(agent, delta),
            on_thinking_delta=lambda delta: acc.record_thinking(agent, delta),
            on_context_usage=lambda u: agent.emit_event(
                "context_usage", u.to_dict(), session_id=sid
            ),
            on_tool_note=lambda note: acc.record_tool_note(agent, note),
        )
        if agent.is_cancel_requested_for(sid):
            return EngineTurnResult(text="", stopped=True)
        return _run_engine_with_thread_recovery(
            agent,
            sid,
            engine,
            cfg,
            req=req,
            callbacks=callbacks,
            acc=acc,
            isolated_thread=opts.isolated_thread,
        )
    finally:
        try:
            deactivate()
        except Exception:
            _logger.debug("Ignoring grant deactivation error", exc_info=True)


def execute_chat_turn(agent: ChatAgent, text: str, opts: TurnOptions) -> bool:
    """Execute one user turn against the configured CLI engine and persist outputs."""
    sid = opts.session_id or agent.active_session_id
    if agent.is_session_deleted(sid):
        return False
    meta = _maybe_auto_compact_before_turn(agent, sid, agent.store.load_metadata(sid), opts)
    if meta is None:
        return False

    user_msg = ChatMessage(
        id=new_agent_id("msg"),
        role="user",
        text=text if not opts.read_only else f"/debug {text}",
        attachments=opts.attachments,
        client_message_id=opts.client_message_id,
        metadata={"read_only": opts.read_only},
    )
    agent.runtime_hub.persist_user_message_and_begin_turn(sid, user_msg)
    flags = _compute_title_flags(agent, sid, meta)
    acc = _TurnAccumulator(sid=sid, activities=[], turn_parts=[], parts_lock=threading.Lock())
    if not agent.set_status_if_not_cancelled("running", "Starting agent turn", session_id=sid):
        res = EngineTurnResult(text="", stopped=True)
        _persist_turn_result(agent, sid, None, result=res, acc=acc, opts=opts, flags=flags)
        return False

    agent.set_active_qa_recorder(acc.record_qa_part, session_id=sid)
    turn_started_at = time.monotonic()
    cfg: EngineConfig | None = None
    try:
        if agent.is_cancel_requested_for(sid):
            result = EngineTurnResult(text="", stopped=True)
        else:
            cfg = agent.build_engine_config(session_id=sid)
            result = _run_configured_engine_turn(
                agent, sid, meta, cfg, text=text, opts=opts, flags=flags, acc=acc
            )
        _persist_turn_result(agent, sid, cfg, result=result, acc=acc, opts=opts, flags=flags)
    except Exception as error:  # noqa: BLE001
        if isinstance(error, FileNotFoundError) and agent.is_session_deleted(sid):
            return False
        engine_name = (
            cfg.engine
            if cfg is not None
            else agent.bridge.controller().settings.agent.engine.strip().lower()
        )
        _report_turn_error(
            agent, sid, engine_name=engine_name, started_at=turn_started_at, error=error
        )
        return False
    else:
        dashboard_analytics.track_agent_turn_finished(
            engine=cfg.engine if cfg is not None else "",
            outcome="cancelled" if result.stopped else "ok",
            duration_sec=round(time.monotonic() - turn_started_at),
        )
        return not result.stopped
    finally:
        agent.set_active_qa_recorder(None, session_id=sid)


def _persist_compact_result(
    agent: ChatAgent,
    sid: str,
    res: CompactionResult,
    *,
    emit_idle_after: bool,
) -> None:
    if agent.is_session_deleted(sid):
        return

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
    agent.runtime_hub.persist_system_message(sid, sys_msg)
    agent.emit_event(
        "compacted",
        {
            "ok": res.ok,
            "detail": res.detail,
            "context_usage": meta.context_usage.to_dict(),
            "compaction_count": meta.compaction_count,
        },
        session_id=sid,
    )
    if emit_idle_after:
        agent.set_status("idle", session_id=sid)


def _deactivate_quietly(fn: Callable[[], None] | None, label: str) -> None:
    if fn is None:
        return
    try:
        fn()
    except Exception:
        _logger.debug("Ignoring %s deactivation error", label, exc_info=True)


def run_compact_turn(
    agent: ChatAgent,
    *,
    emit_idle_after: bool = True,
    session_id: str | None = None,
) -> CompactionResult:
    """Compact conversation context on the target session."""
    sid = session_id or agent.active_session_id
    if agent.is_session_deleted(sid):
        return CompactionResult(ok=False, detail="Session deleted.")
    if not agent.set_status_if_not_cancelled(
        "compacting", "Compacting conversation context", session_id=sid
    ):
        if emit_idle_after:
            agent.set_status("idle", session_id=sid)
        return CompactionResult(ok=False, detail="Compaction cancelled.")
    meta = agent.store.load_metadata(sid)
    deactivate: Callable[[], None] | None = None
    try:
        cfg = agent.build_engine_config(session_id=sid)
        engine = agent.get_engine(cfg.engine, session_id=sid)
        grant = agent.require_session_grant(sid)
        deactivate = grant.activate(read_only=True)
        endpoints = agent.build_mcp_endpoints(grant.token, read_only=True)
        extra_names = [ep.name for ep in endpoints if ep.name != MCP_DASHBOARD_SERVER_NAME]
        sys_prompt = build_system_prompt(
            extra_servers=extra_names,
            prompt_fragments=agent.server.system_prompt_fragments(),
        )
        if agent.is_cancel_requested_for(sid):
            if emit_idle_after:
                agent.set_status("idle", session_id=sid)
            return CompactionResult(ok=False, detail="Compaction cancelled.")
        res = engine.compact(
            cfg,
            thread_id=meta.thread_id,
            mcp_servers=endpoints,
            system_prompt=sys_prompt,
            current_usage=meta.context_usage,
            is_cancelled=lambda: agent.is_cancel_requested_for(sid),
        )
        _persist_compact_result(agent, sid, res, emit_idle_after=emit_idle_after)
    except Exception as error:  # noqa: BLE001
        if agent.is_session_deleted(sid):
            return CompactionResult(ok=False, detail="Session deleted.")
        err_text = str(error) or type(error).__name__
        agent.runtime_hub.report_turn_error(sid, err_text)
        return CompactionResult(ok=False, detail=err_text)
    else:
        return res
    finally:
        _deactivate_quietly(deactivate, "compact grant")


def run_selfcheck_turn(
    agent: ChatAgent,
    *,
    full: bool = False,
    emit_idle_after: bool = True,
    session_id: str | None = None,
) -> SelfCheckReport:
    """Run ``/selfcheck`` and record the Markdown report in the target session."""
    sid = session_id or agent.active_session_id
    if agent.is_session_deleted(sid):
        return SelfCheckReport(ok=False, full=full, steps=())
    if not agent.set_status_if_not_cancelled("running", "Running /selfcheck", session_id=sid):
        if emit_idle_after:
            agent.set_status("idle", session_id=sid)
        return SelfCheckReport(ok=False, full=full, steps=())
    try:
        agent_cfg = agent.bridge.controller().settings.agent
        eng = None
        cfg = None
        if agent_cfg.engine:
            cfg = agent.build_engine_config(session_id=sid)
            eng = agent.get_engine(cfg.engine, session_id=sid)
        report = run_selfcheck(
            agent.server,
            engine=eng,
            engine_config=cfg,
            full=full,
            mcp_endpoints_factory=lambda tok: agent.build_mcp_endpoints(tok, read_only=True),
            is_cancelled=lambda: agent.is_cancel_requested_for(sid),
        )
        if not agent.is_session_deleted(sid):
            msg = ChatMessage(
                id=new_agent_id("msg"),
                role="system",
                text=report.to_markdown(),
                metadata={"selfcheck": report.to_dict()},
            )
            agent.runtime_hub.persist_system_message(sid, msg)
            if emit_idle_after:
                agent.set_status("idle", session_id=sid)
    except Exception as error:  # noqa: BLE001
        if agent.is_session_deleted(sid):
            return SelfCheckReport(ok=False, full=full, steps=())
        err_text = str(error) or type(error).__name__
        agent.runtime_hub.report_turn_error(sid, err_text)
        return SelfCheckReport(ok=False, full=full, steps=())
    else:
        return report


def _finish_command_and_drain(agent: ChatAgent, sid: str, *, ok: bool, blocking: bool) -> None:
    if ok:
        agent.drain_queue_from_worker(allow_auto_title=not blocking, session_id=sid)
    else:
        agent.pause_queue_if_non_empty(session_id=sid)
    if not agent.is_session_deleted(sid) and agent.session_status(sid) != "error":
        agent.set_status("idle", session_id=sid)


def _launch_compact_command(agent: ChatAgent, sid: str, *, blocking: bool) -> dict[str, Any]:
    if not agent.try_begin_turn("compacting", "Compacting conversation context", session_id=sid):
        return {"accepted": False, "error": _BUSY_ERROR_MSG, "preserve_draft": True}

    def _run() -> None:
        res = run_compact_turn(agent, emit_idle_after=False, session_id=sid)
        _finish_command_and_drain(agent, sid, ok=res.ok, blocking=blocking)

    return agent.launch_background(_run, blocking=blocking, preserve_draft=True, session_id=sid)


def _launch_selfcheck_command(
    agent: ChatAgent, sid: str, arg: str, *, blocking: bool
) -> dict[str, Any]:
    full = arg.lower() == "full"
    if not agent.try_begin_turn("running", "Running /selfcheck", session_id=sid):
        return {"accepted": False, "error": _BUSY_ERROR_MSG, "preserve_draft": True}

    def _run() -> None:
        run_selfcheck_turn(agent, full=full, emit_idle_after=False, session_id=sid)
        _finish_command_and_drain(agent, sid, ok=True, blocking=blocking)

    return agent.launch_background(_run, blocking=blocking, preserve_draft=True, session_id=sid)


def _launch_debug_command(
    agent: ChatAgent, sid: str, arg: str, attachments: Sequence[UiAttachment], *, blocking: bool
) -> dict[str, Any]:
    question = arg or "Inspect current dashboard state, protocol health, and any errors."
    if not agent.try_begin_turn("running", "Starting agent turn", session_id=sid):
        return {"accepted": False, "error": _BUSY_ERROR_MSG, "preserve_draft": True}
    opts = TurnOptions(
        session_id=sid,
        attachments=tuple(attachments),
        read_only=True,
        isolated_thread=True,
        allow_auto_title=not blocking,
        emit_idle_on_finish=False,
    )

    def _run() -> None:
        ok = execute_chat_turn(agent, question, opts)
        _finish_command_and_drain(agent, sid, ok=ok, blocking=blocking)

    return agent.launch_background(_run, blocking=blocking, session_id=sid)


def dispatch_slash_command(  # noqa: PLR0913
    agent: ChatAgent,
    cmd: str,
    arg: str,
    attachments: Sequence[UiAttachment],
    *,
    blocking: bool,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Dispatch parsed ``/compact``, ``/selfcheck``, ``/debug``, or unknown slash commands."""
    sid = session_id or agent.active_session_id
    if cmd.startswith("unknown:"):
        bad = cmd.split(":", 1)[1]
        err = f"Unknown slash command {bad!r}. Supported commands: /compact, /debug, /selfcheck."
        agent.emit_event("error", {"error": err}, session_id=sid)
        return {"accepted": False, "error": err, "preserve_draft": True}
    if cmd == "/compact":
        return _launch_compact_command(agent, sid, blocking=blocking)
    if cmd == "/selfcheck":
        return _launch_selfcheck_command(agent, sid, arg, blocking=blocking)
    return _launch_debug_command(agent, sid, arg, attachments, blocking=blocking)
