"""Stateful per-turn tracker correlating ACP tool notes, permissions, and local MCP calls."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nulz.agent.acp_tool_parse import (
    MAX_ARGUMENTS_PREVIEW_CHARS,
    MAX_ERROR_CHARS,
    extract_acp_output_preview,
    format_acp_arguments_preview,
    infer_acp_tool_identity,
    truncate_text,
)
from nulz.agent.engine import ToolPermissionRequest, sanitize_single_line
from nulz.agent.types import ToolActivityRecord

if TYPE_CHECKING:
    from collections.abc import Callable

_RUNNING_STATUSES: frozenset[str] = frozenset(
    {"pending", "in_progress", "running", "queued", "waiting"}
)
_SUCCESS_STATUSES: frozenset[str] = frozenset({"completed", "done", "ok", "success", "succeeded"})
_ERROR_STATUSES: frozenset[str] = frozenset(
    {"failed", "error", "cancelled", "canceled", "rejected", "denied", "aborted"}
)


def _pick_str(sources: tuple[dict[str, Any], ...], *keys: str) -> str:
    for src in sources:
        for key in keys:
            val: object = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _pick_meta(update: dict[str, Any]) -> dict[str, Any]:
    raw_meta = update.get("_meta")
    return raw_meta if isinstance(raw_meta, dict) else {}


def _extract_raw_tool_name(update: dict[str, Any], meta: dict[str, Any]) -> str:
    direct = _pick_str((update, meta), "toolName", "tool_name", "name", "tool")
    if direct:
        return direct
    raw_claude = meta.get("claudeCode")
    if isinstance(raw_claude, dict):
        return _pick_str((raw_claude,), "toolName", "tool_name", "name")
    return ""


def _extract_explicit_duration_ms(update: dict[str, Any], meta: dict[str, Any]) -> int | None:
    for src in (update, meta):
        for key in ("durationMs", "duration_ms", "elapsedMs", "elapsed_ms"):
            val = src.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                return round(float(val))
    return None


def _normalize_status(raw_status: str) -> str:
    low = raw_status.strip().lower()
    if low in _SUCCESS_STATUSES:
        return "done"
    if low in _ERROR_STATUSES:
        return "error"
    if low in _RUNNING_STATUSES or not low:
        return "running"
    return "running"


def _first_present_payload(update: dict[str, Any], keys: tuple[str, ...], existing: Any) -> Any:  # noqa: ANN401
    for key in keys:
        val = update.get(key)
        if val is not None and (existing is None or val not in ({}, "", [])):
            return val
    return existing


@dataclass(frozen=True)
class _UnmatchedMcpCompletion:
    tool: str
    status: str
    arguments_preview: str = ""


@dataclass
class _TrackedAcpCall:
    call_id: str
    started_at: float
    raw_tool: str = ""
    server_name: str = ""
    kind: str = ""
    title: str = ""
    raw_input: Any = None
    locations: Any = None
    raw_output: Any = None
    content: Any = None
    error_value: Any = None
    raw_status: str = ""
    explicit_duration_ms: int | None = None
    tool: str = "tool"
    label: str = "tool"
    is_local_mcp: bool = False
    emitted_running: bool = False
    emitted_identity: tuple[str, str] = ("", "")
    seen_note: bool = False
    approved_via_permission: bool = False
    completed: bool = False
    fulfilled_by_mcp: bool = False


@dataclass
class AcpToolActivityTracker:
    """Correlates streamed ACP tool_call updates, permissions, and local MCP calls."""

    known_mcp_tools: frozenset[str] = field(default_factory=frozenset)
    local_mcp_servers: frozenset[str] = field(default_factory=frozenset)
    clock: Callable[[], float] = time.monotonic
    _calls: dict[str, _TrackedAcpCall] = field(default_factory=dict)
    _unmatched_mcp_completions: list[_UnmatchedMcpCompletion] = field(default_factory=list)
    _synth_seq: int = 0

    def configure(
        self,
        *,
        known_mcp_tools: frozenset[str],
        local_mcp_servers: frozenset[str],
    ) -> None:
        self.known_mcp_tools = known_mcp_tools
        self.local_mcp_servers = local_mcp_servers

    def clear(self) -> None:
        self._calls.clear()
        self._unmatched_mcp_completions.clear()
        self._synth_seq = 0

    def _next_synthetic_id(self) -> str:
        self._synth_seq += 1
        return f"acp-synth-{self._synth_seq}"

    def _refresh_identity(self, state: _TrackedAcpCall) -> None:
        tool, label, is_local = infer_acp_tool_identity(
            raw_tool=state.raw_tool,
            server_name=state.server_name,
            kind=state.kind,
            title=state.title,
            raw_input=state.raw_input,
            locations=state.locations,
            known_mcp_tools=self.known_mcp_tools,
            local_mcp_servers=self.local_mcp_servers,
        )
        state.tool = tool
        state.label = label
        state.is_local_mcp = is_local

    def _merge_update(self, state: _TrackedAcpCall, update: dict[str, Any], now: float) -> None:
        meta = _pick_meta(update)
        sources = (update, meta)

        state.raw_tool = _extract_raw_tool_name(update, meta) or state.raw_tool
        state.server_name = (
            _pick_str(sources, "serverName", "mcpServer", "server") or state.server_name
        )
        state.kind = _pick_str(sources, "kind") or state.kind
        raw_title = update.get("title")
        if isinstance(raw_title, str) and raw_title.strip():
            state.title = raw_title.strip()

        state.raw_input = _first_present_payload(
            update, ("rawInput", "arguments", "input"), state.raw_input
        )
        state.locations = _first_present_payload(update, ("locations",), state.locations)
        state.raw_output = _first_present_payload(
            update, ("rawOutput", "output", "result"), state.raw_output
        )
        state.content = _first_present_payload(update, ("content",), state.content)
        if update.get("error") is not None:
            state.error_value = update["error"]
        elif update.get("message") is not None and (
            _normalize_status(str(update.get("status") or "")) == "error"
        ):
            state.error_value = update["message"]

        explicit_dur = _extract_explicit_duration_ms(update, meta)
        if explicit_dur is not None:
            state.explicit_duration_ms = explicit_dur

        prev_status = state.raw_status.strip().lower()
        new_status = str(update.get("status") or "").strip()
        if new_status:
            if prev_status == "pending" and new_status.lower() in {"in_progress", "running"}:
                state.started_at = now
            state.raw_status = new_status

        state.seen_note = True
        self._refresh_identity(state)

    def _build_record(
        self,
        state: _TrackedAcpCall,
        *,
        status: str,
        now: float,
    ) -> ToolActivityRecord:
        tool_name = state.tool
        args_preview = format_acp_arguments_preview(state.raw_input, state.locations)
        if not args_preview and state.title and sanitize_single_line(state.title) != state.title:
            args_preview = truncate_text(state.title, MAX_ARGUMENTS_PREVIEW_CHARS)

        if status == "running":
            return ToolActivityRecord(
                tool=tool_name,
                label=state.label,
                status="running",
                duration_ms=0,
                arguments_preview=args_preview,
                call_id=state.call_id,
            )

        dur_ms = (
            state.explicit_duration_ms
            if state.explicit_duration_ms is not None
            else max(0, round((now - state.started_at) * 1000.0))
        )
        res_preview, err_text = extract_acp_output_preview(
            raw_output=state.raw_output,
            content=state.content,
            error_value=state.error_value,
            raw_status=state.raw_status,
            is_error=(status == "error"),
        )
        return ToolActivityRecord(
            tool=tool_name,
            label=state.label,
            status=status,
            duration_ms=dur_ms,
            arguments_preview=args_preview,
            result_preview=res_preview,
            error=err_text,
            call_id=state.call_id,
        )

    def _find_unmatched_mcp_index(
        self,
        tool: str,
        args_preview: str,
        *,
        status: str | None,
    ) -> int | None:
        fallback_idx: int | None = None
        for idx, entry in enumerate(self._unmatched_mcp_completions):
            if entry.tool != tool:
                continue
            if status is not None and entry.status != status:
                continue
            if args_preview and entry.arguments_preview:
                if entry.arguments_preview == args_preview:
                    return idx
                continue
            if fallback_idx is None:
                fallback_idx = idx
        return fallback_idx

    def _adopt_synth_approved_call(self, state: _TrackedAcpCall) -> None:
        if state.approved_via_permission:
            return
        for key, cand in list(self._calls.items()):
            if (
                key != state.call_id
                and key.startswith("acp-synth-")
                and cand.approved_via_permission
                and not cand.seen_note
                and not cand.completed
                and cand.tool == state.tool
            ):
                state.started_at = max(state.started_at, cand.started_at)
                state.approved_via_permission = True
                del self._calls[key]
                return

    def _resolve_call_state(self, update: dict[str, Any], now: float) -> _TrackedAcpCall:
        meta = _pick_meta(update)
        call_id = _pick_str((update, meta), "toolCallId", "tool_call_id", "callId", "call_id", "id")
        if call_id:
            state = self._calls.get(call_id)
            if state is None:
                state = _TrackedAcpCall(call_id=call_id, started_at=now)
                self._calls[call_id] = state
            return state

        if str(update.get("sessionUpdate") or "") == "tool_call_update":
            for existing in reversed(list(self._calls.values())):
                if not existing.completed and existing.seen_note:
                    return existing
        synth_id = self._next_synthetic_id()
        state = _TrackedAcpCall(call_id=synth_id, started_at=now)
        self._calls[synth_id] = state
        return state

    def _record_running_note(
        self,
        state: _TrackedAcpCall,
        args_preview: str,
        now: float,
    ) -> ToolActivityRecord | None:
        if (
            state.is_local_mcp
            and self._find_unmatched_mcp_index(state.tool, args_preview, status=None) is not None
        ):
            return None
        ident = (state.tool, state.label)
        if state.emitted_running and state.emitted_identity == ident:
            return None
        state.emitted_running = True
        state.emitted_identity = ident
        return self._build_record(state, status="running", now=now)

    def record_note(self, update: dict[str, Any]) -> tuple[ToolActivityRecord | None, bool]:
        """Process one ACP ``tool_call`` / ``tool_call_update`` notification.

        Returns ``(record_to_emit, should_persist)``.
        """
        now = self.clock()
        state = self._resolve_call_state(update, now)
        if state.completed:
            return None, False

        self._merge_update(state, update, now)
        self._adopt_synth_approved_call(state)
        norm_status = _normalize_status(state.raw_status)
        if (
            norm_status == "done"
            and isinstance(state.raw_output, dict)
            and state.raw_output.get("isError") is True
        ):
            norm_status = "error"

        args_preview = format_acp_arguments_preview(state.raw_input, state.locations)
        if norm_status == "running":
            return self._record_running_note(state, args_preview, now), False

        if state.fulfilled_by_mcp:
            state.completed = True
            return None, False
        if state.is_local_mcp:
            idx = self._find_unmatched_mcp_index(state.tool, args_preview, status=norm_status)
            if idx is not None:
                self._unmatched_mcp_completions.pop(idx)
                state.fulfilled_by_mcp = True
                state.completed = True
                return None, False

        state.completed = True
        return self._build_record(state, status=norm_status, now=now), True

    def mark_local_mcp_completed(
        self,
        tool_name: str,
        arguments_preview: str = "",
        *,
        status: str = "done",
    ) -> str:
        """Correlate an authoritative local MCP server completion with an open ACP call.

        Returns the correlated ACP ``call_id`` when matched, or ``""`` otherwise.
        """
        matching: list[_TrackedAcpCall] = [
            st
            for st in self._calls.values()
            if not st.completed
            and not st.fulfilled_by_mcp
            and st.is_local_mcp
            and st.tool == tool_name
        ]
        if matching:
            chosen = matching[0]
            if arguments_preview:
                for cand in matching:
                    if (
                        format_acp_arguments_preview(cand.raw_input, cand.locations)
                        == arguments_preview
                    ):
                        chosen = cand
                        break
            chosen.fulfilled_by_mcp = True
            chosen.completed = True
            return chosen.call_id
        self._unmatched_mcp_completions.append(
            _UnmatchedMcpCompletion(
                tool=tool_name,
                status=status,
                arguments_preview=arguments_preview,
            )
        )
        return ""

    def build_approved_record(self, preq: ToolPermissionRequest) -> ToolActivityRecord:
        """Build one sanitized record for an approved call on non-ACP engines."""
        tool, label, _is_local = infer_acp_tool_identity(
            raw_tool=preq.tool_name,
            server_name=preq.server_name,
            kind=preq.kind,
            title=preq.title,
            raw_input=preq.arguments_preview or None,
            known_mcp_tools=self.known_mcp_tools,
            local_mcp_servers=self.local_mcp_servers,
        )
        return ToolActivityRecord(
            tool=tool,
            label=label,
            status="done",
            duration_ms=0,
            arguments_preview=preq.arguments_preview,
            result_preview="",
            error="",
            call_id=preq.tool_call_id.strip(),
        )

    def on_permission_approved(self, preq: ToolPermissionRequest) -> None:
        """Record post-approval start time without emitting permission boilerplate."""
        now = self.clock()
        call_id = preq.tool_call_id.strip()
        if not call_id:
            tool, _label, _is_local = infer_acp_tool_identity(
                raw_tool=preq.tool_name,
                server_name=preq.server_name,
                kind=preq.kind,
                title=preq.title,
                raw_input=preq.arguments_preview or None,
                known_mcp_tools=self.known_mcp_tools,
                local_mcp_servers=self.local_mcp_servers,
            )
            for existing in reversed(list(self._calls.values())):
                if not existing.completed and existing.seen_note and existing.tool == tool:
                    existing.started_at = now
                    existing.approved_via_permission = True
                    return
            call_id = self._next_synthetic_id()

        state = self._calls.get(call_id)
        if state is None:
            state = _TrackedAcpCall(
                call_id=call_id,
                started_at=now,
                raw_tool=preq.tool_name,
                server_name=preq.server_name,
                kind=preq.kind,
                title=preq.title,
                raw_input=preq.arguments_preview or None,
                approved_via_permission=True,
            )
            self._refresh_identity(state)
            self._calls[call_id] = state
            return
        if not state.completed:
            state.started_at = now
            state.approved_via_permission = True
            state.raw_tool = state.raw_tool or preq.tool_name
            state.server_name = state.server_name or preq.server_name
            state.kind = state.kind or preq.kind
            state.title = state.title or preq.title
            if state.raw_input is None and preq.arguments_preview:
                state.raw_input = preq.arguments_preview
            self._refresh_identity(state)

    def on_permission_denied(
        self,
        preq: ToolPermissionRequest,
        reason: str,
    ) -> ToolActivityRecord | None:
        """Record a denied tool call once with sanitized labels and suppress ACP duplicates."""
        call_id = preq.tool_call_id.strip()
        tool, label, _is_local = infer_acp_tool_identity(
            raw_tool=preq.tool_name,
            server_name=preq.server_name,
            kind=preq.kind,
            title=preq.title,
            known_mcp_tools=self.known_mcp_tools,
            local_mcp_servers=self.local_mcp_servers,
        )
        resolved_tool = tool
        if call_id:
            state = self._calls.get(call_id)
            if state is not None:
                if state.completed:
                    return None
                resolved_tool = state.tool or tool
                label = state.label or label
                state.completed = True
            else:
                self._calls[call_id] = _TrackedAcpCall(
                    call_id=call_id,
                    started_at=self.clock(),
                    tool=tool,
                    label=label,
                    completed=True,
                )

        denied_label = sanitize_single_line(f"{label} (denied)")
        return ToolActivityRecord(
            tool=resolved_tool,
            label=denied_label,
            status="error",
            duration_ms=0,
            arguments_preview=preq.arguments_preview,
            result_preview="",
            error=truncate_text(reason or "Denied by operator", MAX_ERROR_CHARS),
            call_id=call_id,
        )

    def _build_approved_fallback_record(
        self,
        state: _TrackedAcpCall,
        *,
        stopped: bool,
    ) -> ToolActivityRecord:
        args_preview = format_acp_arguments_preview(state.raw_input, state.locations)
        return ToolActivityRecord(
            tool=state.tool,
            label=state.label,
            status="error" if stopped else "done",
            duration_ms=0,
            arguments_preview=args_preview,
            result_preview="",
            error="Cancelled" if stopped else "",
            call_id=state.call_id,
        )

    def finalize_pending(self, *, stopped: bool = False) -> list[ToolActivityRecord]:
        """Flush any in-flight ACP tool calls that did not receive a terminal update."""
        now = self.clock()
        finalized: list[ToolActivityRecord] = []
        expected_status = "error" if stopped else "done"
        for state in self._calls.values():
            if state.completed or state.fulfilled_by_mcp:
                continue
            if not state.seen_note and not state.approved_via_permission:
                continue
            args_preview = format_acp_arguments_preview(state.raw_input, state.locations)
            if state.is_local_mcp:
                idx = self._find_unmatched_mcp_index(
                    state.tool, args_preview, status=expected_status
                )
                if idx is not None:
                    self._unmatched_mcp_completions.pop(idx)
                    state.fulfilled_by_mcp = True
                    state.completed = True
                    continue
            state.completed = True
            if not state.seen_note:
                finalized.append(self._build_approved_fallback_record(state, stopped=stopped))
            elif stopped:
                state.raw_status = "cancelled"
                finalized.append(self._build_record(state, status="error", now=now))
            else:
                finalized.append(self._build_record(state, status="done", now=now))
        return finalized
