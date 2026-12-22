"""Chat message queue, slash-command parser, and session auto-titling helpers."""

from __future__ import annotations

import logging
import re
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz.agent.engine import AgentEngine, EngineConfig, EngineTurnRequest

if TYPE_CHECKING:
    from nulz.agent.session_store import SessionStore
    from nulz.agent.types import AgentEvent, AgentEventKind, ChatMessage, QueuedMessage

_logger = logging.getLogger(__name__)

EventListener = Callable[["AgentEvent"], None]
EngineFactory = Callable[[str], AgentEngine]

KNOWN_SLASH_COMMANDS: frozenset[str] = frozenset({"/compact", "/debug", "/selfcheck"})
_SLASH_TOKEN_RE = re.compile(r"^(/[A-Za-z][A-Za-z0-9_-]*)(?:\s+(.*))?$", re.DOTALL)
_TRIVIAL_OPENERS: frozenset[str] = frozenset(
    {
        "hi",
        "hello",
        "hey",
        "test",
        "ok",
        "okay",
        "yes",
        "no",
        "привет",
        "здравствуй",
        "здравствуйте",
        "хай",
        "ку",
        "тест",
        "да",
        "нет",
        "ок",
    }
)


def _clean_session_title(raw: str, *, max_len: int = 56) -> str:
    """Normalize a candidate session title to a single clean line without mid-word truncation."""
    single = " ".join((raw or "").splitlines()).strip()
    for prefix in ("title:", "session title:", "название:", "заголовок:"):
        if single.lower().startswith(prefix):
            single = single[len(prefix) :].strip()
    single = single.strip(" \"'`«»*#-_.,:;!?")
    if not single:
        return ""
    if len(single) <= max_len:
        return single
    cut = single[:max_len].rsplit(" ", 1)[0].strip()
    return (cut or single[:max_len].strip()) + "..."


def _is_substantive_prompt(text: str) -> bool:
    """Return True if a user prompt carries a real task rather than a trivial greeting/ack."""
    cleaned = " ".join((text or "").splitlines()).strip()
    if not cleaned:
        return False
    low = cleaned.strip(" !?.:;,").lower()
    return not (low in _TRIVIAL_OPENERS or len(low) < 8)


def _heuristic_title(text: str) -> str | None:
    """Derive a fallback word-boundary title from the first substantive user prompt."""
    if not _is_substantive_prompt(text):
        return None
    cleaned = " ".join((text or "").splitlines()).strip()
    return _clean_session_title(cleaned, max_len=44) or None


def parse_slash_command(text: str) -> tuple[str, str] | None:
    """Parse a leading slash command while treating filesystem paths as plain text."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    first_token = stripped.split(None, 1)[0]
    if "/" in first_token[1:] or "." in first_token[1:]:
        return None
    match = _SLASH_TOKEN_RE.match(stripped)
    if match is None:
        return None
    cmd = str(match.group(1)).lower()
    raw_arg = match.group(2)
    arg = raw_arg.strip() if isinstance(raw_arg, str) else ""
    if cmd in KNOWN_SLASH_COMMANDS:
        return cmd, arg
    return f"unknown:{cmd}", arg


class ChatQueue:
    """Thread-safe idempotent message queue with auto-drain and pause-on-error semantics."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: deque[QueuedMessage] = deque()
        self._seen_ids: set[str] = set()
        self._paused: bool = False

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def set_paused(self, paused: bool) -> None:  # noqa: FBT001
        with self._lock:
            self._paused = bool(paused) and bool(self._items)

    def has_items(self) -> bool:
        with self._lock:
            return bool(self._items)

    def pause_if_non_empty(self) -> bool:
        with self._lock:
            if self._items:
                self._paused = True
                return True
            self._paused = False
            return False

    def enqueue(self, item: QueuedMessage) -> bool:
        with self._lock:
            if item.client_message_id in self._seen_ids:
                return False
            self._seen_ids.add(item.client_message_id)
            self._items.append(item)
            return True

    def mark_seen(self, client_message_id: str) -> bool:
        """Record a client_message_id as seen; returns False if already processed."""
        with self._lock:
            if client_message_id in self._seen_ids:
                return False
            self._seen_ids.add(client_message_id)
            return True

    def pop_next(self) -> QueuedMessage | None:
        with self._lock:
            if self._paused or not self._items:
                return None
            nxt = self._items.popleft()
            if not self._items:
                self._paused = False
            return nxt

    def remove(self, client_message_id: str) -> bool:
        with self._lock:
            kept = deque(m for m in self._items if m.client_message_id != client_message_id)
            removed = len(kept) != len(self._items)
            self._items = kept
            if not self._items:
                self._paused = False
            return removed

    def clear(self) -> int:
        with self._lock:
            count = len(self._items)
            self._items.clear()
            self._paused = False
            return count

    def snapshot(self) -> tuple[list[QueuedMessage], bool]:
        with self._lock:
            return list(self._items), self._paused


@dataclass(frozen=True)
class AutoTitleContext:
    session_id: str
    cfg: EngineConfig
    store: SessionStore
    engine_factory: EngineFactory
    emit: Callable[[AgentEventKind, dict[str, Any] | None], None]
    allow_refine: bool = False
    force: bool = False
    target_turns: int = 0


