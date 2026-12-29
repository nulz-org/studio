"""Shared types and transport/cleanup helpers for live ProtocolSession management."""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from nulz_studio_sdk.dynamic_watch import canonical_watch_key

from nulz.inbox import ProtocolNotice
from nulz.protocols import (
    EcuInfo,
    NegativeResponseError,
    ProtocolError,
    ProtocolSample,
    ProtocolSession,
)
from nulz.sources import _PCAN_SESSION
from nulz.transport.base import TransportError

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable

    from nulz.diagnostics import DiagnosticTargetSpec
    from nulz.inbox import ProducerPort
    from nulz.protocols.base import ProtocolParameter, ProtocolProvider
    from nulz.transport.base import TransportCapabilities, TransportConnection

ConnectionMode = Literal["idle", "live", "protocol", "demo", "replay"]
DEFAULT_POLL_MAX_CONSECUTIVE_ERRORS = 5
DEFAULT_POLL_NOTICE_COOLDOWN_S = 5.0
_MAX_POLL_RETRY_BACKOFF_S = 0.5
_RETRYABLE_NRC_CODES = frozenset({0x21, 0x25, 0x78})
_WAIT_SLICE_S = 0.05


@dataclass
class ProtocolSessionMeta:
    """Metadata describing an attached diagnostic protocol session."""

    session_id: str
    target_id: str
    display_name: str
    protocol_id: str
    transport_hint: str = "can"
    is_primary: bool = False
    ecu_info: EcuInfo | None = None
    poll_interval_s: float = 0.05
    last_cycle_s: float = 0.0
    smoothed_cycle_s: float = 0.0
    channel_defs: tuple[ProtocolParameter, ...] = ()
    uses_controller_logger_def: bool = True


class _ProtocolSessionSync:
    """Per-session Condition synchronizing poll loop, exclusive borrow, and teardown."""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.poll_active: bool = False
        self.borrow_active: bool = False
        self.borrow_waiters: int = 0
        self.borrow_thread_id: int | None = None
        self.closing: bool = False

    @property
    def pause_requested(self) -> bool:
        return self.borrow_active or self.borrow_waiters > 0

    def is_closing(self) -> bool:
        return self.closing

    def is_borrowed(self) -> bool:
        with self.cond:
            return self.borrow_active or self.borrow_waiters > 0

    def _wait_until_borrowable(
        self,
        session: ProtocolSession,
        *,
        request_stop: bool,
        timeout_s: float,
    ) -> None:
        stop_sent = False
        deadline = time.monotonic() + max(0.01, float(timeout_s))
        while not self.closing and (self.borrow_active or self.poll_active):
            if request_stop and not stop_sent and not self.borrow_active and self.poll_active:
                stop_sent = True
                _request_session_stop(session)
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            self.cond.wait(timeout=remaining)

    def acquire_borrow(
        self,
        session: ProtocolSession,
        session_id: str,
        *,
        request_stop: bool,
        timeout_s: float,
    ) -> None:
        """Wait for exclusive ownership of ``session`` or raise ``ProtocolError``."""
        with self.cond:
            if self.closing:
                raise ProtocolError(f"Protocol session {session_id!r} is closing")
            self.borrow_waiters += 1
            self.cond.notify_all()
            acquired = False
            try:
                self._wait_until_borrowable(session, request_stop=request_stop, timeout_s=timeout_s)
                if self.closing:
                    raise ProtocolError(f"Protocol session {session_id!r} is closing")
                if self.borrow_active or self.poll_active:
                    raise ProtocolError(
                        f"Timed out waiting to borrow protocol session {session_id!r}"
                    )
                self.borrow_active = True
                self.borrow_thread_id = threading.get_ident()
                acquired = True
                clr_stop = getattr(session, "clear_stop", None)
                if callable(clr_stop):
                    clr_stop()
            finally:
                self.borrow_waiters = max(0, self.borrow_waiters - 1)
                if not acquired:
                    self.cond.notify_all()

    def release_borrow(self) -> None:
        with self.cond:
            self.borrow_active = False
            self.borrow_thread_id = None
            self.cond.notify_all()

    def begin_close(
        self,
        session: ProtocolSession | None,
        *,
        wait_for_borrow: bool = True,
        timeout_s: float = 2.0,
    ) -> bool:
        """Mark session closing, wake waiters, signal stop, and optionally wait for borrower."""
        with self.cond:
            self.closing = True
            self.cond.notify_all()
        if session is not None:
            _request_session_stop(session)
        if not wait_for_borrow:
            return True
        cur_tid = threading.get_ident()
        with self.cond:
            deadline = time.monotonic() + max(0.05, float(timeout_s))
            while self.borrow_active and self.borrow_thread_id != cur_tid:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return False
                self.cond.wait(timeout=remaining)
            return not self.borrow_active


