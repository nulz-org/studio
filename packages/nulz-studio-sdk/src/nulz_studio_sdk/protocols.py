"""Pluggable diagnostic and logging protocol abstraction layer."""

from __future__ import annotations

import contextlib
import math
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Self

from nulz_studio_sdk.isotp import (
    IsoTpChannel,
    IsoTpConfig,
    IsoTpError,
    IsoTpTimeoutError,
)
from nulz_studio_sdk.transport import TransportConnection, TransportError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence


NRC_RESPONSE_PENDING = 0x78

UDS_NRC_NAMES: dict[int, str] = {
    0x10: "generalReject",
    0x11: "serviceNotSupported",
    0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLengthOrInvalidFormat",
    0x14: "responseTooLong",
    0x21: "busyRepeatRequest",
    0x22: "conditionsNotCorrect",
    0x24: "requestSequenceError",
    0x25: "noResponseFromSubnetComponent",
    0x26: "failurePreventsExecutionOfRequestedAction",
    0x31: "requestOutOfRange",
    0x33: "securityAccessDenied",
    0x35: "invalidKey",
    0x36: "exceedNumberOfAttempts",
    0x37: "requiredTimeDelayNotExpired",
    0x70: "uploadDownloadNotAccepted",
    0x71: "transferDataSuspended",
    0x72: "generalProgrammingFailure",
    0x73: "wrongBlockSequenceCounter",
    0x78: "requestCorrectlyReceivedResponsePending",
    0x7E: "subFunctionNotSupportedInActiveSession",
    0x7F: "serviceNotSupportedInActiveSession",
}


class ProtocolError(RuntimeError):
    """Raised when a diagnostic/logging protocol exchange fails."""


class NegativeResponseError(ProtocolError):
    """Raised on an ISO 14229 / KWP2000 / OBD-II negative response (0x7F)."""

    def __init__(self, sid: int, nrc: int, detail: str = "") -> None:
        self.sid = int(sid) & 0xFF
        self.nrc = int(nrc) & 0xFF
        self.nrc_name = UDS_NRC_NAMES.get(self.nrc, f"NRC_0x{self.nrc:02X}")
        msg = f"Negative response for SID 0x{self.sid:02X}: NRC 0x{self.nrc:02X} ({self.nrc_name})"
        if detail:
            msg = f"{msg} - {detail}"
        super().__init__(msg)


@dataclass(frozen=True)
class ProtocolCapabilities:
    """Feature flags advertised by a ProtocolProvider."""

    live_polling: bool = True
    fast_poll: bool = False
    read_dtc: bool = False
    clear_dtc: bool = False
    read_ecu_info: bool = False
    read_memory: bool = False
    active_tests: bool = False
    work_support: bool = False
    supported_transports: tuple[str, ...] = ("can",)


@dataclass(frozen=True)
class ConversionSpec:
    """One unit conversion option attached to a ``ProtocolParameter``."""

    units: str
    expr: str = "x"
    digits: int = 2
    storage_type: str = "uint8"
    gauge_min: float | None = None
    gauge_max: float | None = None


@dataclass(frozen=True)
class ProtocolParameter:
    """Descriptor of one pollable parameter or switch exposed by a protocol."""

    key: str
    param_id: str
    label: str
    group: str = "Diagnostics"
    unit: str = ""
    digits: int = 2
    numeric: bool = True
    description: str = ""
    logparam: str | None = None
    address: int | None = None
    length: int = 1
    bit: int | None = None
    storage_type: str = "uint8"
    endian: str = "big"
    conversions: tuple[ConversionSpec, ...] = ()
    ecu_byte_index: int | None = None
    ecu_bit: int | None = None

    def extra_units(self) -> tuple[str, ...]:
        return tuple(c.units for c in self.conversions if c.units)


@dataclass(frozen=True)
class DtcEntry:
    """Decoded Diagnostic Trouble Code returned by any protocol."""

    code: str
    raw_code: int
    status: str = "confirmed"
    status_byte: int | None = None
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "raw_code": f"0x{self.raw_code:04X}",
            "status": self.status,
            "status_byte": (f"0x{self.status_byte:02X}" if self.status_byte is not None else None),
            "description": self.description,
        }