def _collect_title_dialog(
    msgs: list[ChatMessage],
) -> tuple[int, str, list[str]]:
    dialog_msgs = [m for m in msgs if m.role in {"user", "assistant"}]
    substantive_count = sum(
        1 for m in dialog_msgs if m.role == "user" and _is_substantive_prompt(m.text)
    )
    first_substantive = ""
    for msg in dialog_msgs:
        if msg.role == "user" and _is_substantive_prompt(msg.text):
            first_substantive = " ".join((msg.text or "").split())[:240]
            break
    selected_msgs = dialog_msgs if len(dialog_msgs) <= 10 else [*dialog_msgs[:2], *dialog_msgs[-8:]]
    excerpt_lines = [
        f"{msg.role}: {snippet}"
        for msg in selected_msgs
        if (snippet := " ".join((msg.text or "").split())[:240])
    ]
    return substantive_count, first_substantive, excerpt_lines


def _build_auto_title_prompt(
    current_title: str,
    excerpt_lines: list[str],
    *,
    is_refine: bool,
) -> str:
    joined = "\n".join(excerpt_lines)
    if is_refine:
        return (
            f"Current session title: {current_title}\n\n"
            "Review the conversation below. If the current title already accurately "
            "summarizes the main engineering task of this conversation, return ONLY "
            "the single word KEEP. Otherwise (especially if the current title only "
            "reflects an introductory check such as available MCP servers, ping, or "
            "connection check, or an earlier subtopic and the user moved on to a "
            "concrete main task), return ONLY a concise 2-5 word noun-phrase topic "
            "title in the user's language (like 'Fuel map review', 'High-RPM knock "
            "analysis', or 'STFT virtual channel'). Do NOT copy imperative "
            "prompt phrasing, quotes, markdown, or a trailing period.\n\n"
            f"{joined}"
        )
    return (
        "Generate a concise 2-5 word noun-phrase topic title summarizing the MAIN "
        "engineering goal of this conversation in the user's language. Ignore "
        "initial warm-up/capability checks (like 'ping' or 'which MCP servers are "
        "available?') if later messages establish a concrete task. Use a crisp "
        "topic name like 'Fuel map review', 'STFT virtual channel', or 'UDS "
        "request check' (do NOT copy the user's imperative prompt phrasing like "
        "'Tune my...' or 'Create...'). Return ONLY the plain title text with no "
        "quotes, no markdown, and no trailing period.\n\n"
        f"{joined}"
    )


def _apply_auto_title_candidate(
    ctx: AutoTitleContext,
    candidate: str,
    effective_turns: int,
    *,
    is_refine: bool,
) -> None:
    if is_refine and candidate.lower() == "keep":
        latest = ctx.store.load_metadata(ctx.session_id)
        if latest.title_source != "user":
            latest.title_turns = max(int(latest.title_turns), effective_turns)
            ctx.store.save_metadata(latest)
        return
    if not candidate or candidate.lower() == "keep":
        return
    latest = ctx.store.load_metadata(ctx.session_id)
    if ctx.force or (
        latest.title_source != "user" and (ctx.allow_refine or latest.title_source != "auto_model")
    ):
        latest.title = candidate
        latest.title_source = "auto_model"
        latest.title_turns = max(int(latest.title_turns), effective_turns)
        ctx.store.save_metadata(latest)
        ctx.emit("session_updated", {"session_id": ctx.session_id, "title": candidate})


def _apply_heuristic_fallback_title(ctx: AutoTitleContext, first_substantive: str) -> None:
    try:
        latest = ctx.store.load_metadata(ctx.session_id)
        if latest.title_source != "default":
            return
        fallback = _heuristic_title(first_substantive)
        if fallback is not None and fallback:
            latest.title = fallback
            latest.title_source = "heuristic"
            ctx.store.save_metadata(latest)
            ctx.emit("session_updated", {"session_id": ctx.session_id, "title": fallback})
    except Exception:
        _logger.debug("Ignoring heuristic title fallback error", exc_info=True)


def run_auto_title_worker(ctx: AutoTitleContext, on_done: Callable[[], None]) -> None:
    """Run an isolated one-shot engine worker to generate or refine a session title."""
    temp_engine: AgentEngine | None = None
    candidate = ""
    first_substantive = ""
    try:
        meta = ctx.store.load_metadata(ctx.session_id)
        if not ctx.force and (
            meta.title_source == "user"
            or (not ctx.allow_refine and meta.title_source == "auto_model")
        ):
            return
        substantive_count, first_substantive, excerpt_lines = _collect_title_dialog(
            ctx.store.load_messages(ctx.session_id)
        )
        if not excerpt_lines:
            return
        effective_turns = max(int(ctx.target_turns), substantive_count)
        is_refine = (
            ctx.allow_refine and not ctx.force and bool(meta.title) and meta.title != "New Session"
        )
        title_prompt = _build_auto_title_prompt(meta.title, excerpt_lines, is_refine=is_refine)
        temp_engine = ctx.engine_factory(ctx.cfg.engine)
        res = temp_engine.run_turn(
            ctx.cfg,
            EngineTurnRequest(
                prompt=title_prompt,
                system_prompt=(
                    "You produce short 2-5 word noun-phrase topic titles only (or KEEP "
                    "when asked to review an already accurate title). Do not call tools."
                ),
                thread_id=None,
                mcp_servers=(),
                read_only=True,
                idle_timeout_s=25.0,
            ),
        )
        candidate = _clean_session_title(res.text, max_len=56)
        _apply_auto_title_candidate(ctx, candidate, effective_turns, is_refine=is_refine)
    except Exception:
        _logger.debug("Auto-title worker failed for session %s", ctx.session_id, exc_info=True)
    finally:
        if not candidate and first_substantive and not ctx.allow_refine and not ctx.force:
            _apply_heuristic_fallback_title(ctx, first_substantive)
        if temp_engine is not None:
            try:
                temp_engine.close()
            except Exception:
                _logger.debug("Ignoring auto-title engine close error", exc_info=True)
        on_done()
