"""ISO 14229-1 UDS and Nissan NCS / KWP2000 diagnostic & fast-poll protocol.

Implements:
- Standard ISO 14229-1 over ISO-TP CAN:
  - 0x10 DiagnosticSessionControl (0x01 default, 0x02 programming, 0x03 extended, 0xC0 Nissan NCS)
  - 0x3E TesterPresent (with automatic periodic keep-alive timer)
  - 0x22 ReadDataByIdentifier (single and batched multi-DID reads with fallback)
  - 0x2C DynamicallyDefineDataIdentifier (0x01 by DID, 0x02 by memory address, 0x03 clear)
  - 0x23 ReadMemoryByAddress (configurable ALFID, default 0x14 = 4-byte addr / 1-byte len)
  - 0x19 ReadDTCInformation (subfunction 0x02 reportDTCByStatusMask)
  - 0x14 ClearDiagnosticInformation (0x14 FF FF FF)
  - Automatic NRC 0x78 (Response Pending) handling via IsoTpRequestClient
- Nissan NCS / KWP2000 profile (``profile="nissan_ncs"``):
  - 0x10 0xC0 vendor diagnostic session
  - 0x21 ReadDataByLocalIdentifier (0x21 0x10 ECU ID, 0x21 0x81 dynamic LID fast-poll)
  - 0xAC DynamicallyDefineLocalIdentifier (AC 81 (83 A3 A2 A1 A0)+, 62-byte limit)
  - 0x22 Nissan DID families (0x11xx..0x16xx)
  - 0x30 InputOutputControlByLocalIdentifier (Active Tests)
  - 0x31 RoutineControl
  - 0x3B WriteDataByLocalIdentifier (Work Support: 0x00 apply, 0x55 store, 0xFF finish)
"""

from __future__ import annotations

from dataclasses import dataclass
import struct
import time
from typing import Any, Callable, Mapping, Sequence

from tools.can_dashboard.protocols.base import (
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
    decode_j2012_dtc,
    decode_uds_dtc,
)
from tools.can_dashboard.transport.base import TransportConnection
from tools.can_dashboard.transport.isotp import IsoTpTimeoutError

UDS_DEFAULT_TX_ID = 0x7E0
UDS_DEFAULT_RX_ID = 0x7E8

UDS_SESSION_DEFAULT = 0x01
UDS_SESSION_PROGRAMMING = 0x02
UDS_SESSION_EXTENDED = 0x03
NISSAN_NCS_SESSION_DEFAULT = 0x81
NISSAN_NCS_SESSION_EXTENDED = 0xC0

UDS_DDDI_DEFAULT_ID = 0xF200
NISSAN_DYNAMIC_LID = 0x81
NISSAN_DYNAMIC_LID_MAX_BYTES = 62
NISSAN_DYNAMIC_TXM_SINGLE = 0x04
NISSAN_DYNAMIC_TXM_CONTINUOUS = 0x06

NISSAN_WORK_SUPPORT_APPLY = 0x00
NISSAN_WORK_SUPPORT_STORE = 0x55
NISSAN_WORK_SUPPORT_FINISH = 0xFF


@dataclass(frozen=True)
class UdsDidSpec:
    """Descriptor for a UDS DID (0x22) or memory-backed parameter (0x2C/0xAC/0x23)."""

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
            val = int.from_bytes(chunk, byteorder="big" if self.endian == "big" else "little", signed=self.signed)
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


