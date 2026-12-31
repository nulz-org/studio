"""Protocol-agnostic raw bus session manager, ring buffer, and K-Line session state."""

from __future__ import annotations

import contextlib
import logging
import ntpath
import sys
import threading
import time
import weakref
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from nulz.transport.base import TransportError
from nulz.transport.sm2_defs import parse_sm2_channel

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence

    from nulz.protocols.kline import (
        KlineAddressMode,
        KlineChecksumMode,
        KlineFraming,
        KlineHeaderMode,
    )
    from nulz.transport.base import TransportConnection

_LOGGER = logging.getLogger(__name__)

DEFAULT_BUS_RING_CAPACITY = 4096
MAX_BUS_QUERY_FRAMES = 2000

BusDirection = Literal["rx", "tx"]


@dataclass(frozen=True, slots=True)
class RawBusRecord:
    """One timestamped RX or TX frame captured on a non-CAN raw vehicle bus."""

    seq: int
    timestamp: float
    received_monotonic: float
    bus_type: str
    session_id: str
    direction: BusDirection
    raw_data: bytes
    payload: bytes
    protocol: str = ""
    framing: str = "raw"
    target_address: int | None = None
    source_address: int | None = None
    fmt: int | None = None
    checksum_ok: bool | None = None
    checksum_mode: KlineChecksumMode = "none"
    parse_error: str | None = None
    meta: tuple[tuple[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "seq": self.seq,
            "ts": round(self.timestamp, 6),
            "bus_type": self.bus_type,
            "session_id": self.session_id,
            "dir": self.direction,
            "protocol": self.protocol,
            "framing": self.framing,
            "raw_hex": self.raw_data.hex(" ").upper(),
            "raw_len": len(self.raw_data),
            "payload_hex": self.payload.hex(" ").upper(),
            "payload_len": len(self.payload),
            "fmt": f"0x{self.fmt:02X}" if self.fmt is not None else None,
            "target_address": (
                f"0x{self.target_address:02X}" if self.target_address is not None else None
            ),
            "source_address": (
                f"0x{self.source_address:02X}" if self.source_address is not None else None
            ),
            "checksum_ok": self.checksum_ok,
            "checksum_mode": self.checksum_mode,
        }
        if self.parse_error is not None:
            out["parse_error"] = self.parse_error
        if self.meta:
            out["meta"] = dict(self.meta)
        return out


class RawBusRingBuffer:
    """Thread-safe bounded ring buffer for protocol-agnostic raw bus RX/TX records."""

    def __init__(self, *, capacity: int = DEFAULT_BUS_RING_CAPACITY) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._capacity = int(capacity)
        self._lock = threading.Lock()
        self._records: deque[RawBusRecord] = deque(maxlen=self._capacity)
        self._next_seq = 1
        self._dropped_total = 0
        self._rx_count = 0
        self._tx_count = 0

    def latest_seq(self) -> int:
        with self._lock:
            return self._next_seq - 1

    def stats(self) -> dict[str, int | None]:
        with self._lock:
            return {
                "buffered_frames": len(self._records),
                "latest_seq": self._next_seq - 1,
                "oldest_seq": self._records[0].seq if self._records else None,
                "dropped_total": self._dropped_total,
                "rx_count": self._rx_count,
                "tx_count": self._tx_count,
            }

    def record(  # noqa: PLR0913
        self,
        *,
        bus_type: str,
        session_id: str,
        direction: BusDirection,
        raw_data: bytes,
        payload: bytes,
        protocol: str = "",
        framing: str = "raw",
        target_address: int | None = None,
        source_address: int | None = None,
        fmt: int | None = None,
        checksum_ok: bool | None = None,
        checksum_mode: KlineChecksumMode = "none",
        parse_error: str | None = None,
        meta: Mapping[str, Any] | None = None,
        timestamp: float | None = None,
        received_monotonic: float | None = None,
    ) -> RawBusRecord:
        now_wall = time.time() if timestamp is None else float(timestamp)
        now_mono = time.monotonic() if received_monotonic is None else float(received_monotonic)
        meta_items = tuple((str(k), v) for k, v in meta.items()) if meta is not None else ()
        with self._lock:
            if len(self._records) >= self._capacity:
                self._dropped_total += 1
            entry = RawBusRecord(
                seq=self._next_seq,
                timestamp=now_wall,
                received_monotonic=now_mono,
                bus_type=bus_type,
                session_id=session_id,
                direction=direction,
                raw_data=bytes(raw_data),
                payload=bytes(payload),
                protocol=protocol,
                framing=framing,
                target_address=target_address,
                source_address=source_address,
                fmt=fmt,
                checksum_ok=checksum_ok,
                checksum_mode=checksum_mode,
                parse_error=parse_error,
                meta=meta_items,
            )
            self._next_seq += 1
            self._records.append(entry)
            if direction == "rx":
                self._rx_count += 1
            else:
                self._tx_count += 1
            return entry

    def snapshot(  # noqa: PLR0913
        self,
        *,
        direction: BusDirection | None = None,
        target_address: int | None = None,
        source_address: int | None = None,
        since_seq: int | None = None,
        payload_prefix: bytes | None = None,
        limit: int = 256,
    ) -> dict[str, Any]:
        capped = max(1, min(MAX_BUS_QUERY_FRAMES, int(limit)))
        with self._lock:
            records = list(self._records)
            latest = self._next_seq - 1
            oldest = self._records[0].seq if self._records else None
            dropped = self._dropped_total
            buffered = len(self._records)
        matched: list[RawBusRecord] = []
        for rec in records:
            if since_seq is not None and rec.seq <= since_seq:
                continue
            if direction is not None and rec.direction != direction:
                continue
            if target_address is not None and rec.target_address != target_address:
                continue
            if source_address is not None and rec.source_address != source_address:
                continue
            if payload_prefix is not None and not (
                rec.payload.startswith(payload_prefix) or rec.raw_data.startswith(payload_prefix)
            ):
                continue
            matched.append(rec)
        truncated = len(matched) > capped
        selected = matched[-capped:] if since_seq is None else matched[:capped]
        return {
            "latest_seq": latest,
            "oldest_seq": oldest,
            "buffered_frames": buffered,
            "dropped_total": dropped,
            "matched_count": len(matched),
            "truncated": truncated,
            "frames": [r.to_dict() for r in selected],
        }


class BusSession(ABC):
    """Protocol-agnostic base handle for an open non-CAN raw bus session."""

    bus_type: str
    session_id: str
    provider_id: str
    interface: str
    channel: str
    protocol: str
    baudrate: int
    listen_only: bool
    generation: int
    ring: RawBusRingBuffer
    opened_at: float
    closed: bool

    @abstractmethod
    def scope_interface_id(self) -> str:
        """Canonical hardware/link scope string used by ``CanTxGate``."""

    @abstractmethod
    def display_interface(self) -> str:
        """Human-readable interface label shown in operator TX confirmation prompts."""

    @abstractmethod
    def status_dict(self, *, granted_targets: Sequence[int] = ()) -> dict[str, Any]:
        """Serialize current session metadata, counters, and active TX grants."""

    @abstractmethod
    def is_drained(self) -> bool:
        """Return True once closed and all in-flight transport I/O has finished."""

    @abstractmethod
    def close(self, *, wait_timeout_s: float = 0.0) -> bool:
        """Mark session closed, deferring physical close until active I/O drains."""


@dataclass
class KlineBusSession(BusSession):
    """Active raw K-Line (ISO 14230 / ISO 9141 / raw UART) session."""

    session_id: str
    provider_id: str
    interface: str
    channel: str
    protocol: str
    baudrate: int
    listen_only: bool
    generation: int
    conn: TransportConnection
    framing: KlineFraming = "iso14230"
    header_mode: KlineHeaderMode = "auto"
    address_mode: KlineAddressMode = "physical"
    target_address: int | None = None
    source_address: int = 0xF1
    priority: int = 0x68
    k_pin: int | None = None
    l_pin: int | None = None
    k_line_only: bool = False
    pins_label: str = ""
    parity: Literal["none", "odd", "even"] = "none"
    no_checksum: bool = False
    strip_echo: bool = True
    p1_max_ms: int | None = None
    p3_min_ms: int | None = None
    p4_min_ms: int | None = None
    hardware_checksum: bool = False
    rx_strips_checksum: bool = False
    bus_type: str = "kline"
    opened_at: float = field(default_factory=time.time)
    last_init: dict[str, Any] | None = None
    closed: bool = False
    ring: RawBusRingBuffer = field(default_factory=RawBusRingBuffer)
    _state_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _io_idle: threading.Condition = field(init=False, repr=False)
    _in_flight_io: int = field(default=0, init=False, repr=False)
    _conn_closed: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self._io_idle = threading.Condition(self._state_lock)

    def scope_interface_id(self) -> str:
        pins = self.pins_label or "default"
        return (
            f"kline:{self.provider_id}:{self.protocol}:{self.channel}"
            f":pins={pins}:parity={self.parity}:nocs={int(self.no_checksum)}"
        )

    def display_interface(self) -> str:
        ch_part = f"ch {self.channel}" if self.provider_id == "sm2" else self.channel
        extras: list[str] = [ch_part]
        if self.pins_label:
            extras.append(f"pins {self.pins_label}")
        if self.parity != "none":
            extras.append(f"parity={self.parity}")
        if self.no_checksum:
            extras.append("no-cs")
        return f"{self.provider_id} ({', '.join(extras)})"

    def bus_details_for_confirm(
        self,
        *,
        target_override: int | None = None,
        source_override: int | None = None,
        framing_override: str | None = None,
        target_label_override: str | None = None,
        source_label_override: str | None = None,
    ) -> tuple[tuple[str, str], ...]:
        details: list[tuple[str, str]] = [("Protocol", self.protocol)]
        if self.pins_label:
            details.append(("Pins", self.pins_label))
        if target_label_override is not None:
            details.append(("Target", target_label_override))
        else:
            eff_tgt = self.target_address if target_override is None else target_override
            if eff_tgt is not None:
                details.append(("Target", f"0x{eff_tgt:02X}"))
        if source_label_override is not None:
            details.append(("Source", source_label_override))
        else:
            eff_src = self.source_address if source_override is None else source_override
            details.append(("Source", f"0x{eff_src:02X}"))
        details.append(("Framing", framing_override or self.framing))
        if self.parity != "none":
            details.append(("Parity", self.parity))
        return tuple(details)

    def status_dict(self, *, granted_targets: Sequence[int] = ()) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "bus_type": self.bus_type,
            "connected": bool(not self.closed and getattr(self.conn, "is_open", False)),
            "provider": self.provider_id,
            "interface": self.interface,
            "channel": self.channel,
            "protocol": self.protocol,
            "framing": self.framing,
            "header_mode": self.header_mode,
            "address_mode": self.address_mode,
            "baudrate": int(self.baudrate),
            "listen_only": bool(self.listen_only),
            "target_address": (
                f"0x{self.target_address:02X}" if self.target_address is not None else None
            ),
            "source_address": f"0x{self.source_address:02X}",
            "priority": f"0x{self.priority:02X}" if self.framing == "iso9141" else None,
            "pins": (
                {
                    "label": self.pins_label,
                    "k_pin": self.k_pin,
                    "l_pin": self.l_pin,
                    "k_line_only": self.k_line_only,
                }
                if self.pins_label
                else None
            ),
            "parity": self.parity,
            "no_checksum": bool(self.no_checksum),
            "hardware_checksum": bool(self.hardware_checksum),
            "strip_echo": bool(self.strip_echo),
            "timings_ms": {
                "p1_max_ms": self.p1_max_ms,
                "p3_min_ms": self.p3_min_ms,
                "p4_min_ms": self.p4_min_ms,
            },
            "generation": self.generation,
            "last_init": dict(self.last_init) if self.last_init is not None else None,
            "granted_targets": [f"0x{tgt:02X}" for tgt in granted_targets],
            "ring": self.ring.stats(),
        }

    def _close_transport(self) -> None:
        try:
            self.conn.close()
        except Exception:
            _LOGGER.debug(
                "K-Line session %s transport close failed", self.session_id, exc_info=True
            )

    def is_closed(self) -> bool:
        with self._state_lock:
            return bool(self.closed)

    def _finish_io_unlocked(self) -> bool:
        self._in_flight_io -= 1
        if self._in_flight_io > 0:
            return False
        self._in_flight_io = 0
        need_close = bool(self.closed and not self._conn_closed)
        if need_close:
            self._conn_closed = True
        self._io_idle.notify_all()
        return need_close

    @contextlib.contextmanager
    def io_scope(self) -> Generator[None, None, None]:
        """Serialize physical ``conn.close()`` against active K-Line transport I/O."""
        with self._state_lock:
            if self.closed or self._conn_closed:
                raise TransportError(f"K-Line session {self.session_id!r} is closed.")
            self._in_flight_io += 1
        try:
            yield
        finally:
            with self._state_lock:
                need_close = self._finish_io_unlocked()
            if need_close:
                self._close_transport()

    def is_drained(self) -> bool:
        with self._state_lock:
            return bool(self.closed and self._in_flight_io == 0 and self._conn_closed)

    def close(self, *, wait_timeout_s: float = 0.0) -> bool:
        close_now = False
        with self._state_lock:
            self.closed = True
            if self._in_flight_io > 0 and wait_timeout_s > 0.0:
                deadline = time.monotonic() + float(wait_timeout_s)
                while self._in_flight_io > 0:
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        break
                    self._io_idle.wait(timeout=rem)
            idle = self._in_flight_io == 0
            if idle and not self._conn_closed:
                self._conn_closed = True
                close_now = True
        if close_now:
            self._close_transport()
        return idle