@dataclass(frozen=True)
class EcuInfo:
    """Static identification metadata queried from an ECU."""

    protocol_id: str
    vin: str = ""
    cal_id: str = ""
    cvn: str = ""
    ecu_id: str = ""
    part_number: str = ""
    extra: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "vin": self.vin,
            "cal_id": self.cal_id,
            "cvn": self.cvn,
            "ecu_id": self.ecu_id,
            "part_number": self.part_number,
            "extra": dict(self.extra),
        }


@dataclass(frozen=True)
class ProtocolSample:
    """One timestamped polling batch produced by a ``ProtocolSession``."""

    protocol_id: str
    timestamp: float
    values: dict[str, Any]
    logparam_values: dict[str, float] = field(default_factory=dict)


def decode_j2012_dtc(raw_u16: int) -> str | None:
    """Decode a 16-bit SAE J2012 / ISO 15031-6 DTC word to e.g. ``'P0300'``."""
    val = int(raw_u16) & 0xFFFF
    if val == 0:
        return None
    prefix = ("P", "C", "B", "U")[(val >> 14) & 0x03]
    d1 = (val >> 12) & 0x03
    d2 = (val >> 8) & 0x0F
    d3 = (val >> 4) & 0x0F
    d4 = val & 0x0F
    return f"{prefix}{d1:X}{d2:X}{d3:X}{d4:X}"


def encode_j2012_dtc(code: str) -> tuple[int, bool] | None:
    """Encode an SAE J2012 (``'P0300'``) or UDS 3-byte (``'P0300-12'``) DTC string.

    Returns ``(raw_int, is_16bit)`` or ``None`` if ``code`` is malformed.
    """
    text = str(code or "").strip().upper()
    base, sep, ftb_str = text.partition("-")
    if len(base) != 5 or base[0] not in ("P", "C", "B", "U") or base[1] not in "0123":
        return None
    try:
        prefix_bits = ("P", "C", "B", "U").index(base[0])
        nibbles = [int(ch, 16) for ch in base[1:]]
        raw16 = (
            (prefix_bits << 14)
            | (nibbles[0] << 12)
            | (nibbles[1] << 8)
            | (nibbles[2] << 4)
            | nibbles[3]
        )
        if raw16 == 0:
            return None
        if not sep:
            return raw16, True
        if len(ftb_str) != 2:
            return None
        return ((raw16 << 8) | int(ftb_str, 16)), False
    except ValueError:
        return None


def decode_uds_dtc(b0: int, b1: int, b2: int) -> tuple[str, int]:
    """Decode a 3-byte ISO 14229 DTC into ``(code_str, raw_24bit)``."""
    raw24 = ((int(b0) & 0xFF) << 16) | ((int(b1) & 0xFF) << 8) | (int(b2) & 0xFF)
    base_u16 = (raw24 >> 8) & 0xFFFF
    base = decode_j2012_dtc(base_u16) or f"0x{base_u16:04X}"
    ftb = raw24 & 0xFF
    code = f"{base}-{ftb:02X}" if ftb else base
    return code, raw24