def _request_session_stop(session: ProtocolSession) -> None:
    req_stop = getattr(session, "request_stop", None)
    if callable(req_stop):
        req_stop()


def signal_session_detach(
    sync: _ProtocolSessionSync | None,
    session: ProtocolSession,
    *,
    wait_for_borrow: bool,
    timeout_s: float = 2.0,
) -> None:
    if sync is not None:
        sync.begin_close(session, wait_for_borrow=wait_for_borrow, timeout_s=timeout_s)
    else:
        _request_session_stop(session)


def _session_dynamic_watch_provider(session: ProtocolSession) -> Any | None:  # noqa: ANN401
    state_lock = getattr(session, "_state_lock", None)
    if state_lock is not None:
        with state_lock:
            return getattr(session, "_dynamic_watch_provider", None)
    return getattr(session, "_dynamic_watch_provider", None)


def _pop_session_dynamic_watch_provider(session: ProtocolSession) -> Any | None:  # noqa: ANN401
    """Atomically detach and return the dynamic watch provider bound to ``session``."""
    state_lock = getattr(session, "_state_lock", None)
    if state_lock is not None:
        with state_lock:
            prov = getattr(session, "_dynamic_watch_provider", None)
            if prov is not None:
                session._dynamic_watch_provider = None  # noqa: SLF001
            return prov
    prov = getattr(session, "_dynamic_watch_provider", None)
    if prov is not None:
        session._dynamic_watch_provider = None  # noqa: SLF001
    return prov


def _resolve_active_watch_reader(
    session: ProtocolSession,
    sample: ProtocolSample,
) -> tuple[Any, Callable[[object], Any]] | None:
    if getattr(session, "_polls_dynamic_watch_in_poll_once", False):
        return None
    if any(k.startswith("watch:") for k in sample.values):
        return None
    watch_prov = _session_dynamic_watch_provider(session)
    if watch_prov is None:
        return None
    read_fn = getattr(watch_prov, "read_sample", None)
    if not callable(read_fn):
        return None
    status_fn = getattr(watch_prov, "status", None)
    if callable(status_fn) and not getattr(status_fn(), "active", False):
        return None
    return watch_prov, read_fn


def _watch_poll_still_valid(
    session: ProtocolSession,
    watch_prov: Any,  # noqa: ANN401
    stop_ev: threading.Event,
    sync: _ProtocolSessionSync,
) -> bool:
    return (
        not stop_ev.is_set()
        and not sync.is_closing()
        and _session_dynamic_watch_provider(session) is watch_prov
    )


def _read_watch_sample_locked(
    session: ProtocolSession,
    watch_prov: Any,  # noqa: ANN401
    read_fn: Callable[[object], Any],
    stop_ev: threading.Event,
    sync: _ProtocolSessionSync,
) -> object:
    # Strict lock order: session._lock is always outermost, session._state_lock inner.
    io_lock = getattr(session, "_lock", None)
    ctx = io_lock if io_lock is not None else contextlib.nullcontext()
    with ctx:
        if not _watch_poll_still_valid(session, watch_prov, stop_ev, sync):
            return None
        return read_fn(session)


def _merge_protocol_watch_sample(
    session: ProtocolSession,
    sample: ProtocolSample,
    *,
    stop_ev: threading.Event,
    sync: _ProtocolSessionSync,
) -> ProtocolSample:
    """Fallback poll for protocol-backed watch providers not polled inside ``poll_once``."""
    if stop_ev.is_set() or sync.is_closing():
        return sample
    resolved = _resolve_active_watch_reader(session, sample)
    if resolved is None:
        return sample
    watch_prov, read_fn = resolved
    try:
        raw_watch = _read_watch_sample_locked(session, watch_prov, read_fn, stop_ev, sync)
    except Exception:  # noqa: BLE001
        return sample
    if (
        not _watch_poll_still_valid(session, watch_prov, stop_ev, sync)
        or not isinstance(raw_watch, Mapping)
        or not raw_watch
    ):
        return sample
    merged = dict(sample.values)
    for rk, rv in raw_watch.items():
        ck = canonical_watch_key(str(rk))
        if ck:
            merged[ck] = rv
    return ProtocolSample(
        protocol_id=sample.protocol_id,
        timestamp=sample.timestamp,
        values=merged,
        logparam_values=dict(sample.logparam_values),
    )


