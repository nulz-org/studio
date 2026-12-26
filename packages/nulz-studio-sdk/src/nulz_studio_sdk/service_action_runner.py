"""Managed execution runner for ServiceActionProvider with keepalive and guaranteed cleanup."""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk.service_actions import (
    ServiceActionConfirmationError,
    ServiceActionConflictError,
    ServiceActionError,
    ServiceActionEvent,
    ServiceActionPreconditionError,
    ServiceActionPreconditionResult,
    ServiceActionProvider,
    ServiceActionRegistry,
    ServiceActionResult,
    ServiceActionSafetyError,
    ServiceActionSpec,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping
    from typing import Self

    from nulz_studio_sdk.protocols import ProtocolSession

_logger = logging.getLogger(__name__)
_EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})
_TERMINAL_STATUSES = frozenset({"completed", "stopped", "failed", "cancelled"})


def _session_is_open(session: ProtocolSession) -> bool:
    if not bool(getattr(session, "is_open", True)):
        return False
    conn = getattr(session, "connection", None)
    return not (conn is not None and not bool(getattr(conn, "is_open", True)))


def _session_is_listen_only(session: ProtocolSession) -> bool:
    conn = getattr(session, "connection", None)
    if conn is None:
        return False
    cfg = getattr(conn, "config", None)
    if cfg is not None and bool(getattr(cfg, "listen_only", False)):
        return True
    return bool(getattr(conn, "listen_only", False))


def _require_active_tx_session(session: ProtocolSession, action_label: str) -> None:
    if not _session_is_open(session):
        raise ServiceActionSafetyError(f"Cannot {action_label}: diagnostic session is closed")
    if _session_is_listen_only(session):
        raise ServiceActionSafetyError(
            f"Cannot {action_label}: connection is in listen-only mode (active TX required)"
        )


@dataclass
class _ActiveActionState:
    action_id: str
    provider: ServiceActionProvider
    spec: ServiceActionSpec
    session: ProtocolSession
    started_at: float
    stop_event: threading.Event
    keepalive_thread: threading.Thread | None = None
    keepalive_count: int = 0


def _join_keepalive_thread(state: _ActiveActionState | None) -> None:
    if state is None:
        return
    thread = state.keepalive_thread
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=max(0.25, min(2.0, state.spec.keepalive_interval_s)))


