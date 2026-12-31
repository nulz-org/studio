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
    from nulz.agent.types import (
        AgentEvent,
        AgentEventKind,
        ChatMessage,
        QueuedMessage,
        SessionMetadata,
    )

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


class SessionTitleGuard:
    """Serializes manual session renames and deletions against background auto-title workers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generations: dict[str, int] = {}

    def bump(self, session_id: str) -> int:
        with self._lock:
            nxt = self._generations.get(session_id, 0) + 1
            self._generations[session_id] = nxt
            return nxt

    def snapshot(self, session_id: str) -> int:
        with self._lock:
            return self._generations.get(session_id, 0)

    def is_stale(self, session_id: str, generation: int) -> bool:
        with self._lock:
            return self._generations.get(session_id, 0) != generation

    def apply_if_fresh(
        self,
        session_id: str,
        generation: int,
        store: SessionStore,
        mutator: Callable[[SessionMetadata], bool],
    ) -> bool:
        applied = False
        with self._lock:
            if self._generations.get(session_id, 0) != generation:
                return False

            def _wrapped(meta: SessionMetadata) -> bool:
                nonlocal applied
                applied = bool(mutator(meta))
                return applied

            store.update_metadata(session_id, _wrapped)
        return applied

    def rename(
        self,
        store: SessionStore,
        session_id: str,
        cleaned_title: str,
        *,
        source: str = "user",
    ) -> SessionMetadata:
        with self._lock:
            if cleaned_title:
                self._generations[session_id] = self._generations.get(session_id, 0) + 1

                def _apply(meta: SessionMetadata) -> bool:
                    meta.title = cleaned_title
                    meta.title_source = source
                    return True

                return store.update_metadata(session_id, _apply)
            return store.load_metadata(session_id)


@dataclass(frozen=True)
class AutoTitleContext:
    session_id: str
    cfg: EngineConfig
    store: SessionStore
    engine_factory: EngineFactory
    emit: Callable[[str, AgentEventKind, dict[str, Any] | None], None]
    allow_refine: bool = False
    force: bool = False
    target_turns: int = 0
    title_guard: SessionTitleGuard | None = None
    title_generation: int = 0


class AutoTitleScheduler:
    """Coordinates per-session background auto-title workers and queued forced refreshes."""

    def __init__(
        self,
        *,
        store: SessionStore,
        engine_factory: EngineFactory,
        emit: Callable[[str, AgentEventKind, dict[str, Any] | None], None],
    ) -> None:
        self.guard = SessionTitleGuard()
        self._store = store
        self._engine_factory = engine_factory
        self._emit = emit
        self._lock = threading.Lock()
        self._inflight: set[str] = set()
        self._pending_force: dict[str, tuple[EngineConfig, int]] = {}
        self._closed = False

    def is_inflight(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._inflight or session_id in self._pending_force

    def cancel_pending(self, session_id: str) -> None:
        self.guard.bump(session_id)
        with self._lock:
            self._pending_force.pop(session_id, None)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending_force.clear()

    def schedule(
        self,
        session_id: str,
        cfg: EngineConfig,
        *,
        allow_refine: bool = False,
        force: bool = False,
        target_turns: int = 0,
    ) -> None:
        title_gen = self.guard.snapshot(session_id)
        with self._lock:
            if self._closed:
                return
            if session_id in self._inflight:
                if force:
                    self._pending_force[session_id] = (cfg, title_gen)
                return
            self._inflight.add(session_id)
        self._start_worker(
            AutoTitleContext(
                session_id=session_id,
                cfg=cfg,
                store=self._store,
                engine_factory=self._engine_factory,
                emit=self._emit,
                allow_refine=allow_refine,
                force=force,
                target_turns=target_turns,
                title_guard=self.guard,
                title_generation=title_gen,
            )
        )

    def _start_worker(self, ctx: AutoTitleContext) -> None:
        try:
            threading.Thread(
                target=run_auto_title_worker,
                args=(ctx, lambda sid=ctx.session_id: self._on_worker_done(sid)),
                daemon=True,
                name="dashboard-auto-title",
            ).start()
        except Exception:
            with self._lock:
                self._inflight.discard(ctx.session_id)
            raise

    def _on_worker_done(self, session_id: str) -> None:
        with self._lock:
            if self._closed:
                self._pending_force.pop(session_id, None)
                self._inflight.discard(session_id)
                return
            pending = self._pending_force.pop(session_id, None)
            if pending is None:
                self._inflight.discard(session_id)
                return
        pending_cfg, pending_gen = pending
        if self.guard.is_stale(session_id, pending_gen):
            with self._lock:
                self._inflight.discard(session_id)
            return
        try:
            self._start_worker(
                AutoTitleContext(
                    session_id=session_id,
                    cfg=pending_cfg,
                    store=self._store,
                    engine_factory=self._engine_factory,
                    emit=self._emit,
                    allow_refine=True,
                    force=True,
                    target_turns=0,
                    title_guard=self.guard,
                    title_generation=pending_gen,
                )
            )
        except Exception:
            _logger.debug(
                "Failed to start queued forced auto-title worker for %s",
                session_id,
                exc_info=True,
            )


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


def _is_ctx_title_stale(ctx: AutoTitleContext) -> bool:
    return ctx.title_guard is not None and ctx.title_guard.is_stale(
        ctx.session_id, ctx.title_generation
    )


def _apply_ctx_metadata_update(
    ctx: AutoTitleContext,
    mutator: Callable[[SessionMetadata], bool],
) -> bool:
    if ctx.title_guard is not None:
        return ctx.title_guard.apply_if_fresh(
            ctx.session_id, ctx.title_generation, ctx.store, mutator
        )
    applied = False

    def _wrapped(meta: SessionMetadata) -> bool:
        nonlocal applied
        applied = bool(mutator(meta))
        return applied

    ctx.store.update_metadata(ctx.session_id, _wrapped)
    return applied


def _should_apply_auto_title(
    ctx: AutoTitleContext,
    latest: SessionMetadata,
    initial_state: tuple[str, str],
) -> bool:
    if ctx.force:
        initial_title, initial_source = initial_state
        return not (
            latest.title_source == "user"
            and (latest.title != initial_title or latest.title_source != initial_source)
        )
    return latest.title_source != "user" and (
        ctx.allow_refine or latest.title_source != "auto_model"
    )


def _record_auto_title_keep(ctx: AutoTitleContext, effective_turns: int) -> None:
    def _record_keep(latest: SessionMetadata) -> bool:
        if latest.title_source == "user":
            return False
        latest.title_turns = max(int(latest.title_turns), effective_turns)
        return True

    _apply_ctx_metadata_update(ctx, _record_keep)


def _apply_auto_title_candidate(
    ctx: AutoTitleContext,
    candidate: str,
    effective_turns: int,
    *,
    is_refine: bool,
    initial_state: tuple[str, str] = ("", ""),
) -> None:
    if is_refine and candidate.lower() == "keep":
        _record_auto_title_keep(ctx, effective_turns)
        return
    if not candidate or candidate.lower() == "keep":
        return

    def _apply_candidate(latest: SessionMetadata) -> bool:
        if not _should_apply_auto_title(ctx, latest, initial_state):
            return False
        latest.title = candidate
        latest.title_source = "auto_model"
        latest.title_turns = max(int(latest.title_turns), effective_turns)
        return True

    if _apply_ctx_metadata_update(ctx, _apply_candidate):
        ctx.emit(
            ctx.session_id, "session_updated", {"session_id": ctx.session_id, "title": candidate}
        )


def _apply_heuristic_fallback_title(ctx: AutoTitleContext, first_substantive: str) -> None:
    try:
        fallback = _heuristic_title(first_substantive)
        if fallback is None or not fallback:
            return

        def _apply_fallback(latest: SessionMetadata) -> bool:
            if latest.title_source != "default":
                return False
            latest.title = fallback
            latest.title_source = "heuristic"
            return True

        if _apply_ctx_metadata_update(ctx, _apply_fallback):
            ctx.emit(
                ctx.session_id,
                "session_updated",
                {"session_id": ctx.session_id, "title": fallback},
            )
    except Exception:
        _logger.debug("Ignoring heuristic title fallback error", exc_info=True)


def run_auto_title_worker(ctx: AutoTitleContext, on_done: Callable[[], None]) -> None:
    """Run an isolated one-shot engine worker to generate or refine a session title."""
    temp_engine: AgentEngine | None = None
    candidate = ""
    first_substantive = ""
    try:
        if _is_ctx_title_stale(ctx):
            return
        meta = ctx.store.load_metadata(ctx.session_id)
        if not ctx.force and (
            meta.title_source == "user"
            or (not ctx.allow_refine and meta.title_source == "auto_model")
        ):
            return
        initial_title = meta.title
        initial_title_source = meta.title_source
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
        if _is_ctx_title_stale(ctx):
            return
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
        _apply_auto_title_candidate(
            ctx,
            candidate,
            effective_turns,
            is_refine=is_refine,
            initial_state=(initial_title, initial_title_source),
        )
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