def _select_initial_poll_parameters(session: ProtocolSession) -> None:
    default_keys = session.default_poll_keys()
    if default_keys:
        session.select_parameters(default_keys)
    elif not session.selected_parameters():
        avail = session.available_parameters()
        if avail:
            session.select_parameters([p.key for p in avail[:12]])


def prepare_primary_session_params(
    session: ProtocolSession,
    stop_ev: threading.Event,
    *,
    log: logging.Logger,
) -> EcuInfo | None:
    """Discover parameters, query optional ECU info, and select initial live poll keys."""
    requires_init = bool(getattr(session, "requires_init_discovery", False))
    try:
        session.discover_parameters()
    except Exception as exc:
        if stop_ev.is_set():
            return None
        if requires_init:
            raise
        log.warning("protocol %s discover_parameters failed: %s", session.protocol_id, exc)
    if stop_ev.is_set():
        return None
    ecu_info: EcuInfo | None = None
    try:
        ecu_info = session.read_ecu_info(timeout_s=1.0)
    except Exception as exc:  # noqa: BLE001
        if stop_ev.is_set():
            return None
        log.warning("protocol %s read_ecu_info failed: %s", session.protocol_id, exc)
    if stop_ev.is_set():
        return ecu_info
    _select_initial_poll_parameters(session)
    return ecu_info


@dataclass(slots=True)
class _PollRetryState:
    max_errors: int
    cooldown_s: float
    consecutive_errors: int = 0
    warning_emitted: bool = False
    last_warning_at: float | None = None


def _is_non_retryable_poll_error(session: ProtocolSession, exc: Exception) -> bool:
    if not isinstance(exc, (ProtocolError, TransportError)):
        return True
    if not getattr(session, "is_open", True):
        return True
    conn = getattr(session, "connection", None)
    if conn is not None:
        if not getattr(conn, "is_open", True):
            return True
        cfg = getattr(conn, "config", None)
        if getattr(cfg, "listen_only", False):
            return True
    if isinstance(exc, NegativeResponseError):
        return exc.nrc not in _RETRYABLE_NRC_CODES
    return False


def _poll_retry_delay_s(interval: float, consecutive_errors: int) -> float:
    base = max(0.01, float(interval))
    cap = max(base, _MAX_POLL_RETRY_BACKOFF_S)
    exponent = max(0, min(int(consecutive_errors) - 1, 6))
    return min(base * (2**exponent), cap)


def _protocol_notice_label(session: ProtocolSession) -> str:
    pid = str(getattr(session, "protocol_id", "") or "").strip()
    return f"Protocol polling ({pid})" if pid else "Protocol polling"


def _post_transient_poll_notice(
    port: ProducerPort,
    session: ProtocolSession,
    exc: Exception,
) -> None:
    label = _protocol_notice_label(session)
    port.post(
        ProtocolNotice(
            severity="warning",
            detail=f"{label} transient error: {exc}; retrying...",
        )
    )


def _post_poll_recovered_notice(
    port: ProducerPort,
    session: ProtocolSession,
    error_count: int,
) -> None:
    label = _protocol_notice_label(session)
    suffix = "error" if error_count == 1 else "errors"
    port.post(
        ProtocolNotice(
            severity="info",
            detail=f"{label} recovered after {error_count} transient {suffix}.",
        )
    )


def _acquire_poll_slot(
    session: ProtocolSession,
    stop_ev: threading.Event,
    sync: _ProtocolSessionSync,
) -> bool:
    with sync.cond:
        while not stop_ev.is_set() and not sync.closing and sync.pause_requested:
            sync.cond.wait(timeout=_WAIT_SLICE_S)
        if stop_ev.is_set() or sync.closing:
            return False
        sync.poll_active = True
        clr_stop = getattr(session, "clear_stop", None)
        if callable(clr_stop):
            clr_stop()
        return True


def _wait_poll_delay(
    sync: _ProtocolSessionSync,
    stop_ev: threading.Event,
    delay_s: float,
) -> None:
    remaining = float(delay_s)
    if remaining <= 0.0:
        return
    deadline = time.monotonic() + remaining
    with sync.cond:
        while not stop_ev.is_set() and not sync.is_closing() and not sync.pause_requested:
            left = deadline - time.monotonic()
            if left <= 0.0:
                return
            sync.cond.wait(timeout=min(left, _WAIT_SLICE_S))