class ServiceActionRunner:
    """Host-managed lifecycle runner enforcing safety gates, mutexes, keepalive, and cleanup."""

    def __init__(
        self,
        registry: ServiceActionRegistry,
        *,
        tx_gate: Callable[[ServiceActionSpec, Mapping[str, Any]], tuple[bool, str]] | None = None,
        on_event: Callable[[ServiceActionEvent], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registry = registry
        self._tx_gate = tx_gate
        self._on_event = on_event
        self._clock = clock
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._active: dict[str, _ActiveActionState] = {}
        self._active_order: list[str] = []
        self._starting: dict[str, ServiceActionSpec] = {}
        self._starting_owners: dict[str, int] = {}
        self._stopping: dict[str, ServiceActionSpec] = {}
        self._stopping_owners: dict[str, int] = {}
        self._session_locks: dict[int, tuple[int, threading.Lock]] = {}
        self._cancel_epoch: int = 0

    def _clear_starting_locked(self, action_id: str) -> None:
        had_spec = self._starting.pop(action_id, None) is not None
        had_owner = self._starting_owners.pop(action_id, None) is not None
        if had_spec or had_owner:
            self._cond.notify_all()

    def _clear_stopping_locked(self, action_id: str) -> None:
        had_spec = self._stopping.pop(action_id, None) is not None
        had_owner = self._stopping_owners.pop(action_id, None) is not None
        if had_spec or had_owner:
            self._cond.notify_all()

    @property
    def cancel_epoch(self) -> int:
        """Current cancellation epoch incremented by ``cancel_pending_starts``/``stop_all``."""
        with self._lock:
            return self._cancel_epoch

    def _acquire_session_lock_ref(self, session: ProtocolSession) -> tuple[int, threading.Lock]:
        key = id(session)
        with self._lock:
            count, lock = self._session_locks.get(key, (0, threading.Lock()))
            self._session_locks[key] = (count + 1, lock)
        return key, lock

    def _release_session_lock_ref(self, key: int) -> None:
        with self._lock:
            entry = self._session_locks.get(key)
            if entry is None:
                return
            count, lock = entry
            if count <= 1:
                self._session_locks.pop(key, None)
            else:
                self._session_locks[key] = (count - 1, lock)

    @contextmanager
    def _session_lock(self, session: ProtocolSession) -> Generator[None]:
        key, lock = self._acquire_session_lock_ref(session)
        try:
            with lock:
                yield
        finally:
            self._release_session_lock_ref(key)

    @contextmanager
    def _try_session_lock(self, session: ProtocolSession) -> Generator[bool]:
        key, lock = self._acquire_session_lock_ref(session)
        acquired = lock.acquire(blocking=False)
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()
            self._release_session_lock_ref(key)

    def cancel_pending_starts(self) -> None:
        """Non-blocking cancellation of any in-flight ``start()`` calls."""
        with self._lock:
            self._cancel_epoch += 1

    def in_flight_target_ids(self) -> frozenset[str]:
        """Return normalized target IDs for all active, starting, and stopping actions."""
        with self._lock:
            return frozenset(
                spec.target_id.strip().lower() for _aid, spec in self._in_flight_specs_locked()
            )

    def _emit(self, event: ServiceActionEvent) -> None:
        cb = self._on_event
        if cb is None:
            return
        try:
            cb(event)
        except Exception:
            _logger.debug("ServiceActionRunner event callback failed", exc_info=True)

    def active_action_ids(self, *, target_id: str | None = None) -> tuple[str, ...]:
        want = target_id.strip().lower() if target_id is not None and target_id.strip() else None
        with self._lock:
            return tuple(
                aid
                for aid in self._active_order
                if aid in self._active
                and (want is None or self._active[aid].spec.target_id.strip().lower() == want)
            )

    def has_active_actions(self) -> bool:
        with self._lock:
            return bool(self._active or self._starting or self._stopping)

    def _resolve_or_raise(self, action_id: str) -> tuple[ServiceActionProvider, ServiceActionSpec]:
        resolved = self._registry.resolve_action(action_id)
        if resolved is None:
            raise ServiceActionError(f"Unknown service action: {action_id!r}")
        return resolved

    def _in_flight_specs_locked(self) -> list[tuple[str, ServiceActionSpec]]:
        items: list[tuple[str, ServiceActionSpec]] = [
            (aid, st.spec) for aid, st in self._active.items()
        ]
        items.extend(self._starting.items())
        items.extend(self._stopping.items())
        return items

    def _check_mutex_locked(self, spec: ServiceActionSpec) -> None:
        if spec.action_id in self._active or spec.action_id in self._starting:
            raise ServiceActionConflictError(
                f"Service action {spec.action_id!r} is already running"
            )
        if spec.action_id in self._stopping:
            raise ServiceActionConflictError(
                f"Service action {spec.action_id!r} is currently stopping"
            )
        target_key = spec.target_id.strip().lower()
        for existing_id, existing_spec in self._in_flight_specs_locked():
            existing_target = existing_spec.target_id.strip().lower()
            if existing_target != target_key:
                continue
            if spec.exclusive_target or existing_spec.exclusive_target:
                raise ServiceActionConflictError(
                    f"Service action {spec.action_id!r} conflicts with active exclusive action "
                    f"{existing_id!r} on target {spec.target_id!r}"
                )
            if (
                spec.mutex_group
                and existing_spec.mutex_group
                and spec.mutex_group == existing_spec.mutex_group
            ):
                raise ServiceActionConflictError(
                    f"Service action {spec.action_id!r} conflicts with active action "
                    f"{existing_id!r} in mutex group {spec.mutex_group!r}"
                )

    def check_preconditions(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        live_values: Mapping[str, Any] = _EMPTY_MAPPING,
    ) -> tuple[ServiceActionPreconditionResult, ...]:
        """Evaluate live and declarative preconditions for ``action_id``."""
        provider, _spec = self._resolve_or_raise(action_id)
        with self._session_lock(session):
            return tuple(provider.check_preconditions(session, action_id, live_values=live_values))

    def _run_keepalive_tick(
        self,
        state: _ActiveActionState,
        interval_s: float,
    ) -> tuple[str, str, int]:
        """Execute one non-blocking keepalive tick; returns ``(outcome, error, count)``."""
        with self._try_session_lock(state.session) as acquired:
            if not acquired:
                return ("skip", "", 0)
            with self._lock:
                if state.stop_event.is_set() or self._active.get(state.action_id) is not state:
                    return ("stop", "", 0)
            if not _session_is_open(state.session):
                return ("closed", "", 0)
            try:
                state.provider.keepalive(
                    state.session,
                    state.action_id,
                    timeout_s=min(0.5, interval_s),
                )
            except Exception as exc:  # noqa: BLE001
                _logger.warning("Keepalive failed for service action %s: %s", state.action_id, exc)
                return ("error", str(exc), 0)
            with self._lock:
                if state.stop_event.is_set() or self._active.get(state.action_id) is not state:
                    return ("stop", "", 0)
                state.keepalive_count += 1
                return ("sent", "", state.keepalive_count)

    def _start_keepalive(self, state: _ActiveActionState) -> None:
        if not state.spec.requires_keepalive:
            return
        interval_s = state.spec.keepalive_interval_s

        def _loop() -> None:
            while not state.stop_event.wait(interval_s):
                outcome, err, ka_count = self._run_keepalive_tick(state, interval_s)
                if outcome == "stop":
                    return
                if outcome == "closed":
                    break
                if outcome == "error":
                    self._handle_keepalive_failure(state.action_id, err)
                    return
                if outcome == "sent":
                    self._emit(
                        ServiceActionEvent(
                            action_id=state.action_id,
                            target_id=state.spec.target_id,
                            status="running",
                            message=f"keepalive #{ka_count}",
                            keepalive_count=ka_count,
                        )
                    )
            if not state.stop_event.is_set():
                self._handle_keepalive_failure(state.action_id, "diagnostic session closed")

        thread = threading.Thread(
            target=_loop,
            name=f"service-action-keepalive-{state.action_id}",
            daemon=True,
        )
        state.keepalive_thread = thread
        thread.start()

    def _handle_keepalive_failure(self, action_id: str, reason: str) -> None:
        with suppress(Exception):
            self.stop(action_id, reason=f"disconnect:{reason}")

    def _detach_state(
        self,
        action_id: str,
        *,
        expected: _ActiveActionState | None = None,
        mark_stopping: bool = False,
        join: bool = True,
    ) -> _ActiveActionState | None:
        with self._lock:
            current = self._active.get(action_id)
            if current is None or (expected is not None and current is not expected):
                return None
            state = self._active.pop(action_id)
            if action_id in self._active_order:
                self._active_order.remove(action_id)
            if mark_stopping:
                self._stopping[action_id] = state.spec
                self._stopping_owners[action_id] = threading.get_ident()
        state.stop_event.set()
        if join:
            _join_keepalive_thread(state)
        return state

    def _cleanup_cancelled_inflight(
        self,
        provider: ServiceActionProvider,
        spec: ServiceActionSpec,
        session: ProtocolSession,
        eff_timeout: float,
        *,
        call_stop: bool,
    ) -> None:
        if call_stop:
            with self._session_lock(session):
                if _session_is_open(session) and not _session_is_listen_only(session):
                    with suppress(Exception):
                        provider.stop_action(
                            session, spec.action_id, timeout_s=min(eff_timeout, 2.0)
                        )
        self._emit(
            ServiceActionEvent(
                action_id=spec.action_id,
                target_id=spec.target_id,
                status="cancelled",
                message="cancelled by stop_all or transport disconnect during start",
            )
        )

    def _validate_start_gates(
        self,
        session: ProtocolSession,
        spec: ServiceActionSpec,
        params: Mapping[str, Any] | None,
        *,
        confirmed: bool,
    ) -> Mapping[str, Any]:
        _require_active_tx_session(session, f"start service action {spec.action_id!r}")
        if (spec.requires_confirmation or spec.commits_nvm) and confirmed is not True:
            raise ServiceActionConfirmationError(
                f"Service action {spec.action_id!r} requires explicit operator confirmation "
                "(confirmed=True)"
            )
        validated = spec.validate_params(params)
        if self._tx_gate is not None:
            allowed, gate_reason = self._tx_gate(spec, validated)
            if not allowed:
                raise ServiceActionSafetyError(
                    gate_reason or f"CAN TX gate denied service action {spec.action_id!r}"
                )
        return validated

    def _commit_running_state(
        self,
        provider: ServiceActionProvider,
        spec: ServiceActionSpec,
        session: ProtocolSession,
        start_epoch: int,
        eff_timeout: float,
    ) -> None:
        state = _ActiveActionState(
            action_id=spec.action_id,
            provider=provider,
            spec=spec,
            session=session,
            started_at=self._clock(),
            stop_event=threading.Event(),
        )
        with self._lock:
            if self._cancel_epoch != start_epoch:
                self._clear_starting_locked(spec.action_id)
                cancelled = True
            else:
                self._active[spec.action_id] = state
                self._active_order.append(spec.action_id)
                self._clear_starting_locked(spec.action_id)
                cancelled = False
        if cancelled:
            self._cleanup_cancelled_inflight(provider, spec, session, eff_timeout, call_stop=True)
            raise ServiceActionError(
                f"Service action {spec.action_id!r} cancelled during disconnect/stop_all"
            )
        self._start_keepalive(state)

    def _invoke_start_action(  # noqa: PLR0913
        self,
        provider: ServiceActionProvider,
        spec: ServiceActionSpec,
        session: ProtocolSession,
        validated_params: Mapping[str, Any],
        *,
        confirmed: bool,
        eff_timeout: float,
    ) -> ServiceActionResult:
        try:
            with self._session_lock(session):
                return provider.start_action(
                    session,
                    spec.action_id,
                    validated_params,
                    confirmed=confirmed,
                    timeout_s=eff_timeout,
                )
        except Exception as exc:
            with self._session_lock(session):
                if _session_is_open(session) and not _session_is_listen_only(session):
                    with suppress(Exception):
                        provider.stop_action(
                            session, spec.action_id, timeout_s=min(eff_timeout, 2.0)
                        )
            self._emit(
                ServiceActionEvent(
                    action_id=spec.action_id,
                    target_id=spec.target_id,
                    status="failed",
                    message=str(exc),
                )
            )
            raise

    def start(  # noqa: PLR0913
        self,
        session: ProtocolSession,
        action_id: str,
        params: Mapping[str, Any] | None = None,
        *,
        confirmed: bool = False,
        live_values: Mapping[str, Any] = _EMPTY_MAPPING,
        timeout_s: float | None = None,
        expected_cancel_epoch: int | None = None,
    ) -> ServiceActionResult:
        """Validate safety gates, preconditions, and mutexes, then start ``action_id``."""
        provider, spec = self._resolve_or_raise(action_id)
        validated_params = self._validate_start_gates(session, spec, params, confirmed=confirmed)
        eff_timeout = spec.timeout_s if timeout_s is None else float(timeout_s)
        with self._lock:
            if expected_cancel_epoch is not None and self._cancel_epoch != expected_cancel_epoch:
                raise ServiceActionError(f"Service action {action_id!r} cancelled before execution")
            self._check_mutex_locked(spec)
            self._starting[action_id] = spec
            self._starting_owners[action_id] = threading.get_ident()
            start_epoch = self._cancel_epoch

        try:
            with self._session_lock(session):
                pre_results = tuple(
                    provider.check_preconditions(session, action_id, live_values=live_values)
                )
            failed_blocking = [res for res in pre_results if res.blocking and not res.passed]
            if failed_blocking:
                details = "; ".join(f"{res.label} ({res.detail})" for res in failed_blocking)
                raise ServiceActionPreconditionError(
                    f"Preconditions not met for {spec.name}: {details}",
                    results=pre_results,
                )

            with self._lock:
                cancelled_before = self._cancel_epoch != start_epoch
                if cancelled_before:
                    self._clear_starting_locked(action_id)
            if cancelled_before:
                self._cleanup_cancelled_inflight(
                    provider, spec, session, eff_timeout, call_stop=False
                )
                raise ServiceActionError(f"Service action {action_id!r} cancelled before execution")

            result = self._invoke_start_action(
                provider,
                spec,
                session,
                validated_params,
                confirmed=confirmed,
                eff_timeout=eff_timeout,
            )
            if not result.completed and result.status == "running":
                self._commit_running_state(provider, spec, session, start_epoch, eff_timeout)
        finally:
            with self._lock:
                self._clear_starting_locked(action_id)

        self._emit(
            ServiceActionEvent(
                action_id=action_id,
                target_id=spec.target_id,
                status=result.status,
                message=result.message,
                result=result,
            )
        )
        return result

    def update(
        self,
        action_id: str,
        params: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        """Update live parameters on a currently running service action."""
        with self._lock:
            state = self._active.get(action_id)
        if state is None:
            raise ServiceActionError(f"Service action {action_id!r} is not currently active")
        if not state.spec.supports_update:
            raise ServiceActionError(f"Service action {action_id!r} does not support live updates")
        validated_params = state.spec.validate_params(params)
        if self._tx_gate is not None:
            allowed, gate_reason = self._tx_gate(state.spec, validated_params)
            if not allowed:
                raise ServiceActionSafetyError(
                    gate_reason or f"CAN TX gate denied update for service action {action_id!r}"
                )
        eff_timeout = state.spec.timeout_s if timeout_s is None else float(timeout_s)
        detached: _ActiveActionState | None = None
        with self._session_lock(state.session):
            with self._lock:
                still_active = (
                    not state.stop_event.is_set() and self._active.get(action_id) is state
                )
            if not still_active:
                raise ServiceActionError(f"Service action {action_id!r} is no longer active")
            _require_active_tx_session(state.session, f"update service action {action_id!r}")
            result = state.provider.update_action(
                state.session,
                action_id,
                validated_params,
                timeout_s=eff_timeout,
            )
            is_terminal = result.completed or result.status in _TERMINAL_STATUSES
            if is_terminal:
                detached = self._detach_state(action_id, expected=state, join=False)
            with self._lock:
                should_emit = is_terminal or (
                    not state.stop_event.is_set() and self._active.get(action_id) is state
                )
                ka_count = state.keepalive_count
        _join_keepalive_thread(detached)
        if should_emit:
            self._emit(
                ServiceActionEvent(
                    action_id=action_id,
                    target_id=state.spec.target_id,
                    status=result.status,
                    message=result.message,
                    result=result,
                    keepalive_count=ka_count,
                )
            )
        return result

    def poll(
        self,
        action_id: str,
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        """Poll status of a currently running service action."""
        with self._lock:
            state = self._active.get(action_id)
        if state is None:
            raise ServiceActionError(f"Service action {action_id!r} is not currently active")
        if not state.spec.supports_poll:
            raise ServiceActionError(
                f"Service action {action_id!r} does not support status polling"
            )
        eff_timeout = state.spec.timeout_s if timeout_s is None else float(timeout_s)
        detached: _ActiveActionState | None = None
        with self._session_lock(state.session):
            with self._lock:
                still_active = (
                    not state.stop_event.is_set() and self._active.get(action_id) is state
                )
            if not still_active:
                raise ServiceActionError(f"Service action {action_id!r} is no longer active")
            _require_active_tx_session(state.session, f"poll service action {action_id!r}")
            result = state.provider.poll_action(state.session, action_id, timeout_s=eff_timeout)
            is_terminal = result.completed or result.status in _TERMINAL_STATUSES
            if is_terminal:
                detached = self._detach_state(action_id, expected=state, join=False)
            with self._lock:
                should_emit = is_terminal or (
                    not state.stop_event.is_set() and self._active.get(action_id) is state
                )
                ka_count = state.keepalive_count
        _join_keepalive_thread(detached)
        if should_emit:
            self._emit(
                ServiceActionEvent(
                    action_id=action_id,
                    target_id=state.spec.target_id,
                    status=result.status,
                    message=result.message,
                    result=result,
                    keepalive_count=ka_count,
                )
            )
        return result

    def stop(
        self,
        action_id: str,
        *,
        reason: str = "operator",
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        """Stop ``action_id``, halt keepalive, and return control to the ECU."""
        state = self._detach_state(action_id, mark_stopping=True)
        if state is None:
            return ServiceActionResult(
                action_id=action_id,
                status="stopped",
                message="already stopped",
                completed=True,
            )
        eff_timeout = min(state.spec.timeout_s, 3.0) if timeout_s is None else float(timeout_s)
        event_to_emit: ServiceActionEvent | None = None
        result_to_return: ServiceActionResult | None = None
        caught_exc: Exception | None = None
        try:
            with self._session_lock(state.session):
                if not _session_is_open(state.session) or _session_is_listen_only(state.session):
                    fallback = ServiceActionResult(
                        action_id=action_id,
                        status="cancelled" if reason.startswith("disconnect") else "stopped",
                        message=f"stopped locally ({reason}); session unavailable",
                        completed=True,
                    )
                    event_to_emit = ServiceActionEvent(
                        action_id=action_id,
                        target_id=state.spec.target_id,
                        status=fallback.status,
                        message=fallback.message,
                        result=fallback,
                        keepalive_count=state.keepalive_count,
                    )
                    result_to_return = fallback
                else:
                    try:
                        result = state.provider.stop_action(
                            state.session, action_id, timeout_s=eff_timeout
                        )
                    except Exception as exc:  # noqa: BLE001
                        event_to_emit = ServiceActionEvent(
                            action_id=action_id,
                            target_id=state.spec.target_id,
                            status="cancelled" if reason.startswith("disconnect") else "failed",
                            message=str(exc),
                            keepalive_count=state.keepalive_count,
                        )
                        caught_exc = exc
                    else:
                        event_to_emit = ServiceActionEvent(
                            action_id=action_id,
                            target_id=state.spec.target_id,
                            status=result.status,
                            message=result.message or f"stopped ({reason})",
                            result=result,
                            keepalive_count=state.keepalive_count,
                        )
                        result_to_return = result
        finally:
            with self._lock:
                self._clear_stopping_locked(action_id)
        self._emit(event_to_emit)
        if caught_exc is not None:
            raise caught_exc
        if result_to_return is None:
            return ServiceActionResult(action_id=action_id, status="stopped", completed=True)
        return result_to_return

    def stop_all(
        self,
        *,
        reason: str = "cleanup",
        timeout_s: float | None = None,
    ) -> tuple[tuple[str, ServiceActionResult | Exception], ...]:
        """Stop every active action in LIFO order and wait boundedly for in-flight peers."""
        wait_budget = 5.0 if timeout_s is None else max(0.25, float(timeout_s))
        deadline = time.monotonic() + wait_budget
        me = threading.get_ident()
        outcomes: list[tuple[str, ServiceActionResult | Exception]] = []
        while True:
            with self._cond:
                self._cancel_epoch += 1
                action_ids = list(reversed(self._active_order))
                if not action_ids:
                    peer_inflight = any(
                        owner != me for owner in self._starting_owners.values()
                    ) or any(owner != me for owner in self._stopping_owners.values())
                    if not peer_inflight:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        break
                    self._cond.wait(timeout=min(remaining, 0.25))
                    continue
            for aid in action_ids:
                try:
                    res = self.stop(aid, reason=reason, timeout_s=timeout_s)
                    outcomes.append((aid, res))
                except Exception as exc:  # noqa: BLE001
                    outcomes.append((aid, exc))
        return tuple(outcomes)

    def on_transport_disconnect(self) -> tuple[tuple[str, ServiceActionResult | Exception], ...]:
        """Release all active procedures when the underlying transport disconnects."""
        return self.stop_all(reason="disconnect:transport_closed")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop_all(reason="context_exit")


__all__ = ["ServiceActionRunner"]
