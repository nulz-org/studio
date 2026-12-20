"""ISO 14229-1 UDS diagnostic and fast-poll protocol over ISO-TP CAN.

Implements:
- 0x10 DiagnosticSessionControl (0x01 default, 0x02 programming, 0x03 extended)
- 0x11 ECUReset (0x01 hardReset, 0x02 keyOffOnReset, 0x03 softReset)
- 0x14 ClearDiagnosticInformation (0x14 FF FF FF)
- 0x19 ReadDTCInformation (0x02 reportDTCByStatusMask, 0x04 reportDTCSnapshotRecordByDTCNumber)
- 0x22 ReadDataByIdentifier (single and batched multi-DID reads with fallback)
- 0x23 ReadMemoryByAddress (configurable ALFID, default 0x14 = 4-byte addr / 1-byte len)
- 0x2C DynamicallyDefineDataIdentifier (0x01 by DID, 0x02 by memory address, 0x03 clear)
- 0x31 RoutineControl (0x01 start, 0x02 stop, 0x03 requestResults)
- 0x3E TesterPresent (with automatic periodic keep-alive timer)
- Automatic NRC 0x78 (Response Pending) handling via ``IsoTpRequestClient``
"""

from __future__ import annotations

from dataclasses import dataclass
import struct
import time
from typing import Any, Callable, Sequence

from nulz.protocols.base import (
    DtcEntry,
    EcuInfo,
    IsoTpRequestClient,
    NegativeResponseError,
    ProtocolCapabilities,
    ProtocolError,
    ProtocolParameter,
    ProtocolProvider,
    ProtocolSample,
    ProtocolSession,
    decode_uds_dtc,
)
from nulz.transport.base import TransportConnection
from nulz.transport.isotp import IsoTpTimeoutError

UDS_DEFAULT_TX_ID = 0x7E0
UDS_DEFAULT_RX_ID = 0x7E8

UDS_SESSION_DEFAULT = 0x01
UDS_SESSION_PROGRAMMING = 0x02
UDS_SESSION_EXTENDED = 0x03

UDS_DDDI_DEFAULT_ID = 0xF200


@dataclass(frozen=True)
class UdsDidSpec:
    """Descriptor for a UDS DID (0x22) or memory-backed parameter (0x2C/0x23)."""

    key: str
    label: str
    group: str = "UDS"
    unit: str = ""
    digits: int = 2
    did: int | None = None
    ram_address: int | None = None
    length: int = 1
    signed: bool = False
    endian: str = "big"
    scale: float = 1.0
    offset: float = 0.0
    decoder: Callable[[bytes], float] | None = None
    logparam: str | None = None
    description: str = ""

    def decode(self, raw: bytes) -> float:
        if len(raw) < self.length:
            raise ProtocolError(
                f"parameter {self.key!r} expected {self.length} bytes, got {len(raw)}"
            )
        chunk = raw[: self.length]
        if self.decoder is not None:
            return float(self.decoder(chunk))
        if self.length == 1:
            val = struct.unpack(">b" if self.signed else ">B", chunk)[0]
        elif self.length == 2:
            fmt = (">" if self.endian == "big" else "<") + ("h" if self.signed else "H")
            val = struct.unpack(fmt, chunk)[0]
        elif self.length == 4:
            fmt = (">" if self.endian == "big" else "<") + ("i" if self.signed else "I")
            val = struct.unpack(fmt, chunk)[0]
        else:
            val = int.from_bytes(
                chunk,
                byteorder="big" if self.endian == "big" else "little",
                signed=self.signed,
            )
        return float(val) * self.scale + self.offset

    def to_parameter(self, prefix: str = "uds") -> ProtocolParameter:
        param_id = (
            f"22_{self.did:04X}"
            if self.did is not None
            else (f"RAM_{self.ram_address:08X}" if self.ram_address is not None else self.key)
        )
        return ProtocolParameter(
            key=f"{prefix}:{self.key}" if not self.key.startswith(f"{prefix}:") else self.key,
            param_id=param_id,
            label=self.label,
            group=self.group,
            unit=self.unit,
            digits=self.digits,
            numeric=True,
            description=self.description or f"UDS {param_id}",
            logparam=self.logparam,
            address=self.ram_address if self.ram_address is not None else self.did,
            length=self.length,
            endian=self.endian,
        )