def _normalize_sm2_channel(cleaned: str) -> str:
    try:
        parsed = parse_sm2_channel(cleaned)
    except TransportError:
        text = cleaned[4:].strip() if cleaned.lower().startswith("usb:") else cleaned
        if ":" in text:
            bus_s, _, addr_s = text.partition(":")
            bus_s, addr_s = bus_s.strip(), addr_s.strip()
            if bus_s.isdigit() and addr_s.isdigit():
                return f"bus:{int(bus_s, 10)}:{int(addr_s, 10)}"
        return cleaned.lower()
    if "index" in parsed:
        return f"index:{int(parsed['index'])}"
    if "bus" in parsed and "address" in parsed:
        return f"bus:{int(parsed['bus'])}:{int(parsed['address'])}"
    return f"serial:{str(parsed.get('serial', cleaned)).strip().lower()}"


def _normalize_channel(provider_id: str, channel: str) -> str:
    cleaned = str(channel or "").strip()
    if provider_id == "sm2":
        return _normalize_sm2_channel(cleaned)
    if provider_id == "j2534" and sys.platform == "win32" and cleaned:
        return ntpath.normcase(ntpath.normpath(cleaned))
    if provider_id == "serial-kline" and sys.platform == "win32":
        return cleaned.lower()
    return cleaned


