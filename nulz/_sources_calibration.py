"""OBD-II 09 04 and UDS 0x22 F189 / F190 ECU calibration identification state machine."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from nulz.transport.base import TransportError
from nulz.transport.isotp import IsoTpReceiver, encode_flow_control

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.model import FrameRecord

LOG = logging.getLogger(__name__)

CALIBRATION_REQUEST_ID = 0x7E0
CALIBRATION_RESPONSE_ID = 0x7E8
CALIBRATION_REQUEST = bytes.fromhex("02 09 04 00 00 00 00 00")
UDS_SWVER_REQUEST = bytes.fromhex("03 22 F1 89 00 00 00 00")
UDS_VIN_REQUEST = bytes.fromhex("03 22 F1 90 00 00 00 00")
CALIBRATION_FLOW_CONTROL = encode_flow_control()
CALIBRATION_PHASE_TIMEOUT = 0.5
CALIBRATION_TIMEOUT = 1.5
IDENTIFY_ECU = "identify-ecu"


@dataclass(frozen=True)
class EcuIdentity:
    run: int | None
    calibration_ids: tuple[str, ...] = ()
    request_id: int | None = None
    reason: str | None = None


class _CalibrationPacing(Protocol):
    calibration_read: CalibrationRead | None
    clock: Callable[[], float]


class _FallbackToNextProbeError(Exception):
    """Signal that the current ECU identity probe should advance to the next standard request."""

    def __init__(self, reason: str, *, target_mode: str | None = None) -> None:
        super().__init__(reason)
        self.target_mode = target_mode


_FallbackToNextProbe = _FallbackToNextProbeError


def _decode_uds_ascii(raw: bytes, expected_did: bytes, label: str) -> tuple[str, ...]:
    if len(raw) < 3 or raw[0] != 0x62 or raw[1:3] != expected_did:
        raise ValueError(f"ECU returned unexpected UDS {label} response")
    payload = raw[3:].rstrip(b"\x00 ")
    text = "".join(chr(b) for b in payload if 0x20 <= b < 0x7F).strip()
    if len(text) < 3:
        raise ValueError(f"ECU returned invalid UDS {label} payload")
    return (text,)


class CalibrationRead:
    """Read ECU identification via standard OBD-II 09 04 or UDS 0x22 F189 / F190."""

    def __init__(
        self,
        run: int | None,
        deadline: float,
        *,
        request_id: int | None = None,
        fallback_deadline: float | None = None,
    ) -> None:
        self.run = run
        self.deadline = deadline
        self.fallback_deadline = fallback_deadline
        self.request_id = request_id
        self.mode = "obd09"
        self._isotp = IsoTpReceiver(require_exact_dlc=False, max_payload=4095)
        self.reasons: list[str] = []

    @property
    def length(self) -> int:
        return self._isotp.expected_len or 0

    @length.setter
    def length(self, value: int) -> None:
        self._isotp.expected_len = value or None

    @property
    def payload(self) -> bytearray:
        return self._isotp.payload

    @property
    def sequence(self) -> int:
        return self._isotp.next_seq

    @sequence.setter
    def sequence(self, value: int) -> None:
        self._isotp.next_seq = value

    def failure_prefix(self) -> str:
        return "; ".join(self.reasons)

    def probe_label(self, mode: str | None = None) -> str:
        cur = self.mode if mode is None else mode
        return {
            "obd09": "OBD 09 04",
            "uds_f189": "UDS 0x22 F189",
            "uds_f190": "UDS 0x22 F190",
        }.get(cur, cur)

    def switch_to_next(
        self,
        now: float,
        reason: str,
        *,
        target_mode: str | None = None,
    ) -> bytes | None:
        if reason:
            self.reasons.append(reason)
        self._isotp.reset()
        next_mode = target_mode
        if next_mode is None:
            if self.mode == "obd09":
                next_mode = "uds_f189"
            elif self.mode == "uds_f189":
                next_mode = "uds_f190"
        if next_mode == "uds_f189":
            self.mode = "uds_f189"
            self.fallback_deadline = now + CALIBRATION_PHASE_TIMEOUT
            self.deadline = max(self.deadline, now + CALIBRATION_TIMEOUT)
            return UDS_SWVER_REQUEST
        if next_mode == "uds_f190":
            self.mode = "uds_f190"
            self.fallback_deadline = None
            self.deadline = max(self.deadline, now + CALIBRATION_PHASE_TIMEOUT)
            return UDS_VIN_REQUEST
        return None

    def _feed_isotp(self, data: bytes) -> tuple[bool, bytes | None]:
        res = self._isotp.feed(data)
        if res.error is not None:
            if "sequence" in res.error.lower():
                raise ValueError("invalid calibration response sequence")
            raise ValueError(res.error)
        if res.need_flow_control:
            return True, None
        if res.complete and res.payload is not None:
            return False, res.payload
        return False, None

    def receive(self, data: bytes) -> tuple[bool, tuple[str, ...] | None]:
        """Return ``(flow_control_needed, completed_ids)``."""
        if len(data) < 2:
            raise ValueError("invalid calibration response length")
        if self.mode == "uds_f189":
            return self._receive_uds(data, b"\xf1\x89", "F189", fallback_next="uds_f190")
        if self.mode == "uds_f190":
            return self._receive_uds(data, b"\xf1\x90", "F190", fallback_next=None)
        if not self.length:
            pci_type = data[0] >> 4
            pci_len = data[0] & 0x0F
            if (
                pci_type == 0
                and 3 <= pci_len <= 7
                and len(data) >= 4
                and data[1] == 0x7F
                and data[2] == 0x09
            ):
                raise _FallbackToNextProbeError(f"OBD 09 04 NRC 0x{data[3]:02X}")
            if pci_type == 1 and len(data) >= 5:
                length = ((data[0] & 0x0F) << 8) | data[1]
                count = data[4]
                if data[2:4] != b"\x49\x04" or not count or length != 3 + 16 * count:
                    raise _FallbackToNextProbeError("ECU did not return OBD 09 04 calibration IDs")
            else:
                raise _FallbackToNextProbeError("ECU did not return OBD 09 04 calibration IDs")
        flow, assembled = self._feed_isotp(data)
        if assembled is None:
            return flow, None
        return False, tuple(
            assembled[offset : offset + 16].rstrip(b"\x00 ").decode("ascii", "replace")
            for offset in range(3, len(assembled), 16)
            if assembled[offset : offset + 16].rstrip(b"\x00 ")
        )

    @staticmethod
    def _reject_uds(fallback_msg: str, final_msg: str, fallback_next: str | None) -> None:
        if fallback_next is not None:
            raise _FallbackToNextProbeError(fallback_msg, target_mode=fallback_next)
        raise ValueError(final_msg)

    def _receive_uds_initial(
        self,
        data: bytes,
        expected_did: bytes,
        label: str,
        *,
        fallback_next: str | None,
    ) -> tuple[bool, tuple[str, ...] | None]:
        pci_type = data[0] >> 4
        if pci_type == 0:
            pci_len = data[0] & 0x0F
            if 3 <= pci_len <= 7 and len(data) >= 4 and data[1] == 0x7F and data[2] == 0x22:
                msg = f"UDS 0x22 {label} NRC 0x{data[3]:02X}"
                self._reject_uds(msg, msg, fallback_next)
            if 3 <= pci_len <= 7 and len(data) >= 4 and data[1] == 0x62:
                _flow, assembled = self._feed_isotp(data)
                if assembled is None:
                    raise ValueError(f"ECU did not return UDS {label} identity")
                return False, _decode_uds_ascii(assembled, expected_did, label)
            self._reject_uds(
                f"unexpected UDS {label} response",
                f"ECU did not return UDS {label} identity",
                fallback_next,
            )
        if pci_type == 1:
            if len(data) < 5 or data[2] != 0x62 or data[3:5] != expected_did:
                self._reject_uds(
                    f"unexpected UDS {label} first frame",
                    f"ECU did not return UDS {label} identity",
                    fallback_next,
                )
            flow, _assembled = self._feed_isotp(data)
            return flow, None
        self._reject_uds(
            f"unexpected UDS {label} PCI",
            f"ECU did not return UDS {label} identity",
            fallback_next,
        )
        return False, None  # unreachable; _reject_uds always raises

    def _receive_uds(
        self,
        data: bytes,
        expected_did: bytes,
        label: str,
        *,
        fallback_next: str | None,
    ) -> tuple[bool, tuple[str, ...] | None]:
        if not self.length:
            return self._receive_uds_initial(data, expected_did, label, fallback_next=fallback_next)
        flow, assembled = self._feed_isotp(data)
        if assembled is None:
            return flow, None
        return False, _decode_uds_ascii(assembled, expected_did, label)


@dataclass(frozen=True, slots=True)
class _CalibrationTxTarget:
    bus: object
    can_module: object
    clock: Callable[[], float]
    on_tx: Callable[[int, bytes, float], object] | None = None


def _send_calibration_frame(target: _CalibrationTxTarget, payload: bytes) -> None:
    message_cls = getattr(target.can_module, "Message", None)
    send_fn = getattr(target.bus, "send", None)
    if not callable(message_cls) or not callable(send_fn):
        raise TransportError("CAN bus/module does not support sending calibration frames")
    send_fn(
        message_cls(
            arbitration_id=CALIBRATION_REQUEST_ID,
            data=payload,
            is_extended_id=False,
        ),
        timeout=0.1,
    )
    if target.on_tx is not None:
        sent_at = target.clock()
        try:
            target.on_tx(CALIBRATION_REQUEST_ID, payload, sent_at)
        except Exception:
            LOG.debug("calibration on_tx callback failed", exc_info=True)


def _advance_calibration_timeout(
    target: _CalibrationTxTarget,
    read: CalibrationRead,
    emit: Callable[[object], object],
    pacing: _CalibrationPacing,
) -> bool:
    now = pacing.clock()
    if now >= read.deadline:
        pacing.calibration_read = None
        prefix = read.failure_prefix()
        emit(
            EcuIdentity(
                read.run,
                request_id=read.request_id,
                reason=f"timeout ({prefix})" if prefix else "timeout",
            )
        )
        return True
    if (
        read.mode in ("obd09", "uds_f189")
        and not read.length
        and read.fallback_deadline is not None
        and now >= read.fallback_deadline
    ):
        payload = read.switch_to_next(now, f"{read.probe_label()} timeout")
        if payload is None:
            pacing.calibration_read = None
            emit(
                EcuIdentity(
                    read.run,
                    request_id=read.request_id,
                    reason=read.failure_prefix() or "timeout",
                )
            )
            return True
        next_label = read.probe_label()
        try:
            _send_calibration_frame(target, payload)
        except Exception as error:  # noqa: BLE001
            pacing.calibration_read = None
            emit(
                EcuIdentity(
                    read.run,
                    request_id=read.request_id,
                    reason=f"{next_label} fallback send failed: {error}",
                )
            )
        return True
    return False


def _handle_calibration_fallback(
    target: _CalibrationTxTarget,
    read: CalibrationRead,
    fallback: _FallbackToNextProbeError,
    *,
    now: float,
) -> tuple[tuple[str, ...] | None, str | None]:
    payload = read.switch_to_next(now, str(fallback), target_mode=fallback.target_mode)
    if payload is None:
        return (), read.failure_prefix() or str(fallback)
    next_label = read.probe_label()
    try:
        _send_calibration_frame(target, payload)
    except Exception as error:  # noqa: BLE001
        prefix = read.failure_prefix()
        reason = (
            f"{prefix}; {next_label} send failed: {error}"
            if prefix
            else f"{next_label} send failed: {error}"
        )
        return (), reason
    return None, None


def _read_calibration(  # noqa: PLR0913
    bus: object,
    can_module: object,
    frame: FrameRecord | None,
    emit: Callable[[object], object],
    pacing: _CalibrationPacing,
    *,
    on_tx: Callable[[int, bytes, float], object] | None = None,
) -> None:
    read = pacing.calibration_read
    if read is None:
        return
    target = _CalibrationTxTarget(bus=bus, can_module=can_module, clock=pacing.clock, on_tx=on_tx)
    if _advance_calibration_timeout(target, read, emit, pacing):
        return
    now = pacing.clock()
    if (
        frame is None
        or frame.arbitration_id != CALIBRATION_RESPONSE_ID
        or frame.is_extended_id
        or frame.is_error_frame
        or frame.is_remote_frame
    ):
        return
    reason: str | None = None
    can_error_cls = getattr(can_module, "CanError", Exception)
    try:
        flow, ids = read.receive(frame.data)
        if flow:
            _send_calibration_frame(target, CALIBRATION_FLOW_CONTROL)
    except _FallbackToNextProbeError as fallback:
        ids, reason = _handle_calibration_fallback(target, read, fallback, now=now)
    except (ValueError, can_error_cls, TransportError, OSError) as error:
        ids = ()
        prefix = read.failure_prefix()
        reason = f"{prefix}; {error}" if prefix else str(error)
    if ids is not None:
        pacing.calibration_read = None
        emit(EcuIdentity(read.run, ids, request_id=read.request_id, reason=reason))