# Standard ISO 14229-1 identification DIDs (0xF1xx).
UDS_STANDARD_INFO_DIDS: dict[str, int] = {
    "vin": 0xF190,
    "ecu_hw_number": 0xF191,
    "ecu_sw_number": 0xF195,
    "part_number": 0xF187,
    "cal_id": 0xF181,
}


def _decode_dtc_status_label(status_byte: int) -> str:
    if status_byte & 0x08:
        return "confirmed"
    if status_byte & 0x04:
        return "pending"
    if status_byte & 0x01:
        return "active"
    return "stored"


def _clean_ascii(raw: bytes) -> str:
    return bytes(b for b in raw if 0x20 <= b <= 0x7E).decode("ascii", errors="ignore").strip()


class UdsSession(ProtocolSession):
    """ISO 14229-1 UDS diagnostic and fast-poll session."""

    protocol_id = "uds"

    def __init__(
        self,
        connection: TransportConnection,
        *,
        tx_id: int = UDS_DEFAULT_TX_ID,
        rx_id: int = UDS_DEFAULT_RX_ID,
        is_extended_id: bool = False,
        use_hardware_isotp: bool | None = None,
        dids: Sequence[UdsDidSpec] = (),
        dddi_id: int = UDS_DDDI_DEFAULT_ID,
        fast_poll_mode: str = "auto",
        tester_present_interval_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(connection)
        self.tx_id = int(tx_id)
        self.rx_id = int(rx_id)
        self.protocol_id = "uds"
        self.dddi_id = int(dddi_id) & 0xFFFF
        self.fast_poll_mode = (fast_poll_mode or "auto").strip().lower()
        self.tester_present_interval_s = max(0.2, float(tester_present_interval_s))
        self._clock = clock
        self._last_tester_present_at: float | None = None
        self._active_session: int = UDS_SESSION_DEFAULT
        self._dddi_configured_sig: tuple[tuple[str, int | None, int | None, int], ...] = ()
        self._dddi_supported: bool | None = None
        self._multi_did_supported: bool = True

        self._client = IsoTpRequestClient(
            connection,
            tx_id=self.tx_id,
            rx_id=self.rx_id,
            is_extended_id=is_extended_id,
            use_hardware_isotp=use_hardware_isotp,
            pad_byte=0x00,
            clock=clock,
            sleep=sleep,
        )

        self._specs_by_key: dict[str, tuple[UdsDidSpec, ProtocolParameter]] = {}
        for spec in dids:
            param = spec.to_parameter(prefix="uds")
            self._specs_by_key[param.key] = (spec, param)

    def close(self) -> None:
        with self._lock:
            self._invalidate_session_cache()
            self._client.reset_hw_filters()
            super().close()

    def register_parameter(self, spec: UdsDidSpec) -> ProtocolParameter:
        """Register an additional DID or RAM parameter on this session."""
        with self._lock:
            param = spec.to_parameter(prefix="uds")
            self._specs_by_key[param.key] = (spec, param)
            self._dddi_configured_sig = ()
            return param

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        with self._lock:
            return tuple(pair[1] for pair in self._specs_by_key.values())

    def uds_request(
        self,
        sid: int,
        data: bytes = b"",
        *,
        timeout_s: float = 1.0,
        pending_timeout_s: float = 5.0,
    ) -> bytes:
        """Send a raw ISO 14229-1 UDS service request and return the positive response body."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("UDS session is closed")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("UDS transport connection is not open")
            req_sid = int(sid) & 0xFF
            payload = bytes([req_sid]) + bytes(data)
            resp = self._client.request(
                payload,
                timeout_s=timeout_s,
                pending_timeout_s=pending_timeout_s,
                handle_nrc78=True,
            )
            if not resp:
                raise ProtocolError(f"empty UDS response for SID 0x{req_sid:02X}")
            if resp[0] == 0x7F:
                if len(resp) >= 3:
                    raise NegativeResponseError(resp[1], resp[2])
                raise ProtocolError(f"truncated UDS negative response: {resp.hex(' ')}")
            expected_pos = (req_sid + 0x40) & 0xFF
            if resp[0] != expected_pos:
                raise ProtocolError(
                    f"unexpected UDS response SID 0x{resp[0]:02X} (expected 0x{expected_pos:02X})"
                )
            return bytes(resp[1:])

    def start_diagnostic_session(
        self,
        session_type: int | None = None,
        *,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Service 0x10 DiagnosticSessionControl (default: 0x03 extended)."""
        with self._lock:
            sess = UDS_SESSION_EXTENDED if session_type is None else int(session_type)
            if not (0 <= sess <= 0xFF):
                raise ProtocolError(f"session_type out of range: {sess}")
            body = self.uds_request(0x10, bytes([sess]), timeout_s=timeout_s)
            if not body or body[0] != sess:
                raise ProtocolError(
                    f"unexpected 0x10 response body for session 0x{sess:02X}: {body.hex(' ')}"
                )
            self._active_session = sess
            self._last_tester_present_at = self._clock()
            # Session change clears volatile dynamic definitions and may unlock services.
            self._dddi_configured_sig = ()
            self._dddi_supported = None
            self._multi_did_supported = True
            return body

    def tester_present(
        self,
        *,
        suppress_response: bool = False,
        timeout_s: float = 0.5,
    ) -> None:
        """Service 0x3E TesterPresent keep-alive (0x00 normal, 0x80 suppressPosRspMsgIndicationBit)."""
        with self._lock:
            sub = 0x80 if suppress_response else 0x00
            if suppress_response:
                self._client.send_only(bytes([0x3E, sub]))
            else:
                self.uds_request(0x3E, bytes([sub]), timeout_s=timeout_s)
            self._last_tester_present_at = self._clock()

    def maybe_send_tester_present(self, *, timeout_s: float = 0.5) -> bool:
        """Send TesterPresent when in a non-default session and interval has elapsed."""
        with self._lock:
            if self._active_session == UDS_SESSION_DEFAULT:
                return False
            now = self._clock()
            if (
                self._last_tester_present_at is not None
                and (now - self._last_tester_present_at) < self.tester_present_interval_s
            ):
                return False
            self.tester_present(suppress_response=False, timeout_s=timeout_s)
            return True

    def read_data_by_identifier(
        self,
        dids: Sequence[int],
        *,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Service 0x22 ReadDataByIdentifier returning raw response body after 0x62."""
        with self._lock:
            if not dids:
                raise ProtocolError("read_data_by_identifier requires at least one DID")
            req = bytearray()
            for did in dids:
                did_i = int(did)
                if not (0 <= did_i <= 0xFFFF):
                    raise ProtocolError(f"DID out of range (0..0xFFFF): {did}")
                req.extend(struct.pack(">H", did_i))
            return self.uds_request(0x22, bytes(req), timeout_s=timeout_s)

    def read_memory_by_address(
        self,
        address: int,
        size: int,
        *,
        addr_bytes: int = 4,
        size_bytes: int = 1,
        use_alfid: bool = True,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Service 0x23 ReadMemoryByAddress (ISO 14229-1 ALFID encoding by default)."""
        with self._lock:
            eff_size_bytes = int(size_bytes)
            addr_i = int(address)
            size_i = int(size)
            if not (1 <= addr_bytes <= 4) or not (1 <= eff_size_bytes <= 4):
                raise ProtocolError("addr_bytes and size_bytes must be in 1..4")
            if addr_i < 0 or addr_i >= (1 << (8 * addr_bytes)):
                raise ProtocolError(f"address 0x{addr_i:X} out of range for {addr_bytes}-byte address")
            if size_i <= 0 or size_i >= (1 << (8 * eff_size_bytes)):
                raise ProtocolError(f"size {size_i} out of range for {eff_size_bytes}-byte length")
            addr_raw = addr_i.to_bytes(addr_bytes, "big")
            size_raw = size_i.to_bytes(eff_size_bytes, "big")
            if use_alfid:
                alfid = ((eff_size_bytes & 0x0F) << 4) | (addr_bytes & 0x0F)
                req = bytes([alfid]) + addr_raw + size_raw
            else:
                req = addr_raw + size_raw
            return self.uds_request(0x23, req, timeout_s=timeout_s)

    def clear_dddi(self, dddi: int | None = None, *, timeout_s: float = 1.0) -> None:
        """Service 0x2C subfunction 0x03 clearDynamicallyDefinedDataIdentifier."""
        with self._lock:
            target = self.dddi_id if dddi is None else int(dddi)
            if not (0 <= target <= 0xFFFF):
                raise ProtocolError(f"DDDI out of range (0..0xFFFF): {target}")
            self.uds_request(0x2C, bytes([0x03]) + struct.pack(">H", target), timeout_s=timeout_s)
            self._dddi_configured_sig = ()

    def define_dddi_by_identifiers(
        self,
        entries: Sequence[tuple[int, int, int]],
        *,
        dddi: int | None = None,
        clear_first: bool = True,
        timeout_s: float = 1.0,
    ) -> int:
        """Service 0x2C subfunction 0x01 defineByIdentifier.

        Each entry is ``(source_did, position_in_source_1based, memory_size)``.
        """
        with self._lock:
            if not entries:
                raise ProtocolError("define_dddi_by_identifiers requires at least one entry")
            target = self.dddi_id if dddi is None else int(dddi)
            if not (0 <= target <= 0xFFFF):
                raise ProtocolError(f"DDDI out of range (0..0xFFFF): {target}")
            req = bytearray([0x01])
            req.extend(struct.pack(">H", target))
            for src_did, pos, mem_size in entries:
                d_i, p_i, s_i = int(src_did), int(pos), int(mem_size)
                if not (0 <= d_i <= 0xFFFF):
                    raise ProtocolError(f"source DID out of range (0..0xFFFF): {src_did}")
                if not (1 <= p_i <= 0xFF):
                    raise ProtocolError(f"position_in_source must be 1..255, got {pos}")
                if not (1 <= s_i <= 0xFF):
                    raise ProtocolError(f"memory_size must be 1..255, got {mem_size}")
                req.extend(struct.pack(">HBB", d_i, p_i, s_i))
            if clear_first:
                try:
                    self.clear_dddi(target, timeout_s=timeout_s)
                except NegativeResponseError:
                    pass
            self._dddi_configured_sig = ()
            self.uds_request(0x2C, bytes(req), timeout_s=timeout_s)
            return target

    def define_dddi_by_memory_addresses(
        self,
        entries: Sequence[tuple[int, int]],
        *,
        dddi: int | None = None,
        addr_bytes: int = 4,
        size_bytes: int = 1,
        clear_first: bool = True,
        timeout_s: float = 1.0,
    ) -> int:
        """Service 0x2C subfunction 0x02 defineByMemoryAddress."""
        with self._lock:
            if not entries:
                raise ProtocolError("define_dddi_by_memory_addresses requires at least one entry")
            if not (1 <= addr_bytes <= 4) or not (1 <= size_bytes <= 4):
                raise ProtocolError("addr_bytes and size_bytes must be in 1..4")
            target = self.dddi_id if dddi is None else int(dddi)
            if not (0 <= target <= 0xFFFF):
                raise ProtocolError(f"DDDI out of range (0..0xFFFF): {target}")
            alfid = ((size_bytes & 0x0F) << 4) | (addr_bytes & 0x0F)
            req = bytearray([0x02])
            req.extend(struct.pack(">H", target))
            req.append(alfid)
            max_addr = 1 << (8 * addr_bytes)
            max_size = 1 << (8 * size_bytes)
            for addr, length in entries:
                a_i, l_i = int(addr), int(length)
                if a_i < 0 or a_i >= max_addr:
                    raise ProtocolError(f"address 0x{a_i:X} out of range for {addr_bytes}-byte address")
                if l_i <= 0 or l_i >= max_size:
                    raise ProtocolError(f"length {l_i} out of range for {size_bytes}-byte size")
                req.extend(a_i.to_bytes(addr_bytes, "big"))
                req.extend(l_i.to_bytes(size_bytes, "big"))
            if clear_first:
                try:
                    self.clear_dddi(target, timeout_s=timeout_s)
                except NegativeResponseError:
                    pass
            self._dddi_configured_sig = ()
            self.uds_request(0x2C, bytes(req), timeout_s=timeout_s)
            return target

    def routine_control(
        self,
        subfunction: int,
        routine_id: int,
        option_record: bytes = b"",
        *,
        timeout_s: float = 2.0,
    ) -> bytes:
        """Service 0x31 RoutineControl (0x01 start, 0x02 stop, 0x03 requestResults)."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("UDS session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot run RoutineControl (0x31) in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("UDS transport connection is not open")
            sub_i, rid_i = int(subfunction), int(routine_id)
            if not (0 <= sub_i <= 0xFF) or not (0 <= rid_i <= 0xFFFF):
                raise ProtocolError(
                    f"0x31 subfunction/routine_id out of range: {subfunction}, {routine_id}"
                )
            req = bytes([sub_i]) + struct.pack(">H", rid_i) + bytes(option_record)
            return self.uds_request(0x31, req, timeout_s=timeout_s)

    def read_dtcs(
        self,
        *,
        status_mask: int = 0xFF,
        timeout_s: float = 1.0,
    ) -> list[DtcEntry]:
        """Read DTCs via ISO 14229-1 Service 0x19 subfunction 0x02 (reportDTCByStatusMask)."""
        with self._lock:
            body = self.uds_request(
                0x19,
                bytes([0x02, int(status_mask) & 0xFF]),
                timeout_s=timeout_s,
            )
            if len(body) < 2 or body[0] != 0x02:
                raise ProtocolError(f"unexpected 0x19 0x02 response: {body.hex(' ')}")
            # body[1] is DTCStatusAvailabilityMask, followed by 4-byte records [b0, b1, b2, status]
            records = body[2:]
            out: list[DtcEntry] = []
            for idx in range(0, len(records) - (len(records) % 4), 4):
                code, raw24 = decode_uds_dtc(records[idx], records[idx + 1], records[idx + 2])
                st = records[idx + 3]
                out.append(
                    DtcEntry(
                        code=code,
                        raw_code=raw24,
                        status=_decode_dtc_status_label(st),
                        status_byte=st,
                    )
                )
            return out

    def clear_dtcs(
        self,
        *,
        group_of_dtc: int = 0xFFFFFF,
        group_bytes: int = 3,
        timeout_s: float = 2.0,
    ) -> bool:
        """Service 0x14 ClearDiagnosticInformation (default 0xFFFFFF)."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("UDS session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot clear UDS DTCs in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("UDS transport connection is not open")
            eff_bytes = int(group_bytes)
            if eff_bytes not in (2, 3):
                raise ProtocolError(f"group_bytes must be 2 or 3, got {eff_bytes}")
            eff_group = int(group_of_dtc)
            if eff_group < 0 or eff_group >= (1 << (8 * eff_bytes)):
                raise ProtocolError(
                    f"group_of_dtc 0x{eff_group:X} out of range for {eff_bytes} bytes"
                )
            req = eff_group.to_bytes(eff_bytes, "big")
            self.uds_request(0x14, req, timeout_s=timeout_s)
            return True

    def _invalidate_session_cache(self) -> None:
        self._active_session = UDS_SESSION_DEFAULT
        self._dddi_configured_sig = ()
        self._last_tester_present_at = None
        self._dddi_supported = None
        self._multi_did_supported = True

    def ecu_reset(
        self,
        reset_type: int = 0x01,
        *,
        timeout_s: float = 2.0,
    ) -> bytes:
        """Service 0x11 ECUReset (0x01 hardReset, 0x02 keyOffOnReset, 0x03 softReset)."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("UDS session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot issue UDS ECUReset in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("UDS transport connection is not open")
            rt = int(reset_type)
            if rt < 1 or rt > 0x7F:
                raise ProtocolError(
                    f"UDS ECUReset subfunction 0x{rt:X} must be in 0x01..0x7F"
                )
            try:
                body = self.uds_request(0x11, bytes([rt]), timeout_s=timeout_s)
            except NegativeResponseError:
                raise
            except ProtocolError as exc:
                if isinstance(exc.__cause__, IsoTpTimeoutError):
                    # ECU may reboot before replying; invalidate cached session state.
                    self._invalidate_session_cache()
                raise
            if not body or body[0] != rt:
                raise ProtocolError(
                    f"unexpected UDS ECUReset response payload: {body.hex(' ')}"
                )
            self._invalidate_session_cache()
            return body

    def read_dtc_freeze_frame(
        self,
        dtc_raw: int,
        *,
        record_number: int = 0xFF,
        is_16bit_dtc: bool = False,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Read DTC snapshot / freeze frame via ISO 14229-1 Service 0x19 0x04."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("UDS session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot read UDS freeze frame in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("UDS transport connection is not open")
            rec = int(record_number)
            if rec < 0 or rec > 0xFF:
                raise ProtocolError(f"freeze frame record_number {rec} out of 8-bit range")
            raw_val = int(dtc_raw)
            if raw_val < 0 or raw_val > 0xFFFFFF:
                raise ProtocolError(f"UDS DTC raw value 0x{raw_val:X} out of 24-bit range")
            uds_dtc = (raw_val << 8) & 0xFFFFFF if (is_16bit_dtc and raw_val <= 0xFFFF) else raw_val
            expected_dtc = uds_dtc.to_bytes(3, "big")
            req = bytes([0x04]) + expected_dtc + bytes([rec])
            body = self.uds_request(0x19, req, timeout_s=timeout_s)
            if len(body) < 5 or body[0] != 0x04 or body[1:4] != expected_dtc:
                raise ProtocolError(
                    f"unexpected UDS 0x19 0x04 freeze frame response: {body.hex(' ')}"
                )
            return body

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        """Query standard ISO 14229-1 0xF1xx identification DIDs."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("UDS session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot read UDS ECU info in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("UDS transport connection is not open")
            vin = ""
            cal_id = ""
            part_number = ""
            ecu_id = ""
            extra: dict[str, str] = {}
            saw_ecu_reply = False
            first_timeout: ProtocolError | None = None

            for field_name, did in UDS_STANDARD_INFO_DIDS.items():
                try:
                    body = self.read_data_by_identifier([did], timeout_s=timeout_s)
                    saw_ecu_reply = True
                    if len(body) >= 2 and struct.unpack(">H", body[:2])[0] == did:
                        val = _clean_ascii(body[2:])
                        if val:
                            if field_name == "vin":
                                vin = val[:17]
                            elif field_name == "cal_id":
                                cal_id = val
                            elif field_name == "part_number" and not part_number:
                                part_number = val
                            else:
                                extra[field_name] = val
                except NegativeResponseError:
                    saw_ecu_reply = True
                    continue
                except ProtocolError as exc:
                    if (
                        getattr(self.connection.config, "listen_only", False)
                        or not getattr(self.connection, "is_open", True)
                        or not isinstance(exc.__cause__, IsoTpTimeoutError)
                    ):
                        raise
                    if first_timeout is None:
                        first_timeout = exc
                    continue

            if not saw_ecu_reply and first_timeout is not None:
                raise first_timeout

            return EcuInfo(
                protocol_id=self.protocol_id,
                vin=vin,
                cal_id=cal_id,
                ecu_id=ecu_id,
                part_number=part_number,
                extra=extra,
            )

    def _poll_via_dddi(
        self,
        specs: Sequence[tuple[str, UdsDidSpec]],
        *,
        timeout_s: float,
    ) -> dict[str, float] | None:
        spec_sig = tuple((k, sp.did, sp.ram_address, sp.length) for k, sp in specs)
        total_bytes = sum(sp.length for _k, sp in specs)

        def _configure() -> bool:
            if all(sp.did is not None for _k, sp in specs):
                entries = [(int(sp.did), 1, sp.length) for _k, sp in specs]  # type: ignore[arg-type]
                self.define_dddi_by_identifiers(entries, timeout_s=timeout_s)
            elif all(sp.ram_address is not None for _k, sp in specs):
                entries_mem = [(int(sp.ram_address), sp.length) for _k, sp in specs]  # type: ignore[arg-type]
                self.define_dddi_by_memory_addresses(entries_mem, timeout_s=timeout_s)
            else:
                return False
            self._dddi_configured_sig = spec_sig
            return True

        was_cached = self._dddi_configured_sig == spec_sig
        if not was_cached:
            if not _configure():
                return None
        try:
            body = self.read_data_by_identifier([self.dddi_id], timeout_s=timeout_s)
        except NegativeResponseError:
            if not was_cached:
                raise
            # ECU may have reset / timed out S3; reconfigure DDDI once.
            self._dddi_configured_sig = ()
            if not _configure():
                return None
            body = self.read_data_by_identifier([self.dddi_id], timeout_s=timeout_s)
        if len(body) < 2 or struct.unpack(">H", body[:2])[0] != self.dddi_id:
            raise ProtocolError(
                f"unexpected DDDI 0x{self.dddi_id:04X} response: {body.hex(' ')}"
            )
        raw = body[2:]
        if len(raw) < total_bytes:
            raise ProtocolError(
                f"DDDI 0x{self.dddi_id:04X} returned {len(raw)} bytes (expected {total_bytes})"
            )
        out: dict[str, float] = {}
        pos = 0
        for key, sp in specs:
            out[key] = sp.decode(raw[pos : pos + sp.length])
            pos += sp.length
        return out

    def _poll_via_direct_reads(
        self,
        specs: Sequence[tuple[str, UdsDidSpec]],
        *,
        timeout_s: float,
    ) -> dict[str, float]:
        out: dict[str, float] = {}
        did_specs = [(k, sp) for k, sp in specs if sp.did is not None]
        mem_specs = [(k, sp) for k, sp in specs if sp.did is None and sp.ram_address is not None]

        if did_specs and self._multi_did_supported and len(did_specs) > 1:
            try:
                body = self.read_data_by_identifier(
                    [int(sp.did) for _k, sp in did_specs],  # type: ignore[arg-type]
                    timeout_s=timeout_s,
                )
                pos = 0
                matched = 0
                for key, sp in did_specs:
                    if pos + 2 + sp.length > len(body):
                        break
                    resp_did = struct.unpack(">H", body[pos : pos + 2])[0]
                    if resp_did != sp.did:
                        break
                    pos += 2
                    out[key] = sp.decode(body[pos : pos + sp.length])
                    pos += sp.length
                    matched += 1
                if matched == len(did_specs):
                    did_specs = []
                else:
                    self._multi_did_supported = False
            except NegativeResponseError:
                self._multi_did_supported = False

        for key, sp in did_specs:
            if key in out:
                continue
            assert sp.did is not None
            body = self.read_data_by_identifier([sp.did], timeout_s=timeout_s)
            if len(body) < 2 + sp.length or struct.unpack(">H", body[:2])[0] != sp.did:
                raise ProtocolError(f"DID 0x{sp.did:04X} response mismatch: {body.hex(' ')}")
            out[key] = sp.decode(body[2 : 2 + sp.length])

        for key, sp in mem_specs:
            assert sp.ram_address is not None
            raw = self.read_memory_by_address(sp.ram_address, sp.length, timeout_s=timeout_s)
            out[key] = sp.decode(raw)

        return out

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        """Poll selected parameters using DDDI fast-poll (0x2C) or direct 0x22/0x23 reads."""
        with self._lock:
            self.maybe_send_tester_present(timeout_s=min(0.5, timeout_s))
            selected = (
                list(self._selected_keys)
                if self._selected_keys
                else list(self._specs_by_key.keys())[:8]
            )
            specs: list[tuple[str, UdsDidSpec]] = [
                (k, self._specs_by_key[k][0]) for k in selected if k in self._specs_by_key
            ]
            if not specs:
                return ProtocolSample(protocol_id=self.protocol_id, timestamp=self._clock(), values={})

            values: dict[str, float] | None = None
            mode = self.fast_poll_mode

            if (
                values is None
                and mode in ("auto", "dddi")
                and (mode == "dddi" or self._dddi_supported is not False)
                and len(specs) >= 2
            ):
                try:
                    values = self._poll_via_dddi(specs, timeout_s=timeout_s)
                    if values is not None:
                        self._dddi_supported = True
                except NegativeResponseError:
                    if mode == "dddi":
                        raise
                    self._dddi_supported = False

            if values is None:
                values = self._poll_via_direct_reads(specs, timeout_s=timeout_s)

            logparam_values: dict[str, float] = {}
            for key, sp in specs:
                if sp.logparam and key in values:
                    logparam_values[sp.logparam] = values[key]

            return ProtocolSample(
                protocol_id=self.protocol_id,
                timestamp=self._clock(),
                values=values,
                logparam_values=logparam_values,
            )


class UdsProtocol(ProtocolProvider):
    """ProtocolProvider for standard ISO 14229-1 UDS."""

    protocol_id = "uds"
    display_name = "UDS (ISO 14229-1)"
    capabilities = ProtocolCapabilities(
        live_polling=True,
        fast_poll=True,
        read_dtc=True,
        clear_dtc=True,
        read_ecu_info=True,
        read_memory=True,
        active_tests=False,
        work_support=False,
        supported_transports=("can", "iso15765"),
    )

    def create_session(
        self,
        connection: TransportConnection,
        **options: Any,
    ) -> UdsSession:
        return UdsSession(
            connection,
            tx_id=int(options.get("tx_id", UDS_DEFAULT_TX_ID)),
            rx_id=int(options.get("rx_id", UDS_DEFAULT_RX_ID)),
            is_extended_id=bool(options.get("is_extended_id", False)),
            use_hardware_isotp=options.get("use_hardware_isotp"),
            dids=tuple(options.get("dids", ())),
            dddi_id=int(options.get("dddi_id", UDS_DDDI_DEFAULT_ID)),
            fast_poll_mode=str(options.get("fast_poll_mode", "auto")),
            tester_present_interval_s=float(options.get("tester_present_interval_s", 2.0)),
        )
