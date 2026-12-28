"""Shared types and transport/cleanup helpers for live ProtocolSession management."""

from __future__ import annotations

import contextlib
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from nulz.protocols import EcuInfo, ProtocolError, ProtocolSession
from nulz.sources import _PCAN_SESSION

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.diagnostics import DiagnosticTargetSpec
    from nulz.inbox import ProducerPort
    from nulz.protocols.base import ProtocolParameter, ProtocolProvider
    from nulz.transport.base import TransportCapabilities, TransportConnection

ConnectionMode = Literal["idle", "live", "protocol", "demo", "replay"]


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
) -> None:
    """Shared cooperative polling loop for primary and auxiliary protocol workers."""
    while not stop_ev.is_set():
        with sync.cond:
            while not stop_ev.is_set() and not sync.closing and sync.pause_requested:
                sync.cond.wait(timeout=0.05)
            if stop_ev.is_set() or sync.closing:
                return
            sync.poll_active = True
            clr_stop = getattr(session, "clear_stop", None)
            if callable(clr_stop):
                clr_stop()
        try:
            t0 = clock()
            sample = session.poll_once(timeout_s=poll_timeout_s)
            cycle_dt = max(0.0, clock() - t0)
            if sample.values and not stop_ev.is_set() and not sync.is_closing():
                if on_cycle_measured is not None:
                    on_cycle_measured(cycle_dt)
                port.post(sample)
        finally:
            with sync.cond:
                sync.poll_active = False
                sync.cond.notify_all()
        with sync.cond:
            if not stop_ev.is_set() and not sync.is_closing() and not sync.pause_requested:
                sync.cond.wait(timeout=interval)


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
            watch_prov = getattr(session, "_dynamic_watch_provider", None)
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