class IsoTpRequestClient:
    """Request/response ISO-TP helper over ``TransportConnection`` with NRC 0x78 support."""

    def __init__(  # noqa: PLR0913
        self,
        connection: TransportConnection,
        *,
        tx_id: int = 0x7E0,
        rx_id: int = 0x7E8,
        is_extended_id: bool = False,
        use_hardware_isotp: bool | None = None,
        pad_byte: int | None = 0x00,
        n_bs_timeout: float = 1.0,
        n_cr_timeout: float = 1.0,
        max_pending: int = 10,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.connection = connection
        self.tx_id = int(tx_id)
        self.rx_id = int(rx_id)
        self.is_extended_id = bool(is_extended_id)
        self.max_pending = max(0, int(max_pending))
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.RLock()
        self._hw_fc_installed: set[tuple[int, int, bool]] = set()
        self._hw_rx_dirty: bool = True
        self._use_hardware_isotp_override: bool | None = (
            None if use_hardware_isotp is None else bool(use_hardware_isotp)
        )

        self._channel = IsoTpChannel(
            IsoTpConfig(
                tx_id=self.tx_id,
                rx_id=self.rx_id,
                is_extended_id=self.is_extended_id,
                pad_byte=pad_byte,
                n_bs_timeout=n_bs_timeout,
                n_cr_timeout=n_cr_timeout,
            ),
            send_frame=self._send_can_frame,
            recv_frame=self._recv_can_frame,
            clock=clock,
            sleep=sleep,
        )

    def _send_can_frame(self, can_id: int, data: bytes, is_ext: bool) -> None:  # noqa: FBT001
        self.connection.send_frame(can_id, data, is_extended_id=is_ext)

    def _recv_can_frame(self, timeout_s: float) -> tuple[int, bytes, bool] | None:
        frame = self.connection.recv_frame(timeout_s=timeout_s)
        if frame is None:
            return None
        return frame.arbitration_id, bytes(frame.data), bool(frame.is_extended_id)

    def _recv_one(self, timeout_s: float) -> bytes:
        if self.use_hardware_isotp:
            payload = self.connection.recv_isotp(self.rx_id, timeout_s=timeout_s)
            if payload is None:
                raise IsoTpTimeoutError(
                    f"ISO-TP hardware response timeout after {timeout_s:.3f}s on 0x{self.rx_id:X}"
                )
            return payload
        return self._channel.receive(timeout_s=timeout_s)

    def mark_hw_rx_dirty(self) -> None:
        """Mark the hardware ISO-TP RX buffer dirty so the next request flushes stale data."""
        with self._lock:
            self._hw_rx_dirty = True

    def reset_hw_filters(self) -> None:
        """Clear cached hardware ISO-TP filter state (e.g. when a connection closes)."""
        with self._lock:
            self._hw_fc_installed.clear()
            self._hw_rx_dirty = True

    @property
    def use_hardware_isotp(self) -> bool:
        """Return True when ISO-TP framing is delegated to the transport's native ISO-TP."""
        if self._use_hardware_isotp_override is not None:
            return self._use_hardware_isotp_override
        proto = (getattr(self.connection.config, "protocol", "") or "").strip().lower()
        iface = (getattr(self.connection.config, "interface", "") or "").strip().lower()
        if proto == "iso15765" or iface == "iso15765":
            return True
        hw_max = getattr(self.connection, "hardware_isotp_max_pdu_size", None)
        return isinstance(hw_max, int) and not isinstance(hw_max, bool) and hw_max >= 8

    @use_hardware_isotp.setter
    def use_hardware_isotp(self, value: bool) -> None:
        self._use_hardware_isotp_override = bool(value)

    @property
    def hardware_isotp_max_pdu_size(self) -> int | None:
        """Return the transport's hardware ISO-TP max PDU size when active."""
        if not self.use_hardware_isotp:
            return None
        val = getattr(self.connection, "hardware_isotp_max_pdu_size", None)
        return val if isinstance(val, int) and not isinstance(val, bool) and val >= 8 else None

    @contextlib.contextmanager
    def bulk_transfer_session(self) -> Generator[None]:
        """Enter the transport's optional NRC-0x78-free bulk ISO-TP transfer mode."""
        if not self.use_hardware_isotp:
            yield
            return
        session_fn = getattr(self.connection, "bulk_isotp_session", None)
        ctx = session_fn() if callable(session_fn) else contextlib.nullcontext()
        try:
            with ctx:
                yield
        finally:
            with self._lock:
                self._hw_rx_dirty = True

    def _ensure_hw_isotp_filter(self, tx_id: int) -> None:
        if not self.use_hardware_isotp:
            return
        key = (int(tx_id), self.rx_id, self.is_extended_id)
        ensure_fn = getattr(self.connection, "ensure_isotp_flow_control_filter", None)
        if callable(ensure_fn):
            ensure_fn(key[0], key[1], is_extended_id=key[2])
            return
        if key in self._hw_fc_installed:
            return
        add_fn = getattr(self.connection, "add_isotp_flow_control_filter", None)
        if callable(add_fn):
            if key != (0x7E0, 0x7E8, False):
                add_fn(key[0], key[1], is_extended_id=key[2])
            self._hw_fc_installed.add(key)

    def send_only(
        self,
        payload: bytes,
        *,
        tx_id: int | None = None,
        timeout_s: float | None = None,
    ) -> None:
        """Transmit an ISO-TP payload without waiting for a response."""
        with self._lock:
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot transmit in listen-only mode")
            eff_tx = self.tx_id if tx_id is None else int(tx_id)
            try:
                if self.use_hardware_isotp:
                    self._hw_rx_dirty = True
                    self._ensure_hw_isotp_filter(eff_tx)
                    if timeout_s is None:
                        self.connection.send_isotp(
                            eff_tx,
                            payload,
                            is_extended_id=self.is_extended_id,
                        )
                    else:
                        self.connection.send_isotp(
                            eff_tx,
                            payload,
                            is_extended_id=self.is_extended_id,
                            timeout_s=max(0.05, float(timeout_s)),
                        )
                elif eff_tx != self._channel.config.tx_id or timeout_s is not None:
                    n_bs = (
                        self._channel.config.n_bs_timeout
                        if timeout_s is None
                        else max(0.001, float(timeout_s))
                    )
                    ch = IsoTpChannel(
                        IsoTpConfig(
                            tx_id=eff_tx,
                            rx_id=self.rx_id,
                            is_extended_id=self.is_extended_id,
                            pad_byte=self._channel.config.pad_byte,
                            n_bs_timeout=n_bs,
                            n_cr_timeout=self._channel.config.n_cr_timeout,
                        ),
                        send_frame=self._send_can_frame,
                        recv_frame=self._recv_can_frame,
                        clock=self._clock,
                        sleep=self._sleep,
                    )
                    ch.send(payload)
                else:
                    self._channel.send(payload)
            except (TransportError, IsoTpError) as exc:
                raise ProtocolError(str(exc)) from exc

    def recv_only(self, *, timeout_s: float = 1.0) -> bytes:
        """Receive one complete ISO-TP payload without transmitting a request."""
        with self._lock:
            try:
                if self.use_hardware_isotp:
                    self._ensure_hw_isotp_filter(self.tx_id)
                return self._recv_one(max(0.001, float(timeout_s)))
            except (TransportError, IsoTpError) as exc:
                raise ProtocolError(str(exc)) from exc

    def _raise_nrc78_limit(self, req_sid: int, max_pending: int | None = None) -> None:
        limit = self.max_pending if max_pending is None else max_pending
        raise NegativeResponseError(
            req_sid,
            NRC_RESPONSE_PENDING,
            f"exceeded max NRC 0x78 pending limit ({limit})",
        )

    @staticmethod
    def _is_nrc78_response(resp: bytes, req_sid: int) -> bool:
        return (
            len(resp) >= 3
            and resp[0] == 0x7F
            and resp[1] == req_sid
            and resp[2] == NRC_RESPONSE_PENDING
        )

    def _try_hw_isotp_request(  # noqa: PLR0913
        self,
        payload: bytes,
        *,
        req_sid: int,
        tx_id: int | None,
        timeout_s: float,
        pending_timeout_s: float,
        eff_max_pending: int,
        handle_nrc78: bool,
    ) -> bytes | None:
        if not (
            self.use_hardware_isotp
            and bool(getattr(self.connection, "prefers_atomic_isotp_request", False))
        ):
            return None
        if bool(getattr(self.connection, "handles_nrc78_in_atomic_request", False)):
            custom_nrc78 = (
                not handle_nrc78
                or eff_max_pending != self.max_pending
                or not math.isclose(float(pending_timeout_s), 5.0)
            )
            if custom_nrc78:
                return None
        req_isotp_fn = getattr(self.connection, "request_isotp", None)
        if not callable(req_isotp_fn):
            return None
        self._hw_rx_dirty = True
        eff_tx = self.tx_id if tx_id is None else int(tx_id)
        resp = bytes(
            req_isotp_fn(
                eff_tx,
                self.rx_id,
                payload,
                is_extended_id=self.is_extended_id,
                timeout_s=timeout_s,
            )
        )
        is_nrc78 = self._is_nrc78_response(resp, req_sid)
        if handle_nrc78 and is_nrc78:
            raise NegativeResponseError(
                req_sid,
                NRC_RESPONSE_PENDING,
                "atomic ISO-TP mode cannot wait for NRC 0x78 ResponsePending",
            )
        if not is_nrc78 and eff_tx == self.tx_id:
            self._hw_rx_dirty = False
        return resp

    def _prepare_rx_before_request(self) -> None:
        if self.use_hardware_isotp:
            if self._hw_rx_dirty:
                self.connection.flush()
        elif getattr(self.connection, "supports_nonblocking_burst_drain", True):
            self._channel.drain_rx()

    def request(  # noqa: PLR0913
        self,
        payload: bytes,
        *,
        timeout_s: float = 1.0,
        pending_timeout_s: float = 5.0,
        tx_id: int | None = None,
        handle_nrc78: bool = True,
        max_pending: int | None = None,
    ) -> bytes:
        """Send request payload and return response payload, handling NRC 0x78."""
        if not payload:
            raise ProtocolError("protocol request payload cannot be empty")
        req_sid = payload[0]
        eff_tx = self.tx_id if tx_id is None else int(tx_id)
        eff_max_pending = self.max_pending if max_pending is None else max(0, int(max_pending))
        with self._lock:
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot transmit in listen-only mode")
            try:
                cur_timeout = max(0.05, float(timeout_s))
                direct = self._try_hw_isotp_request(
                    payload,
                    req_sid=req_sid,
                    tx_id=tx_id,
                    timeout_s=cur_timeout,
                    pending_timeout_s=pending_timeout_s,
                    eff_max_pending=eff_max_pending,
                    handle_nrc78=handle_nrc78,
                )
                if direct is not None:
                    return direct
                self._prepare_rx_before_request()
                send_timeout = max(1.0, cur_timeout) if self.use_hardware_isotp else None
                self.send_only(payload, tx_id=tx_id, timeout_s=send_timeout)
                pending_count = 0
                while True:
                    resp = self._recv_one(cur_timeout)
                    is_nrc78 = self._is_nrc78_response(resp, req_sid)
                    if handle_nrc78 and is_nrc78:
                        pending_count += 1
                        if pending_count > eff_max_pending:
                            self._raise_nrc78_limit(req_sid, eff_max_pending)
                        cur_timeout = max(cur_timeout, float(pending_timeout_s))
                        continue
                    if self.use_hardware_isotp and not is_nrc78 and eff_tx == self.tx_id:
                        self._hw_rx_dirty = False
                    return resp
            except NegativeResponseError:
                raise
            except (TransportError, IsoTpError) as exc:
                raise ProtocolError(str(exc)) from exc


class ProtocolSession(ABC):
    """Active diagnostic/logging protocol session bound to a ``TransportConnection``."""

    protocol_id: str = ""

    def __init__(self, connection: TransportConnection) -> None:
        self.connection = connection
        self._open = False
        self._owns_connection = False
        self._lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._dynamic_watch_provider: Any | None = None
        self._selected_keys: list[str] = []

    def request_stop(self) -> None:
        """Signal an in-flight multi-request ``poll_once()`` cycle to abort promptly."""
        self._stop_event.set()

    def clear_stop(self) -> None:
        """Clear a previously requested stop signal before resuming polling."""
        self._stop_event.clear()

    def stop_requested(self) -> bool:
        """Return True when cooperative interruption has been requested."""
        return self._stop_event.is_set()

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self) -> None:
        with self._lock:
            if not self.connection.is_open:
                self.connection.open()
                self._owns_connection = True
            self._open = True

    def close(self) -> None:
        with self._lock:
            self._open = False
            if self._owns_connection:
                self._owns_connection = False
                with contextlib.suppress(Exception):
                    self.connection.close()

    def __enter__(self) -> Self:
        self.open()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @abstractmethod
    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        """Return all parameters known to this session."""

    def discover_parameters(self) -> tuple[ProtocolParameter, ...]:
        """Probe the ECU (when supported) and return supported parameters."""
        return self.available_parameters()

    def default_poll_keys(self) -> tuple[str, ...]:
        """Return preferred initial parameter keys for live protocol polling."""
        return ()

    def probe_capabilities(self, *, timeout_s: float = 2.0) -> Mapping[str, str]:
        """Return read-only capability summary rows for ECU Tools display."""
        _ = timeout_s
        empty: dict[str, str] = {}
        return empty

    def set_dynamic_watch_provider(self, provider: Any | None) -> None:  # noqa: ANN401
        """Attach or detach an optional protocol-backed DynamicWatchProvider."""
        with self._state_lock:
            self._dynamic_watch_provider = provider

    def supported_reset_modes(self) -> tuple[tuple[str, str], ...]:
        """Return ``((mode_id, display_label), ...)`` supported by ``reset_ecu``."""
        return (("learned", "Reset Learned Values / Clear DTCs"),)

    def perform_ecu_reset(self, *, mode: str = "learned", timeout_s: float = 2.0) -> str | None:
        """Optional protocol-specific ECU reset hook returning a status message or ``None``."""
        _ = (mode, timeout_s)
        return None

    def read_learning_table_values(self, *, timeout_s: float = 1.0) -> Any | None:  # noqa: ANN401
        """Optional protocol-specific LTV hook returning a snapshot or structured mapping."""
        _ = timeout_s
        return None

    def select_parameters(self, keys: Sequence[str]) -> tuple[str, ...]:
        """Choose the active parameter subset polled by ``poll_once()``."""
        avail = self.available_parameters()
        known = {p.key for p in avail}
        logparams = {p.logparam: p.key for p in avail if p.logparam is not None and p.logparam}
        chosen: list[str] = []
        seen: set[str] = set()
        for raw in keys:
            k = str(raw or "").strip()
            if k in logparams:
                k = logparams[k]
            if k in known and k not in seen:
                chosen.append(k)
                seen.add(k)
        with self._state_lock:
            self._selected_keys = chosen
            return tuple(chosen)

    def selected_parameters(self) -> tuple[str, ...]:
        with self._state_lock:
            return tuple(self._selected_keys)

    @abstractmethod
    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        """Execute one live polling cycle over the selected parameters."""

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        _ = timeout_s
        return EcuInfo(protocol_id=self.protocol_id)

    def read_dtcs(self, *, timeout_s: float = 1.0) -> list[DtcEntry]:
        _ = timeout_s
        return []

    def clear_dtcs(self, *, timeout_s: float = 1.0) -> bool:
        _ = timeout_s
        raise ProtocolError(f"{self.protocol_id} does not support clearing DTCs")

    def channel_defs(self) -> tuple[ProtocolParameter, ...]:
        """Return parameter descriptors to publish into ``ChannelCatalog``."""
        return self.available_parameters()