def _channels_conflict(
    provider_a: str,
    channel_a: str,
    provider_b: str,
    channel_b: str,
) -> bool:
    pa = str(provider_a or "").strip().lower()
    pb = str(provider_b or "").strip().lower()
    if not pa or pa != pb:
        return False
    ca = _normalize_channel(pa, channel_a)
    cb = _normalize_channel(pb, channel_b)
    if ca == cb:
        return True
    # Single-dongle J2534/SM2 adapters with default/empty channel selector conflict on same driver.
    default_selectors = {"", "0", "index:0"}
    return pa in {"sm2", "j2534"} and (ca in default_selectors or cb in default_selectors)


def _norm_opt_bus(bus_type: str | None) -> str | None:
    if isinstance(bus_type, str) and bus_type.strip():
        return bus_type.strip().lower()
    return None


class BusSessionManager:
    """Thread-safe lifecycle owner for open non-CAN raw bus sessions."""

    SUPPORTED_BUS_TYPES: tuple[str, ...] = ("kline",)

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, BusSession] = {}
        self._draining: list[BusSession] = []
        self._generation: int = 0
        self._seq_by_bus: dict[str, int] = {}

    def _prune_draining_unlocked(self) -> None:
        if self._draining:
            self._draining = [sess for sess in self._draining if not sess.is_drained()]

    def next_generation(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def allocate_session_id(self, bus_type: str, requested: str | None = None) -> str:
        norm_bus = str(bus_type or "").strip().lower() or "bus"
        with self._lock:
            if requested is not None and requested.strip():
                return requested.strip()
            nxt = self._seq_by_bus.get(norm_bus, 0) + 1
            self._seq_by_bus[norm_bus] = nxt
            return f"{norm_bus}-{nxt}"

    def add_session(self, session: BusSession) -> None:
        with self._lock:
            if session.session_id in self._sessions:
                raise ValueError(f"Bus session {session.session_id!r} is already open.")
            self._sessions[session.session_id] = session

    def get_session(
        self,
        session_id: str | None = None,
        *,
        bus_type: str | None = None,
    ) -> BusSession | None:
        norm_bus = _norm_opt_bus(bus_type)
        with self._lock:
            if session_id is not None and session_id.strip():
                sess = self._sessions.get(session_id.strip())
                if sess is None:
                    return None
                if norm_bus is not None and sess.bus_type != norm_bus:
                    return None
                return sess
            candidates = [
                sess
                for sess in self._sessions.values()
                if norm_bus is None or sess.bus_type == norm_bus
            ]
            if len(candidates) == 1:
                return candidates[0]
            return None

    def list_sessions(self, *, bus_type: str | None = None) -> tuple[BusSession, ...]:
        norm_bus = _norm_opt_bus(bus_type)
        with self._lock:
            return tuple(
                sess
                for sess in self._sessions.values()
                if norm_bus is None or sess.bus_type == norm_bus
            )

    def active_conflict_for(
        self,
        provider_id: str,
        channel: str,
        *,
        exclude_session_id: str | None = None,
    ) -> BusSession | None:
        with self._lock:
            self._prune_draining_unlocked()
            for sess in (*self._sessions.values(), *self._draining):
                if exclude_session_id is not None and sess.session_id == exclude_session_id:
                    continue
                if sess.is_drained():
                    continue
                if _channels_conflict(sess.provider_id, sess.channel, provider_id, channel):
                    return sess
            return None

    def active_session_labels(self) -> list[str]:
        with self._lock:
            self._prune_draining_unlocked()
            active = [*self._sessions.values(), *self._draining]
        return [
            f"active {sess.bus_type} bus session {sess.session_id!r} "
            f"on {sess.provider_id} ({sess.channel})"
            for sess in active
            if not sess.is_drained()
        ]

    def conflict_reason_for(self, provider_id: str, channel: str) -> str | None:
        sess = self.active_conflict_for(provider_id, channel)
        if sess is None:
            return None
        return (
            f"Adapter {provider_id} ({channel or sess.channel}) is currently held by open "
            f"{sess.bus_type} session {sess.session_id!r}. Close it first via "
            "control_bus_connection(action='close')."
        )

    def bump_session_generation(self, session: BusSession) -> int:
        with self._lock:
            self._generation += 1
            session.generation = self._generation
            return session.generation

    def close_session(self, session_id: str, *, wait_timeout_s: float = 0.0) -> BusSession | None:
        with self._lock:
            sess = self._sessions.pop(session_id, None)
            if sess is not None:
                self._generation += 1
                sess.generation = self._generation
                self._draining.append(sess)
        if sess is not None:
            sess.close(wait_timeout_s=wait_timeout_s)
            with self._lock:
                self._prune_draining_unlocked()
        return sess

    def close_all(
        self,
        *,
        bus_type: str | None = None,
        wait_timeout_s: float = 0.0,
    ) -> list[str]:
        norm_bus = _norm_opt_bus(bus_type)
        with self._lock:
            self._prune_draining_unlocked()
            targets = [
                sid
                for sid, sess in self._sessions.items()
                if norm_bus is None or sess.bus_type == norm_bus
            ]
            popped: list[BusSession] = []
            for sid in targets:
                sess = self._sessions.pop(sid, None)
                if sess is not None:
                    self._generation += 1
                    sess.generation = self._generation
                    popped.append(sess)
                    self._draining.append(sess)
            to_close = [
                sess for sess in self._draining if norm_bus is None or sess.bus_type == norm_bus
            ]
        deadline = time.monotonic() + max(0.0, float(wait_timeout_s))
        for sess in to_close:
            rem = max(0.0, deadline - time.monotonic()) if wait_timeout_s > 0.0 else 0.0
            sess.close(wait_timeout_s=rem)
        with self._lock:
            self._prune_draining_unlocked()
        return [sess.session_id for sess in popped]

    def close_and_wait(
        self,
        *,
        bus_type: str | None = None,
        wait_timeout_s: float = 0.0,
    ) -> bool:
        """Close matching sessions and return True iff all matching transports are drained."""
        self.close_all(bus_type=bus_type, wait_timeout_s=wait_timeout_s)
        norm_bus = _norm_opt_bus(bus_type)
        with self._lock:
            self._prune_draining_unlocked()
            remaining = [
                sess for sess in self._draining if norm_bus is None or sess.bus_type == norm_bus
            ]
            return len(remaining) == 0


_MANAGER_LOCK = threading.Lock()
_MANAGERS_BY_OWNER: weakref.WeakKeyDictionary[object, BusSessionManager] = (
    weakref.WeakKeyDictionary()
)


def _resolve_manager_owner(owner: object) -> object:
    ctrl_fn = getattr(owner, "controller", None)
    if callable(ctrl_fn):
        with contextlib.suppress(Exception):
            resolved = ctrl_fn()
            if resolved is not None:
                return resolved
    return owner


def _bind_controller_hooks(target: object, manager: BusSessionManager) -> None:
    register_fn = getattr(target, "register_external_bus_hooks", None)
    if not callable(register_fn):
        return
    mgr_ref = weakref.ref(manager)

    def _conflict(provider_id: str, channel: str) -> str | None:
        mgr = mgr_ref()
        return mgr.conflict_reason_for(provider_id, channel) if mgr is not None else None

    def _labels() -> list[str]:
        mgr = mgr_ref()
        return mgr.active_session_labels() if mgr is not None else []

    def _close_wait(timeout_s: float) -> bool:
        mgr = mgr_ref()
        return mgr.close_and_wait(wait_timeout_s=timeout_s) if mgr is not None else True

    register_fn(
        "raw_bus_sessions",
        conflict_reason=_conflict,
        active_labels=_labels,
        close_and_wait=_close_wait,
    )


def _finalize_manager(manager: BusSessionManager) -> None:
    with contextlib.suppress(Exception):
        manager.close_all()


def get_bus_session_manager(owner: object) -> BusSessionManager:
    """Resolve the shared ``BusSessionManager`` owned by a ``DashboardController`` or bridge."""
    target = _resolve_manager_owner(owner)
    created = False
    with _MANAGER_LOCK:
        mgr = _MANAGERS_BY_OWNER.get(target)
        if mgr is None:
            mgr = BusSessionManager()
            _MANAGERS_BY_OWNER[target] = mgr
            weakref.finalize(target, _finalize_manager, mgr)
            created = True
    if created:
        _bind_controller_hooks(target, mgr)
    return mgr


def close_bus_sessions(
    owner: object,
    *,
    bus_type: str | None = None,
    wait_timeout_s: float = 0.0,
) -> list[str]:
    """Close all open non-CAN raw bus sessions associated with ``owner``."""
    target = _resolve_manager_owner(owner)
    with _MANAGER_LOCK:
        mgr = _MANAGERS_BY_OWNER.get(target)
    if mgr is None:
        return []
    return mgr.close_all(bus_type=bus_type, wait_timeout_s=wait_timeout_s)


def active_bus_session_conflict(
    owner: object,
    *,
    provider_id: str,
    channel: str,
) -> BusSession | None:
    """Return an active non-CAN bus session conflicting with ``(provider_id, channel)``."""
    target = _resolve_manager_owner(owner)
    with _MANAGER_LOCK:
        mgr = _MANAGERS_BY_OWNER.get(target)
    if mgr is None:
        return None
    return mgr.active_conflict_for(provider_id, channel)


__all__ = [
    "DEFAULT_BUS_RING_CAPACITY",
    "MAX_BUS_QUERY_FRAMES",
    "BusDirection",
    "BusSession",
    "BusSessionManager",
    "KlineBusSession",
    "RawBusRecord",
    "RawBusRingBuffer",
    "active_bus_session_conflict",
    "close_bus_sessions",
    "get_bus_session_manager",
]