def _handle_poll_exception(  # noqa: PLR0913
    *,
    exc: Exception,
    session: ProtocolSession,
    stop_ev: threading.Event,
    sync: _ProtocolSessionSync,
    port: ProducerPort,
    interval: float,
    clock: Callable[[], float],
    paused: bool,
    state: _PollRetryState,
    on_poll_error: Callable[[Exception, int, int], None] | None,
) -> bool:
    """Handle one poll_once exception; return True when the poll loop should exit."""
    if stop_ev.is_set() or sync.is_closing():
        return True
    if _is_non_retryable_poll_error(session, exc):
        raise exc
    if paused and isinstance(exc, (ProtocolError, TransportError)):
        return False
    state.consecutive_errors += 1
    if on_poll_error is not None:
        on_poll_error(exc, state.consecutive_errors, state.max_errors)
    if state.consecutive_errors >= state.max_errors:
        raise exc
    if state.consecutive_errors == 1:
        now = clock()
        if state.last_warning_at is None or (now - state.last_warning_at) >= state.cooldown_s:
            _post_transient_poll_notice(port, session, exc)
            state.warning_emitted = True
            state.last_warning_at = now
    _wait_poll_delay(sync, stop_ev, _poll_retry_delay_s(interval, state.consecutive_errors))
    return False


def _publish_poll_sample(  # noqa: PLR0913
    *,
    session: ProtocolSession,
    sample: ProtocolSample,
    cycle_dt: float,
    paused: bool,
    state: _PollRetryState,
    port: ProducerPort,
    on_cycle_measured: Callable[[float], None] | None,
) -> None:
    if state.consecutive_errors > 0 and (sample.values or not paused):
        if state.warning_emitted:
            _post_poll_recovered_notice(port, session, state.consecutive_errors)
            state.warning_emitted = False
        state.consecutive_errors = 0
    if sample.values:
        if on_cycle_measured is not None:
            on_cycle_measured(cycle_dt)
        port.post(sample)


def run_protocol_poll_loop(  # noqa: PLR0913
    *,
    session: ProtocolSession,
    stop_ev: threading.Event,
    sync: _ProtocolSessionSync,
    port: ProducerPort,
    interval: float,
    clock: Callable[[], float],
    poll_timeout_s: float = 0.35,
    on_cycle_measured: Callable[[float], None] | None = None,
    max_consecutive_errors: int = DEFAULT_POLL_MAX_CONSECUTIVE_ERRORS,
    notice_cooldown_s: float = DEFAULT_POLL_NOTICE_COOLDOWN_S,
    on_poll_error: Callable[[Exception, int, int], None] | None = None,
) -> None:
    """Shared cooperative polling loop for primary and auxiliary protocol workers."""
    state = _PollRetryState(
        max_errors=max(1, int(max_consecutive_errors)),
        cooldown_s=max(0.0, float(notice_cooldown_s)),
    )
    stop_req_fn = getattr(session, "stop_requested", None)
    while not stop_ev.is_set():
        if not _acquire_poll_slot(session, stop_ev, sync):
            return
        sample: ProtocolSample | None = None
        cycle_dt = 0.0
        poll_exc: Exception | None = None
        try:
            t0 = clock()
            sample = session.poll_once(timeout_s=poll_timeout_s)
            sample = _merge_protocol_watch_sample(session, sample, stop_ev=stop_ev, sync=sync)
            cycle_dt = max(0.0, clock() - t0)
        except Exception as exc:  # noqa: BLE001
            poll_exc = exc
        finally:
            with sync.cond:
                stop_requested = bool(stop_req_fn()) if callable(stop_req_fn) else False
                paused = sync.pause_requested or stop_requested
                sync.poll_active = False
                sync.cond.notify_all()

        if poll_exc is not None:
            if _handle_poll_exception(
                exc=poll_exc,
                session=session,
                stop_ev=stop_ev,
                sync=sync,
                port=port,
                interval=interval,
                clock=clock,
                paused=paused,
                state=state,
                on_poll_error=on_poll_error,
            ):
                return
            continue

        if sample is not None and not stop_ev.is_set() and not sync.is_closing():
            _publish_poll_sample(
                session=session,
                sample=sample,
                cycle_dt=cycle_dt,
                paused=paused,
                state=state,
                port=port,
                on_cycle_measured=on_cycle_measured,
            )
        _wait_poll_delay(sync, stop_ev, interval)