class ProtocolProvider(ABC):
    """Plugin interface for registering a diagnostic/logging protocol backend."""

    protocol_id: str = ""
    display_name: str = ""
    capabilities: ProtocolCapabilities = ProtocolCapabilities()

    def supported_reset_modes(self) -> tuple[tuple[str, str], ...]:
        """Return ``((mode_id, display_label), ...)`` supported by this protocol."""
        return (("learned", "Reset Learned Values / Clear DTCs"),)

    @abstractmethod
    def create_session(
        self,
        connection: TransportConnection,
        **options: Any,  # noqa: ANN401
    ) -> ProtocolSession:
        """Create an unopened ``ProtocolSession`` bound to ``connection``."""


class ProtocolRegistry:
    """Registry of available ``ProtocolProvider`` implementations."""

    def __init__(self) -> None:
        self._providers: dict[str, ProtocolProvider] = {}

    def register(self, provider: ProtocolProvider) -> None:
        pid = provider.protocol_id.strip().lower()
        if not pid:
            raise ValueError("ProtocolProvider.protocol_id cannot be empty")
        self._providers[pid] = provider

    def unregister(self, protocol_id: str) -> None:
        self._providers.pop(protocol_id.strip().lower(), None)

    def get(self, protocol_id: str) -> ProtocolProvider:
        key = protocol_id.strip().lower()
        if key not in self._providers:
            raise KeyError(f"Unknown protocol provider: {protocol_id!r}")
        return self._providers[key]

    def providers(self) -> tuple[ProtocolProvider, ...]:
        return tuple(self._providers.values())

    def create_session(
        self,
        protocol_id: str,
        connection: TransportConnection,
        **options: Any,  # noqa: ANN401
    ) -> ProtocolSession:
        return self.get(protocol_id).create_session(connection, **options)

    def describe_providers(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for prov in self._providers.values():
            caps = prov.capabilities
            out.append(
                {
                    "protocol_id": prov.protocol_id,
                    "display_name": prov.display_name,
                    "capabilities": {
                        "live_polling": caps.live_polling,
                        "fast_poll": caps.fast_poll,
                        "read_dtc": caps.read_dtc,
                        "clear_dtc": caps.clear_dtc,
                        "read_ecu_info": caps.read_ecu_info,
                        "read_memory": caps.read_memory,
                        "active_tests": caps.active_tests,
                        "work_support": caps.work_support,
                        "supported_transports": list(caps.supported_transports),
                    },
                }
            )
        return out


def finite_or_none(value: float) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


__all__ = [
    "NRC_RESPONSE_PENDING",
    "UDS_NRC_NAMES",
    "ConversionSpec",
    "DtcEntry",
    "EcuInfo",
    "IsoTpRequestClient",
    "NegativeResponseError",
    "ProtocolCapabilities",
    "ProtocolError",
    "ProtocolParameter",
    "ProtocolProvider",
    "ProtocolRegistry",
    "ProtocolSample",
    "ProtocolSession",
    "decode_j2012_dtc",
    "decode_uds_dtc",
    "encode_j2012_dtc",
    "finite_or_none",
]
