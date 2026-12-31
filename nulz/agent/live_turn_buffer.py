"""In-flight live turn progress buffer for per-session UI snapshot and restore."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nulz.agent.types import ToolActivityRecord

_TERMINAL_TOOL_STATUSES: frozenset[str] = frozenset({"done", "ok", "error", "stopped", "denied"})


def _clone_part(part: dict[str, Any]) -> dict[str, Any]:
    copied = dict(part)
    if copied.get("type") == "tool" and isinstance(copied.get("activity"), dict):
        copied["activity"] = dict(copied["activity"])
    elif copied.get("type") == "question_answer" and isinstance(copied.get("items"), list):
        copied["items"] = [dict(i) if isinstance(i, dict) else i for i in copied["items"]]
    return copied


class LiveTurnBuffer:
    """In-flight turn progress buffer capturing live thinking, tools, Q&A, and partial text."""

    def __init__(self) -> None:
        self._active: bool = False
        self._parts: list[dict[str, Any]] = []

    @property
    def active(self) -> bool:
        return self._active

    def begin(self) -> None:
        self._active = True
        self._parts.clear()

    def clear(self) -> None:
        self._active = False
        self._parts.clear()

    def append_thinking(self, delta: str) -> None:
        if not delta:
            return
        self._active = True
        if self._parts and self._parts[-1].get("type") == "thinking":
            self._parts[-1]["text"] += delta
        else:
            self._parts.append({"type": "thinking", "text": delta})

    def _trailing_work_group_start(self) -> int:
        group_start = len(self._parts)
        for idx in range(len(self._parts) - 1, -1, -1):
            if self._parts[idx].get("type") in {"thinking", "tool"}:
                group_start = idx
            else:
                break
        return group_start

    def _running_tool_activities(self, group_start: int) -> list[tuple[int, dict[str, Any]]]:
        matches: list[tuple[int, dict[str, Any]]] = []
        for idx in range(len(self._parts) - 1, group_start - 1, -1):
            part = self._parts[idx]
            act = part.get("activity") if part.get("type") == "tool" else None
            if isinstance(act, dict) and act.get("status") == "running":
                matches.append((idx, act))
        return matches

    def _find_by_call_id(self, call_id: str) -> tuple[int, dict[str, Any]] | None:
        for idx in range(len(self._parts) - 1, -1, -1):
            part = self._parts[idx]
            act = part.get("activity") if part.get("type") == "tool" else None
            if isinstance(act, dict) and act.get("call_id") == call_id:
                return idx, act
        return None

    def _find_running_fallback_index(self, rec: ToolActivityRecord) -> int | None:
        if rec.status == "running":
            return None
        fallback_idx: int | None = None
        for idx, act in self._running_tool_activities(self._trailing_work_group_start()):
            if act.get("tool") == rec.tool:
                if act.get("label") == rec.label:
                    return idx
                if fallback_idx is None:
                    fallback_idx = idx
        return fallback_idx

    def upsert_tool_activity(self, rec: ToolActivityRecord) -> None:
        self._active = True
        rec_dict = rec.to_dict()
        if rec.call_id:
            existing = self._find_by_call_id(rec.call_id)
            if existing is not None:
                idx, prev = existing
                if prev.get("status") in _TERMINAL_TOOL_STATUSES and rec.status == "running":
                    return
                self._parts[idx] = {"type": "tool", "activity": rec_dict}
                return
        match_idx = self._find_running_fallback_index(rec)
        if match_idx is not None:
            self._parts[match_idx] = {"type": "tool", "activity": rec_dict}
            return
        self._parts.append({"type": "tool", "activity": rec_dict})

    def append_text(self, delta: str) -> None:
        if not delta:
            return
        if self._parts and self._parts[-1].get("type") == "text":
            self._parts[-1]["text"] += delta
        elif delta.strip():
            self._active = True
            self._parts.append({"type": "text", "text": delta})

    def append_qa(self, qa_part: dict[str, Any]) -> None:
        self._active = True
        self._parts.append(_clone_part(qa_part))

    def snapshot(self) -> tuple[bool, tuple[dict[str, Any], ...]]:
        return self._active, tuple(_clone_part(p) for p in self._parts)


__all__ = ["LiveTurnBuffer"]