def _acquire_protocol_session_lock(stop_ev: threading.Event) -> bool:
    if stop_ev.is_set():
        return False
    if _PCAN_SESSION.acquire(blocking=False):
        if stop_ev.is_set():
            _PCAN_SESSION.release()
            return False
        return True
    while not stop_ev.is_set():
        if _PCAN_SESSION.acquire(timeout=0.05):
            if stop_ev.is_set():
                _PCAN_SESSION.release()
                return False
            return True
    return False


def _cleanup_session_and_connection(
    session: ProtocolSession | None,
    conn: TransportConnection | None,
    *,
    clear_watch: bool = True,
) -> None:
    if session is not None:
        if clear_watch:
            watch_prov = _pop_session_dynamic_watch_provider(session)
            clear_fn = getattr(watch_prov, "clear", None)
            if callable(clear_fn) and getattr(session, "is_open", False):
                cfg = getattr(getattr(session, "connection", None), "config", None)
                if not getattr(cfg, "listen_only", True):
                    with contextlib.suppress(Exception):
                        clear_fn(session)
        if getattr(session, "is_open", True):
            with contextlib.suppress(Exception):
                session.close()
    if conn is not None and getattr(conn, "is_open", True):
        with contextlib.suppress(Exception):
            conn.close()


def _validate_transport_capabilities(
    target: DiagnosticTargetSpec,
    caps: TransportCapabilities,
    provider_id: str,
    interface: str,
) -> tuple[bool, str, str]:
    hint = (target.transport_hint or "can").strip().lower()
    if hint == "kline":
        if caps.kline_bytes:
            return True, "", "kline"
        return (
            False,
            f"{target.name} requires a K-Line adapter (active: {provider_id}/{interface}).",
            "",
        )
    if hint in ("", "can", "iso15765"):
        if caps.can_frames or caps.isotp_native:
            return True, "", "iso15765" if hint == "iso15765" else "can"
        return (
            False,
            f"{target.name} requires a CAN / ISO-TP adapter (active: {provider_id}/{interface}).",
            "",
        )
    if not (caps.can_frames or caps.isotp_native or caps.kline_bytes):
        return (
            False,
            f"{target.name} requires a diagnostic bus adapter (active: {provider_id}/{interface}).",
            "",
        )
    return True, "", hint


def filter_protocol_sample_to_known(
    sample: ProtocolSample,
    *,
    allowed_keys: set[str] | frozenset[str],
    allowed_logparams: set[str] | frozenset[str],
) -> ProtocolSample | None:
    """Filter non-``watch:`` sample keys and logparams to active session definitions."""
    values = sample.values
    lps = sample.logparam_values
    vals_ok = all(k.startswith("watch:") or k in allowed_keys for k in values)
    lps_ok = all(lp in allowed_logparams for lp in lps)
    if vals_ok and lps_ok:
        return sample
    filtered_vals = (
        values
        if vals_ok
        else {k: v for k, v in values.items() if k.startswith("watch:") or k in allowed_keys}
    )
    filtered_lps = lps if lps_ok else {lp: v for lp, v in lps.items() if lp in allowed_logparams}
    if not filtered_vals and not filtered_lps:
        return None
    return ProtocolSample(
        protocol_id=sample.protocol_id,
        timestamp=sample.timestamp,
        values=filtered_vals,
        logparam_values=filtered_lps,
    )


def resolve_protocol_sample_for_ingest(
    session: ProtocolSession | None,
    sample: ProtocolSample,
    *,
    known_keys: set[str],
    known_logparams: set[str],
) -> tuple[ProtocolSample | None, tuple[ProtocolParameter, ...]]:
    """Filter stale keys for logger-reconfigurable sessions or fetch new channel defs."""
    if session is not None and callable(getattr(session, "set_logger_def", None)):
        filtered = filter_protocol_sample_to_known(
            sample,
            allowed_keys=known_keys,
            allowed_logparams=known_logparams,
        )
        return filtered, ()
    extra_defs = (
        session.channel_defs()
        if session is not None
        and any(not k.startswith("watch:") and k not in known_keys for k in sample.values)
        else ()
    )
    return sample, extra_defs


def _provider_supports_target(
    proto_provider: ProtocolProvider,
    transport_hint: str,
) -> bool:
    supported = {s.strip().lower() for s in proto_provider.capabilities.supported_transports}
    if not supported:
        return True
    hint = (transport_hint or "can").strip().lower()
    if hint == "kline":
        return bool(supported & {"kline", "ssm", "iso9141", "iso14230", "kwp2000"})
    if hint in ("", "can", "iso15765"):
        return bool(supported & {"can", "iso15765"})
    return hint in supported