# Verified Nissan NCS / VQ HR starter DID catalog (grounded in JK08A service-0x22 inventory & C3P EV_147).
NISSAN_NCS_STANDARD_DIDS: tuple[UdsDidSpec, ...] = (
    UdsDidSpec("rpm", "Engine Speed", "Nissan NCS / Engine", "RPM", 0, did=0x1201, length=2, scale=12.5, logparam="P8"),
    UdsDidSpec("coolant", "Coolant Temperature", "Nissan NCS / Temperatures", "degC", 1, did=0x1101, length=1, scale=1.0, offset=-50.0, logparam="P2"),
    UdsDidSpec("vss", "Vehicle Speed", "Nissan NCS / Vehicle", "km/h", 1, did=0x1102, length=1, scale=2.0, logparam="P9"),
    UdsDidSpec("battery_voltage", "Battery Voltage", "Nissan NCS / Electrical", "V", 2, did=0x1103, length=1, scale=0.08, logparam="P17"),
    UdsDidSpec("iat", "Intake Air Temperature", "Nissan NCS / Temperatures", "degC", 1, did=0x1106, length=1, scale=1.0, offset=-50.0, logparam="P11"),
    UdsDidSpec("ignition_timing", "Ignition Timing", "Nissan NCS / Ignition", "degBTDC", 1, did=0x110A, length=1, decoder=lambda b: 110.0 - float(b[0]), logparam="P10"),
    UdsDidSpec("stft_b1", "STFT Bank 1", "Nissan NCS / Fuel", "%", 1, did=0x1123, length=1, scale=1.0, offset=-100.0, logparam="P3"),
    UdsDidSpec("stft_b2", "STFT Bank 2", "Nissan NCS / Fuel", "%", 1, did=0x1124, length=1, scale=1.0, offset=-100.0, logparam="P5"),
    UdsDidSpec("ltft_b1", "LTFT Bank 1", "Nissan NCS / Fuel", "%", 1, did=0x1125, length=1, scale=1.0, offset=-100.0, logparam="P4"),
    UdsDidSpec("ltft_b2", "LTFT Bank 2", "Nissan NCS / Fuel", "%", 1, did=0x1126, length=1, scale=1.0, offset=-100.0, logparam="P6"),
    UdsDidSpec("exhaust_cvtc_b1", "Exhaust CVTC B1", "Nissan NCS / Valve Timing", "degCA", 1, did=0x1164, length=1, scale=0.5, offset=-64.0),
    UdsDidSpec("exhaust_cvtc_b2", "Exhaust CVTC B2", "Nissan NCS / Valve Timing", "degCA", 1, did=0x1165, length=1, scale=0.5, offset=-64.0),
    UdsDidSpec("exhaust_cvtc_target", "Exhaust CVTC Target", "Nissan NCS / Valve Timing", "degCA", 1, did=0x1166, length=1, scale=0.5, offset=-64.0),
    UdsDidSpec("maf_total", "Mass Air Flow", "Nissan NCS / Airflow", "g/s", 2, did=0x1209, length=2, scale=0.01, logparam="P12"),
    UdsDidSpec("exhaust_vtc_duty_b1", "Exhaust VTC Duty B1", "Nissan NCS / Valve Timing", "%", 1, did=0x122F, length=2, scale=100.0 / 1024.0),
    UdsDidSpec("exhaust_vtc_duty_b2", "Exhaust VTC Duty B2", "Nissan NCS / Valve Timing", "%", 1, did=0x1230, length=2, scale=100.0 / 1024.0),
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


def _decode_kwp_dtc_status_label(status_byte: int) -> str:
    """Decode KWP2000 0x17 / Nissan CAN status byte (0x40 confirmed, 0x80/0x20 pending)."""
    if status_byte & 0x40:
        return "confirmed"
    if status_byte & 0xA0:
        return "pending"
    return "stored"


def _clean_ascii(raw: bytes) -> str:
    return bytes(b for b in raw if 0x20 <= b <= 0x7E).decode("ascii", errors="ignore").strip()


class UdsSession(ProtocolSession):
    """ISO 14229-1 UDS and Nissan NCS / KWP2000 diagnostic & fast-poll session."""

    protocol_id = "uds"

    def __init__(
        self,
        connection: TransportConnection,
        *,
        tx_id: int = UDS_DEFAULT_TX_ID,
        rx_id: int = UDS_DEFAULT_RX_ID,
        is_extended_id: bool = False,
        use_hardware_isotp: bool | None = None,
        profile: str = "uds",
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
        self.profile = (profile or "uds").strip().lower()
        self.protocol_id = "nissan_ncs" if self.profile == "nissan_ncs" else "uds"
        self.dddi_id = int(dddi_id) & 0xFFFF
        self.fast_poll_mode = (fast_poll_mode or "auto").strip().lower()
        self.tester_present_interval_s = max(0.2, float(tester_present_interval_s))
        self._clock = clock
        self._last_tester_present_at: float | None = None
        self._active_session: int = (
            NISSAN_NCS_SESSION_DEFAULT
            if self.profile == "nissan_ncs"
            else UDS_SESSION_DEFAULT
        )
        self._dddi_configured_sig: tuple[tuple[str, int | None, int | None, int], ...] = ()
        self._nissan_lid_configured_sig: tuple[tuple[str, int | None, int | None, int], ...] = ()
        self._dddi_supported: bool | None = None
        self._nissan_lid_supported: bool | None = None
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

        prefix = "ncs" if self.profile == "nissan_ncs" else "uds"
        base_dids: list[UdsDidSpec] = []
        if self.profile == "nissan_ncs" and not dids:
            base_dids.extend(NISSAN_NCS_STANDARD_DIDS)
        else:
            base_dids.extend(dids)
        self._specs_by_key: dict[str, tuple[UdsDidSpec, ProtocolParameter]] = {}
        for spec in base_dids:
            param = spec.to_parameter(prefix=prefix)
            self._specs_by_key[param.key] = (spec, param)

    def close(self) -> None:
        with self._lock:
            self._active_session = (
                NISSAN_NCS_SESSION_DEFAULT
                if self.profile == "nissan_ncs"
                else UDS_SESSION_DEFAULT
            )
            self._last_tester_present_at = None
            self._dddi_configured_sig = ()
            self._nissan_lid_configured_sig = ()
            self._dddi_supported = None
            self._nissan_lid_supported = None
            self._multi_did_supported = True
            self._client.reset_hw_filters()
            super().close()

    def register_parameter(self, spec: UdsDidSpec) -> ProtocolParameter:
        """Register an additional DID or RAM parameter on this session."""
        with self._lock:
            prefix = "ncs" if self.profile == "nissan_ncs" else "uds"
            param = spec.to_parameter(prefix=prefix)
            self._specs_by_key[param.key] = (spec, param)
            self._dddi_configured_sig = ()
            self._nissan_lid_configured_sig = ()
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
        """Send a raw UDS/KWP2000 service request and return the positive response body."""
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
        """Service 0x10 DiagnosticSessionControl (default: 0xC0 for Nissan NCS, 0x03 for UDS)."""
        with self._lock:
            sess = (
                NISSAN_NCS_SESSION_EXTENDED
                if (session_type is None and self.profile == "nissan_ncs")
                else (UDS_SESSION_EXTENDED if session_type is None else int(session_type))
            )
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
            self._nissan_lid_configured_sig = ()
            self._dddi_supported = None
            self._nissan_lid_supported = None
            self._multi_did_supported = True
            return body

    def tester_present(
        self,
        *,
        suppress_response: bool = False,
        timeout_s: float = 0.5,
    ) -> None:
        """Service 0x3E TesterPresent keep-alive (KWP2000 0x01/0x02 for Nissan NCS, UDS 0x00/0x80)."""
        with self._lock:
            if self.profile == "nissan_ncs":
                sub = 0x02 if suppress_response else 0x01
            else:
                sub = 0x80 if suppress_response else 0x00
            if suppress_response:
                self._client.send_only(bytes([0x3E, sub]))
            else:
                self.uds_request(0x3E, bytes([sub]), timeout_s=timeout_s)
            self._last_tester_present_at = self._clock()

    def maybe_send_tester_present(self, *, timeout_s: float = 0.5) -> bool:
        """Send TesterPresent when in a non-default session and interval has elapsed."""
        with self._lock:
            if self._active_session in (UDS_SESSION_DEFAULT, NISSAN_NCS_SESSION_DEFAULT):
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

    def read_data_by_local_identifier(
        self,
        lid: int,
        params: bytes = b"",
        *,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Service 0x21 ReadDataByLocalIdentifier (Nissan NCS / KWP2000)."""
        with self._lock:
            lid_byte = int(lid)
            if not (0 <= lid_byte <= 0xFF):
                raise ProtocolError(f"LID out of range (0..0xFF): {lid}")
            body = self.uds_request(0x21, bytes([lid_byte]) + bytes(params), timeout_s=timeout_s)
            if not body or body[0] != lid_byte:
                raise ProtocolError(
                    f"unexpected 0x21 response for LID 0x{lid_byte:02X}: {body.hex(' ')}"
                )
            return bytes(body[1:])

    def read_memory_by_address(
        self,
        address: int,
        size: int,
        *,
        addr_bytes: int = 4,
        size_bytes: int | None = None,
        use_alfid: bool | None = None,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Service 0x23 ReadMemoryByAddress (ISO 14229-1 ALFID or Nissan NCS CAN 6-byte KWP)."""
        with self._lock:
            eff_alfid = (self.profile != "nissan_ncs") if use_alfid is None else bool(use_alfid)
            eff_size_bytes = (
                (2 if (self.profile == "nissan_ncs" and not eff_alfid) else 1)
                if size_bytes is None
                else int(size_bytes)
            )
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
            if eff_alfid:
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

    def nissan_define_dynamic_lid(
        self,
        addresses: Sequence[int],
        *,
        lid: int = NISSAN_DYNAMIC_LID,
        timeout_s: float = 1.0,
    ) -> None:
        """Nissan NCS K-Line/SCI SID 0xAC DynamicallyDefineLocalIdentifier (AC 81 (83 A3 A2 A1 A0)+)."""
        with self._lock:
            if not addresses:
                raise ProtocolError("nissan_define_dynamic_lid requires at least one byte address")
            if len(addresses) > NISSAN_DYNAMIC_LID_MAX_BYTES:
                raise ProtocolError(
                    f"Nissan dynamic LID supports at most {NISSAN_DYNAMIC_LID_MAX_BYTES} bytes, got {len(addresses)}"
                )
            lid_byte = int(lid)
            if not (0 <= lid_byte <= 0xFF):
                raise ProtocolError(f"LID out of range (0..0xFF): {lid}")
            req = bytearray([lid_byte])
            for addr in addresses:
                a_i = int(addr)
                if not (0 <= a_i <= 0xFFFFFFFF):
                    raise ProtocolError(f"RAM address out of 32-bit range: {addr}")
                req.append(0x83)
                req.extend(struct.pack(">I", a_i))
            self._nissan_lid_configured_sig = ()
            body = self.uds_request(0xAC, bytes(req), timeout_s=timeout_s)
            if not body or body[0] != lid_byte:
                raise ProtocolError(f"unexpected 0xAC response: {body.hex(' ')}")

    def nissan_read_dynamic_lid(
        self,
        *,
        lid: int = NISSAN_DYNAMIC_LID,
        txm: int = NISSAN_DYNAMIC_TXM_SINGLE,
        nrs: int = 1,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Nissan NCS SID 0x21 0x81 <TXM> <NRS> read of active dynamic LID."""
        with self._lock:
            txm_i, nrs_i = int(txm), int(nrs)
            if not (0 <= txm_i <= 0xFF) or not (1 <= nrs_i <= 0xFF):
                raise ProtocolError(f"invalid dynamic LID txm/nrs: txm={txm}, nrs={nrs}")
            return self.read_data_by_local_identifier(
                lid,
                bytes([txm_i, nrs_i]),
                timeout_s=timeout_s,
            )

    def nissan_io_control(
        self,
        lid: int,
        control_option: int,
        state: bytes = b"",
        *,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Nissan NCS SID 0x30 InputOutputControlByLocalIdentifier (Active Test)."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("UDS session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot run Active Test (0x30) in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("UDS transport connection is not open")
            lid_i, opt_i = int(lid), int(control_option)
            if not (0 <= lid_i <= 0xFF) or not (0 <= opt_i <= 0xFF):
                raise ProtocolError(f"0x30 lid/control_option out of range: lid={lid}, opt={control_option}")
            req = bytes([lid_i, opt_i]) + bytes(state)
            return self.uds_request(0x30, req, timeout_s=timeout_s)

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
                raise ProtocolError(f"0x31 subfunction/routine_id out of range: {subfunction}, {routine_id}")
            req = (
                bytes([sub_i])
                + struct.pack(">H", rid_i)
                + bytes(option_record)
            )
            return self.uds_request(0x31, req, timeout_s=timeout_s)

    def nissan_work_support(
        self,
        lid: int,
        value: int = 0,
        control: int = NISSAN_WORK_SUPPORT_APPLY,
        *,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Nissan NCS SID 0x3B WriteDataByLocalIdentifier (Work Support adjustments).

        Per JK08A specification:
        - LID 0x00 queries the 4-byte supported LID bitmap (returns 4 bytes after 7B 00).
        - LID 1..20 sends ``3B LID VALUE CONTROL`` (0x00=apply, 0x55=store, 0xFF=finish).
        """
        with self._lock:
            if not self.is_open:
                raise ProtocolError("UDS session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot access Work Support (0x3B) in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("UDS transport connection is not open")
            lid_byte = int(lid)
            if not (0 <= lid_byte <= 0xFF):
                raise ProtocolError(f"Work Support LID out of range (0..0xFF): {lid}")
            if lid_byte == 0x00:
                body = self.uds_request(0x3B, b"\x00", timeout_s=timeout_s)
                if not body or body[0] != 0x00:
                    raise ProtocolError(f"unexpected 0x3B 0x00 response: {body.hex(' ')}")
                return bytes(body[1:])
            val_byte = int(value)
            ctrl_byte = int(control)
            if not (0 <= val_byte <= 0xFF):
                raise ProtocolError(f"Work Support value out of range (0..0xFF): {value}")
            if ctrl_byte not in (
                NISSAN_WORK_SUPPORT_APPLY,
                NISSAN_WORK_SUPPORT_STORE,
                NISSAN_WORK_SUPPORT_FINISH,
            ):
                raise ProtocolError(
                    f"invalid Work Support control byte 0x{ctrl_byte:X} "
                    "(expected 0x00 apply, 0x55 store, or 0xFF finish)"
                )
            req = bytes([lid_byte, val_byte, ctrl_byte])
            body = self.uds_request(0x3B, req, timeout_s=timeout_s)
            if not body or body[0] != lid_byte:
                raise ProtocolError(f"unexpected 0x3B response for LID 0x{lid_byte:02X}: {body.hex(' ')}")
            return bytes(body[1:])

    def _read_dtcs_kwp2000(
        self,
        *,
        group_of_dtc: int = 0xFF00,
        timeout_s: float = 1.0,
    ) -> list[DtcEntry]:
        """KWP2000 Service 0x17 ReadStatusOfDiagnosticTroubleCodes (Nissan CAN KWP)."""
        grp = int(group_of_dtc)
        if grp < 0 or grp > 0xFFFF:
            raise ProtocolError(f"KWP2000 group_of_dtc 0x{grp:X} out of 16-bit range")
        body = self.uds_request(0x17, grp.to_bytes(2, "big"), timeout_s=timeout_s)
        if not body:
            return []
        declared = body[0]
        records = body[1:]
        available = len(records) // 3
        count = min(declared, available)
        out: list[DtcEntry] = []
        for idx in range(count):
            off = idx * 3
            raw16 = (records[off] << 8) | records[off + 1]
            code = decode_j2012_dtc(raw16)
            if code is None:
                continue
            st = records[off + 2]
            out.append(
                DtcEntry(
                    code=code,
                    raw_code=raw16,
                    status=_decode_kwp_dtc_status_label(st),
                    status_byte=st,
                )
            )
        return out

    def _read_dtcs_uds19(
        self,
        *,
        status_mask: int = 0xFF,
        timeout_s: float = 1.0,
    ) -> list[DtcEntry]:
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

    def read_dtcs(
        self,
        *,
        status_mask: int = 0xFF,
        group_of_dtc: int = 0xFF00,
        timeout_s: float = 1.0,
    ) -> list[DtcEntry]:
        """Read DTCs via KWP2000 0x17 (Nissan NCS, with 0x19 fallback) or UDS 0x19 0x02."""
        with self._lock:
            if self.profile == "nissan_ncs":
                try:
                    return self._read_dtcs_kwp2000(
                        group_of_dtc=group_of_dtc,
                        timeout_s=timeout_s,
                    )
                except NegativeResponseError as exc:
                    if exc.nrc not in (0x11, 0x12):
                        raise
            return self._read_dtcs_uds19(status_mask=status_mask, timeout_s=timeout_s)

    def clear_dtcs(
        self,
        *,
        group_of_dtc: int | None = None,
        group_bytes: int | None = None,
        timeout_s: float = 2.0,
    ) -> bool:
        """Service 0x14 ClearDiagnosticInformation (0xFFFFFF for UDS, 0xFF00 for Nissan NCS CAN KWP)."""
        with self._lock:
            if self.connection.config.listen_only:
                raise ProtocolError("cannot clear UDS DTCs in listen-only mode")
            if group_bytes is None:
                eff_bytes = (
                    2
                    if (
                        self.profile == "nissan_ncs"
                        and (group_of_dtc is None or int(group_of_dtc) <= 0xFFFF)
                    )
                    else 3
                )
            else:
                eff_bytes = int(group_bytes)
            if eff_bytes not in (2, 3):
                raise ProtocolError(f"group_bytes must be 2 or 3, got {eff_bytes}")
            eff_group = (
                (0xFF00 if eff_bytes == 2 else 0xFFFFFF)
                if group_of_dtc is None
                else int(group_of_dtc)
            )
            if not self.is_open:
                raise ProtocolError("UDS session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot clear UDS DTCs in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("UDS transport connection is not open")
            if eff_group < 0 or eff_group >= (1 << (8 * eff_bytes)):
                raise ProtocolError(f"group_of_dtc 0x{eff_group:X} out of range for {eff_bytes} bytes")
            req = eff_group.to_bytes(eff_bytes, "big")
            self.uds_request(0x14, req, timeout_s=timeout_s)
            return True

    def _invalidate_session_cache(self) -> None:
        self._active_session = (
            NISSAN_NCS_SESSION_DEFAULT
            if self.profile == "nissan_ncs"
            else UDS_SESSION_DEFAULT
        )
        self._dddi_configured_sig = ()
        self._nissan_lid_configured_sig = ()
        self._last_tester_present_at = None
        self._dddi_supported = None
        self._nissan_lid_supported = None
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
            if self.profile == "nissan_ncs":
                if body and body[0] != rt:
                    raise ProtocolError(
                        f"unexpected UDS ECUReset response subfunction 0x{body[0]:02X} (expected 0x{rt:02X})"
                    )
            else:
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
        """Read DTC snapshot / freeze frame (KWP2000 0x12 for Nissan NCS, UDS 0x19 0x04 otherwise)."""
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
            if self.profile == "nissan_ncs":
                # KWP2000 0x12 ReadFreezeFrameData: [frame_num, 0x00 (requestAllData)]
                kwp_frame = 0x00 if rec == 0xFF else rec
                try:
                    return self.uds_request(0x12, bytes([kwp_frame, 0x00]), timeout_s=timeout_s)
                except NegativeResponseError as exc:
                    if exc.nrc not in (0x11, 0x12):
                        raise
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
        """Query UDS 0xF1xx identification DIDs and (for Nissan NCS) 0x21 0x10 ECU ID."""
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

            if self.profile == "nissan_ncs":
                try:
                    raw_id = self.read_data_by_local_identifier(0x10, timeout_s=timeout_s)
                    saw_ecu_reply = True
                    txt = _clean_ascii(raw_id)
                    part_number = txt or raw_id.hex().upper()
                    ecu_id = part_number
                except NegativeResponseError:
                    saw_ecu_reply = True
                except ProtocolError as exc:
                    if (
                        getattr(self.connection.config, "listen_only", False)
                        or not getattr(self.connection, "is_open", True)
                        or not isinstance(exc.__cause__, IsoTpTimeoutError)
                    ):
                        raise
                    if first_timeout is None:
                        first_timeout = exc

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

    def _poll_via_nissan_dynamic_lid(
        self,
        specs: Sequence[tuple[str, UdsDidSpec]],
        *,
        timeout_s: float,
    ) -> dict[str, float] | None:
        if not all(sp.ram_address is not None for _k, sp in specs):
            return None
        total_bytes = sum(sp.length for _k, sp in specs)
        if total_bytes <= 0 or total_bytes > NISSAN_DYNAMIC_LID_MAX_BYTES:
            return None
        spec_sig = tuple((k, sp.did, sp.ram_address, sp.length) for k, sp in specs)
        def _configure() -> None:
            addrs: list[int] = []
            for _k, sp in specs:
                assert sp.ram_address is not None
                for off in range(sp.length):
                    addrs.append(sp.ram_address + off)
            self.nissan_define_dynamic_lid(addrs, timeout_s=timeout_s)
            self._nissan_lid_configured_sig = spec_sig

        was_cached = self._nissan_lid_configured_sig == spec_sig
        if not was_cached:
            _configure()
        try:
            raw = self.nissan_read_dynamic_lid(
                txm=NISSAN_DYNAMIC_TXM_SINGLE,
                nrs=1,
                timeout_s=timeout_s,
            )
        except NegativeResponseError:
            if not was_cached:
                raise
            # ECU may have reset / timed out S3; reconfigure dynamic LID once.
            self._nissan_lid_configured_sig = ()
            _configure()
            raw = self.nissan_read_dynamic_lid(
                txm=NISSAN_DYNAMIC_TXM_SINGLE,
                nrs=1,
                timeout_s=timeout_s,
            )
        if len(raw) < total_bytes:
            raise ProtocolError(
                f"Nissan dynamic LID returned {len(raw)} bytes (expected {total_bytes})"
            )
        out: dict[str, float] = {}
        pos = 0
        for key, sp in specs:
            out[key] = sp.decode(raw[pos : pos + sp.length])
            pos += sp.length
        return out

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
        """Poll selected parameters using fast-poll (0x2C / 0xAC+0x21) or direct 0x22/0x23."""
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
                and mode in ("auto", "nissan_lid")
                and self.profile == "nissan_ncs"
                and (mode == "nissan_lid" or self._nissan_lid_supported is not False)
                and all(sp.ram_address is not None for _k, sp in specs)
            ):
                try:
                    values = self._poll_via_nissan_dynamic_lid(specs, timeout_s=timeout_s)
                    if values is not None:
                        self._nissan_lid_supported = True
                except NegativeResponseError:
                    if mode == "nissan_lid":
                        raise
                    self._nissan_lid_supported = False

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
    """ProtocolProvider for ISO 14229-1 UDS and Nissan NCS / KWP2000."""

    protocol_id = "uds"
    display_name = "UDS (ISO 14229-1) / Nissan NCS"
    capabilities = ProtocolCapabilities(
        live_polling=True,
        fast_poll=True,
        read_dtc=True,
        clear_dtc=True,
        read_ecu_info=True,
        read_memory=True,
        active_tests=True,
        work_support=True,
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
            profile=str(options.get("profile", "uds")),
            dids=tuple(options.get("dids", ())),
            dddi_id=int(options.get("dddi_id", UDS_DDDI_DEFAULT_ID)),
            fast_poll_mode=str(options.get("fast_poll_mode", "auto")),
            tester_present_interval_s=float(options.get("tester_present_interval_s", 2.0)),
        )


class NissanNcsProtocol(UdsProtocol):
    """Convenience ProtocolProvider pre-configured for Nissan NCS / KWP2000."""

    protocol_id = "nissan_ncs"
    display_name = "Nissan NCS / KWP2000 (0x10 0xC0 / 0x22 / 0x21 / 0xAC)"

    def create_session(
        self,
        connection: TransportConnection,
        **options: Any,
    ) -> UdsSession:
        opts = dict(options)
        opts.setdefault("profile", "nissan_ncs")
        return super().create_session(connection, **opts)
