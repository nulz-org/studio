"""Subaru Select Monitor 2 (SSM2) protocol over CAN (ISO-TP) and K-Line (4800 baud).

Implements:
- SSM2 K-Line framing: ``[0x80, dst(0x10), src(0xF0), len, cmd, payload..., checksum]``
  (sum of all preceding bytes mod 256) with single-wire TX echo stripping via
  ``SerialKlineConnection`` or ``J2534Connection``
- SSM2 over CAN framing: raw SSM2 command payload over ISO-TP ``0x7E0`` / ``0x7E8``
  using the shared ``IsoTpRequestClient``
- ``0xAA`` -> ``0xEA`` (CAN) / ``0xBF`` -> ``0xFF`` (K-Line) ECU Init: parses 3-byte
  SSM ID, 5-byte ECU ID (10-hex-char string matching RomRaider ``logger_*.xml``
  ``<ecu id="...">``), and ECU capability bitmap
- ``0xA8`` Read Addresses fast-poll: deduplicates byte addresses across selected
  ``P*`` / ``E*`` / ``S*`` parameters and chunks requests cleanly
- ``0xA0`` Read Block (contiguous RAM/ROM reads)
- ``0xB8`` Write Address (``0x000060 = 0x40`` clear DTCs / reset ECU)
- Stored and temporary DTC reading via ``logger_*.xml`` ``<dtcodes>`` definitions
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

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
)
from nulz.protocols.logger_xml import (
    LoggerEcuParamDef,
    LoggerParamDef,
    LoggerSwitchDef,
    LoggerXmlDefinition,
    decode_logger_raw_bytes,
)
from nulz.protocols.logger_xml_computed import (
    collect_computed_dependencies,
    evaluate_computed_batch,
)
from nulz.transport.base import TransportConnection, TransportError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.protocols.logger_xml_models import LoggerResolvedItem

_PollParamEntry = tuple[
    ProtocolParameter,
    LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef,
    list[int],
]
_PollChunk = tuple[list[int], list[_PollParamEntry]]

SSM_HEADER_BYTE = 0x80
SSM_ECU_DST = 0x10
SSM_TCU_DST = 0x18
SSM_TESTER_SRC = 0xF0

SSM_CMD_READ_BLOCK = 0xA0
SSM_CMD_READ_ADDRS = 0xA8
SSM_CMD_CAN_ECU_INIT = 0xAA
SSM_CMD_WRITE_BLOCK = 0xB0
SSM_CMD_WRITE_ADDR = 0xB8
SSM_CMD_ECU_INIT = 0xBF

SSM_RESP_READ_BLOCK = 0xE0
SSM_RESP_READ_ADDRS = 0xE8
SSM_RESP_CAN_ECU_INIT = 0xEA
SSM_RESP_WRITE_BLOCK = 0xF0
SSM_RESP_WRITE_ADDR = 0xF8
SSM_RESP_ECU_INIT = 0xFF

SSM_CAN_TX_ID = 0x7E0
SSM_CAN_RX_ID = 0x7E8
SSM_CAN_TCU_TX_ID = 0x7E1
SSM_MAX_ADDRS_PER_KLINE_REQ = 48
SSM_MAX_ADDRS_PER_CAN_REQ = 64
SSM_MAX_BLOCK_KLINE = 128
SSM_MAX_BLOCK_CAN = 256
SSM_RESET_ADDR = 0x000060
SSM_RESET_VALUE = 0x40
_DEFAULT_POLL_LOGPARAMS: tuple[str, ...] = tuple(
    f"P{n}" for n in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 17, 18, 200)
)


def encode_ssm_kline_packet(
    payload: bytes,
    *,
    dst: int = SSM_ECU_DST,
    src: int = SSM_TESTER_SRC,
) -> bytes:
    """Wrap an SSM2 command payload in K-Line framing with trailing 8-bit checksum."""
    if not payload or len(payload) > 255:
        raise ProtocolError(f"SSM2 K-Line payload length must be 1..255, got {len(payload)}")
    hdr = bytes([SSM_HEADER_BYTE, int(dst) & 0xFF, int(src) & 0xFF, len(payload)])
    body = hdr + bytes(payload)
    checksum = sum(body) & 0xFF
    return body + bytes([checksum])


def decode_ssm_kline_packet(raw: bytes) -> tuple[int, int, bytes]:
    """Validate and unwrap an SSM2 K-Line packet, returning ``(dst, src, payload)``."""
    if len(raw) < 6:
        raise ProtocolError(f"SSM2 K-Line packet too short ({len(raw)} bytes)")
    if raw[0] != SSM_HEADER_BYTE:
        raise ProtocolError(f"invalid SSM2 header byte 0x{raw[0]:02X} (expected 0x80)")
    dst = raw[1]
    src = raw[2]
    plen = raw[3]
    if plen < 1:
        raise ProtocolError("SSM2 K-Line packet length must be >= 1")
    total = 4 + plen + 1
    if len(raw) != total:
        raise ProtocolError(
            f"SSM2 K-Line packet length mismatch: expected {total} bytes, got {len(raw)}"
        )
    expected_cs = sum(raw[: total - 1]) & 0xFF
    actual_cs = raw[total - 1]
    if actual_cs != expected_cs:
        raise ProtocolError(
            f"SSM2 checksum mismatch: expected 0x{expected_cs:02X}, got 0x{actual_cs:02X}"
        )
    return dst, src, bytes(raw[4 : 4 + plen])


@dataclass(frozen=True)
class SsmInitResponse:
    """Decoded response from SSM2 ECU Init (``0xAA``/``0xEA`` CAN or ``0xBF``/``0xFF`` K-Line)."""

    ssm_id: str
    ecu_id: str
    capability_bytes: bytes
    raw: bytes


def parse_ssm_init_payload(
    payload: bytes,
    *,
    expected_response: int | None = None,
) -> SsmInitResponse:
    """Parse ``<0xEA|0xFF> <3B SSM ID> <5B ECU ID> <capability bytes...>``."""
    valid_resps = (
        (expected_response,)
        if expected_response is not None
        else (SSM_RESP_ECU_INIT, SSM_RESP_CAN_ECU_INIT)
    )
    if len(payload) < 9 or payload[0] not in valid_resps:
        raise ProtocolError(f"unexpected SSM2 ECU Init response: {payload.hex(' ')}")
    ssm_id = payload[1:4].hex().upper()
    ecu_id = payload[4:9].hex().upper()
    cap_bytes = bytes(payload[9:])
    return SsmInitResponse(
        ssm_id=ssm_id,
        ecu_id=ecu_id,
        capability_bytes=cap_bytes,
        raw=bytes(payload),
    )


def _is_can_init_unsupported_nrc(resp: bytes) -> bool:
    if not resp or resp[0] != 0x7F:
        return False
    if len(resp) >= 3:
        return resp[1] == SSM_CMD_CAN_ECU_INIT and resp[2] in (0x11, 0x12)
    return len(resp) == 1


def _validate_ssm_address(address: int) -> int:
    addr = int(address)
    if addr < 0 or addr > 0xFFFFFF:
        raise ProtocolError(f"SSM2 address 0x{addr:X} out of 24-bit range (0x000000..0xFFFFFF)")
    return addr


class SsmSession(ProtocolSession):
    """Active Subaru Select Monitor 2 (SSM2) session over CAN or K-Line."""

    protocol_id = "ssm"
    requires_init_discovery = True

    def __init__(  # noqa: PLR0913
        self,
        connection: TransportConnection,
        *,
        logger_def: LoggerXmlDefinition | None = None,
        transport_mode: str = "auto",
        tx_id: int = SSM_CAN_TX_ID,
        rx_id: int = SSM_CAN_RX_ID,
        kline_dst: int = SSM_ECU_DST,
        kline_src: int = SSM_TESTER_SRC,
        use_hardware_isotp: bool | None = None,
        unit_system: str = "metric",
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(connection)
        self.logger_def = logger_def
        self.tx_id = int(tx_id)
        self.rx_id = int(rx_id)
        self.kline_dst = int(kline_dst) & 0xFF
        self.kline_src = int(kline_src) & 0xFF
        self.unit_system = unit_system
        self._clock = clock
        self._init_info: SsmInitResponse | None = None

        mode = (transport_mode or "auto").strip().lower()
        if mode == "auto":
            iface = (getattr(connection.config, "interface", "") or "").strip().lower()
            proto = (getattr(connection.config, "protocol", "") or "").strip().lower()
            if iface in ("ssm", "kline", "iso9141", "iso14230", "kwp2000") or proto in (
                "ssm",
                "kline",
                "iso9141",
                "iso14230",
            ):
                mode = "kline"
            else:
                mode = "can"
        if mode not in ("can", "kline"):
            raise ValueError(f"unsupported SSM transport_mode: {transport_mode!r}")
        self.transport_mode = mode

        self._isotp: IsoTpRequestClient | None = None
        if self.transport_mode == "can":
            self._isotp = IsoTpRequestClient(
                connection,
                tx_id=int(tx_id),
                rx_id=int(rx_id),
                use_hardware_isotp=use_hardware_isotp,
                pad_byte=0x00,
                clock=clock,
                sleep=sleep,
            )

    @property
    def ecu_id(self) -> str:
        with self._state_lock:
            return self._init_info.ecu_id if self._init_info is not None else ""

    @property
    def init_info(self) -> SsmInitResponse | None:
        with self._state_lock:
            return self._init_info

    @property
    def target_mask(self) -> int:
        """RomRaider logger target bitmask (1=ECU, 2=TCU)."""
        if self.transport_mode == "kline":
            return 2 if self.kline_dst == SSM_TCU_DST else 1
        return 2 if self.tx_id == SSM_CAN_TCU_TX_ID else 1

    def set_logger_def(
        self,
        logger_def: LoggerXmlDefinition | None,
    ) -> tuple[ProtocolParameter, ...]:
        """Thread-safely replace or clear ``logger_def`` and reconcile selected poll keys."""
        with self._lock, self._state_lock:
            self.logger_def = logger_def
            if logger_def is None:
                self._selected_keys = []
                return ()
            avail = self.available_parameters()
            avail_keys = {p.key for p in avail}
            kept = [k for k in self._selected_keys if k in avail_keys]
            if kept:
                self._selected_keys = kept
            elif self._init_info is not None:
                defaults = self.default_poll_keys()
                self._selected_keys = list(defaults) if defaults else [p.key for p in avail[:16]]
            else:
                self._selected_keys = []
            return avail

    def close(self) -> None:
        with self._lock:
            with self._state_lock:
                self._init_info = None
            if self._isotp is not None:
                self._isotp.reset_hw_filters()
            super().close()

    def _require_active_tx(self, action: str) -> None:
        if not self.is_open:
            raise ProtocolError("SSM2 session is closed")
        if getattr(self.connection.config, "listen_only", False):
            raise ProtocolError(f"cannot {action} in listen-only mode")
        if not getattr(self.connection, "is_open", True):
            raise ProtocolError("SSM2 transport connection is not open")

    def _read_kline_response(self, payload: bytes, deadline: float) -> bytes:
        while True:
            rem_t = deadline - self._clock()
            if rem_t <= 0.0:
                raise ProtocolError("SSM2 K-Line response timeout")
            hdr = self.connection.read_bytes(4, timeout_s=rem_t)
            if len(hdr) < 4:
                raise ProtocolError(
                    f"SSM2 K-Line header timeout (got {len(hdr)}/4 bytes: {hdr.hex(' ')})"
                )
            if hdr[0] != SSM_HEADER_BYTE:
                raise ProtocolError(f"SSM2 K-Line invalid header byte 0x{hdr[0]:02X}")
            plen = hdr[3]
            if plen < 1:
                raise ProtocolError("SSM2 K-Line response has zero payload length")
            rem_t = deadline - self._clock()
            if rem_t <= 0.0:
                raise ProtocolError("SSM2 K-Line body timeout")
            rem = self.connection.read_bytes(plen + 1, timeout_s=rem_t)
            if len(rem) < plen + 1:
                raise ProtocolError(
                    f"SSM2 K-Line body timeout (expected {plen + 1} bytes, got {len(rem)})"
                )
            dst, src, resp_payload = decode_ssm_kline_packet(hdr + rem)
            # Skip unstripped TX echo (e.g. J2534 or strip_echo=False) or unrelated bus nodes.
            if dst == self.kline_dst and src == self.kline_src and resp_payload == payload:
                continue
            if dst != self.kline_src or src != self.kline_dst:
                continue
            return resp_payload

    def _exchange(self, payload: bytes, *, timeout_s: float = 1.0) -> bytes:
        with self._lock:
            self._require_active_tx("transmit SSM2 request")
            if self.transport_mode == "can":
                if self._isotp is None:
                    raise ProtocolError("SSM2 ISO-TP client is not initialized")
                return self._isotp.request(payload, timeout_s=timeout_s, handle_nrc78=False)

            pkt = encode_ssm_kline_packet(payload, dst=self.kline_dst, src=self.kline_src)
            try:
                self.connection.flush()
                self.connection.write_bytes(pkt, strip_echo=True)
                # Start response deadline after TX (+ wire echo) completes so slow 4800-baud
                # multi-address packets do not exhaust the receive budget before the ECU replies.
                deadline = self._clock() + max(0.05, float(timeout_s))
                return self._read_kline_response(payload, deadline)
            except TransportError as exc:
                raise ProtocolError(str(exc)) from exc

    def _exchange_init(self, cmd: int, *, timeout_s: float) -> bytes:
        try:
            return self._exchange(bytes([cmd]), timeout_s=timeout_s)
        except ProtocolError as exc:
            if "ssm2" in str(exc).lower():
                raise
            raise ProtocolError(f"SSM2 ECU init failed: {exc}") from exc

    def ecu_init(self, *, timeout_s: float = 1.0) -> SsmInitResponse:
        """Issue SSM2 ECU Init (``0xAA`` on CAN, ``0xBF`` on K-Line) and cache ECU ID & bitmap."""
        with self._lock:
            if self.transport_mode == "can":
                resp = self._exchange_init(SSM_CMD_CAN_ECU_INIT, timeout_s=timeout_s)
                if _is_can_init_unsupported_nrc(resp):
                    try:
                        fallback_resp = self._exchange(
                            bytes([SSM_CMD_ECU_INIT]), timeout_s=timeout_s
                        )
                    except ProtocolError as exc:
                        raise ProtocolError(
                            f"SSM2 CAN ECU Init (0xAA) rejected ({resp.hex(' ')}); "
                            f"0xBF fallback failed: {exc}"
                        ) from exc
                    if fallback_resp and fallback_resp[0] == SSM_RESP_ECU_INIT:
                        info = parse_ssm_init_payload(
                            fallback_resp, expected_response=SSM_RESP_ECU_INIT
                        )
                    else:
                        raise ProtocolError(
                            f"unexpected SSM2 CAN ECU Init response: {resp.hex(' ')} "
                            f"(0xBF fallback returned: {fallback_resp.hex(' ')})"
                        )
                else:
                    info = parse_ssm_init_payload(resp, expected_response=SSM_RESP_CAN_ECU_INIT)
            else:
                resp = self._exchange_init(SSM_CMD_ECU_INIT, timeout_s=timeout_s)
                info = parse_ssm_init_payload(resp, expected_response=SSM_RESP_ECU_INIT)
            with self._state_lock:
                self._init_info = info
            return info

    def read_addresses(
        self,
        addresses: Sequence[int],
        *,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Issue SSM2 ``0xA8`` Read Addresses (chunking automatically if needed)."""
        with self._lock:
            if not addresses:
                return b""
            validated = [_validate_ssm_address(addr) for addr in addresses]
            max_chunk = (
                SSM_MAX_ADDRS_PER_CAN_REQ
                if self.transport_mode == "can"
                else SSM_MAX_ADDRS_PER_KLINE_REQ
            )
            out = bytearray()
            for start in range(0, len(validated), max_chunk):
                chunk = validated[start : start + max_chunk]
                req = bytearray([SSM_CMD_READ_ADDRS, 0x00])
                for addr in chunk:
                    req.extend(addr.to_bytes(3, "big"))
                resp = self._exchange(bytes(req), timeout_s=timeout_s)
                if len(resp) >= 3 and resp[0] == 0x7F:
                    raise NegativeResponseError(resp[1], resp[2])
                if not resp or resp[0] != SSM_RESP_READ_ADDRS:
                    raise ProtocolError(f"unexpected SSM2 0xA8 response: {resp.hex(' ')}")
                data = resp[1:]
                if len(data) < len(chunk):
                    raise ProtocolError(
                        f"SSM2 0xA8 returned {len(data)} bytes for {len(chunk)} addresses"
                    )
                out.extend(data[: len(chunk)])
            return bytes(out)

    def read_block(
        self,
        address: int,
        length: int,
        *,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Issue SSM2 ``0xA0`` Read Block (chunking cleanly to avoid K-Line plen overflow)."""
        with self._lock:
            cur_addr = _validate_ssm_address(address)
            remaining = int(length)
            if remaining < 1:
                raise ProtocolError(f"SSM2 0xA0 length must be >= 1, got {length}")
            if cur_addr + remaining > 0x1000000:
                raise ProtocolError(
                    f"SSM2 0xA0 range 0x{cur_addr:06X}+{remaining} exceeds 24-bit address space"
                )
            max_chunk = SSM_MAX_BLOCK_CAN if self.transport_mode == "can" else SSM_MAX_BLOCK_KLINE
            out = bytearray()
            while remaining > 0:
                chunk_len = min(remaining, max_chunk)
                req = (
                    bytes([SSM_CMD_READ_BLOCK, 0x00])
                    + cur_addr.to_bytes(3, "big")
                    + bytes([(chunk_len - 1) & 0xFF])
                )
                resp = self._exchange(req, timeout_s=timeout_s)
                if not resp or resp[0] != SSM_RESP_READ_BLOCK:
                    raise ProtocolError(f"unexpected SSM2 0xA0 response: {resp.hex(' ')}")
                data = resp[1:]
                if len(data) < chunk_len:
                    raise ProtocolError(f"SSM2 0xA0 returned {len(data)}/{chunk_len} bytes")
                out.extend(data[:chunk_len])
                cur_addr += chunk_len
                remaining -= chunk_len
            return bytes(out)

    def write_address(
        self,
        address: int,
        value: int,
        *,
        timeout_s: float = 1.0,
    ) -> int:
        """Issue SSM2 ``0xB8`` Write Single Address (guarded by listen_only)."""
        with self._lock:
            if not self.is_open:
                raise ProtocolError("SSM2 session is closed")
            if self.connection.config.listen_only:
                raise ProtocolError("cannot write SSM2 address in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("SSM2 transport connection is not open")
            addr = _validate_ssm_address(address)
            val = int(value)
            if val < 0 or val > 0xFF:
                raise ProtocolError(f"SSM2 0xB8 value {val} out of 8-bit range (0..255)")
            req = bytes([SSM_CMD_WRITE_ADDR]) + addr.to_bytes(3, "big") + bytes([val])
            resp = self._exchange(req, timeout_s=timeout_s)
            if len(resp) < 2 or resp[0] != SSM_RESP_WRITE_ADDR:
                raise ProtocolError(f"unexpected SSM2 0xB8 response: {resp.hex(' ')}")
            return resp[1]

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        with self._state_lock:
            logger_def = self.logger_def
            init_info = self._init_info
            ecu_id = self.ecu_id
            unit_system = self.unit_system
            target_mask = self.target_mask
        if logger_def is None:
            return ()
        # RomRaider ecubyteindex is relative to ecuInitBytes (payload[1:] after 0xEA / 0xFF).
        init_bytes = init_info.raw[1:] if init_info is not None else None
        return logger_def.parameters_for_ecu(
            ecu_id=ecu_id or None,
            capability_bytes=init_bytes,
            protocol_prefix="ssm",
            unit_system=unit_system,
            target_mask=target_mask,
            include_computed=True,
        )

    def discover_parameters(self) -> tuple[ProtocolParameter, ...]:
        with self._lock:
            with self._state_lock:
                has_init = self._init_info is not None
            if not has_init:
                self.ecu_init()
            return self.available_parameters()

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        with self._lock:
            if not self.is_open:
                raise ProtocolError("SSM2 session is closed")
            if getattr(self.connection.config, "listen_only", False):
                raise ProtocolError("cannot read SSM2 ECU info in listen-only mode")
            if not getattr(self.connection, "is_open", True):
                raise ProtocolError("SSM2 transport connection is not open")
            info = self._init_info or self.ecu_init(timeout_s=timeout_s)
            return EcuInfo(
                protocol_id=self.protocol_id,
                ecu_id=info.ecu_id,
                extra={
                    "ssm_id": info.ssm_id,
                    "capability_len": str(len(info.capability_bytes)),
                    "transport_mode": self.transport_mode,
                },
            )

    def read_dtcs(self, *, timeout_s: float = 1.0) -> list[DtcEntry]:
        """Read Subaru SSM stored and temporary DTC flags defined in ``logger_*.xml``."""
        with self._lock:
            self._require_active_tx("read SSM2 DTCs")
            if self.logger_def is None or not self.logger_def.dtcodes:
                return []
            unique_addrs: list[int] = []
            addr_index: dict[int, int] = {}
            for dtc in self.logger_def.dtcodes:
                for addr in (dtc.mem_addr, dtc.tmp_addr):
                    if addr is not None and addr not in addr_index:
                        addr_index[addr] = len(unique_addrs)
                        unique_addrs.append(addr)
            if not unique_addrs:
                return []
            raw_vals = self.read_addresses(unique_addrs, timeout_s=timeout_s)
            entries: list[DtcEntry] = []
            for dtc in self.logger_def.dtcodes:
                bit_mask = 1 << (dtc.bit & 7)
                if dtc.mem_addr is not None and (raw_vals[addr_index[dtc.mem_addr]] & bit_mask):
                    entries.append(
                        DtcEntry(
                            code=dtc.dtc_code,
                            raw_code=dtc.mem_addr,
                            status="confirmed",
                            description=dtc.name,
                        )
                    )
                elif dtc.tmp_addr is not None and (raw_vals[addr_index[dtc.tmp_addr]] & bit_mask):
                    entries.append(
                        DtcEntry(
                            code=dtc.dtc_code,
                            raw_code=dtc.tmp_addr,
                            status="pending",
                            description=dtc.name,
                        )
                    )
            return entries

    def clear_dtcs(self, *, timeout_s: float = 1.0) -> bool:
        """Clear SSM2 DTCs / reset learned ECU state via ``0xB8 0x000060 0x40``."""
        with self._lock:
            self.write_address(SSM_RESET_ADDR, SSM_RESET_VALUE, timeout_s=timeout_s)
            return True

    def default_poll_keys(self) -> tuple[str, ...]:
        with self._state_lock:
            if self._init_info is None:
                return ()
        avail = self.available_parameters()
        if not avail:
            return ()
        by_lp = {p.logparam: p.key for p in avail if p.logparam is not None and p.logparam}
        preferred = tuple(by_lp[lp] for lp in _DEFAULT_POLL_LOGPARAMS if lp in by_lp)
        if preferred:
            return preferred
        return tuple(p.key for p in avail[:16])

    def probe_capabilities(self, *, timeout_s: float = 2.0) -> dict[str, str]:
        with self._lock:
            self._require_active_tx("probe SSM2 capabilities")
            info = self._init_info
            if info is None:
                info = self.ecu_init(timeout_s=timeout_s)
            cap_bytes = info.raw[1:] if len(info.raw) > 1 else b""
            avail = self.available_parameters()
            out: dict[str, str] = {
                "SSM ECU ID": info.ecu_id or "--",
                "SSM Transport": self.transport_mode.upper(),
                "Capability Bitmap": (
                    f"{len(cap_bytes)} bytes ({cap_bytes[:16].hex(' ').upper()})"
                    if cap_bytes
                    else "none"
                ),
                "Logger Parameters": (
                    f"{len(avail)} resolved"
                    if self.logger_def is not None
                    else "no logger.xml loaded"
                ),
            }
            return out

    def supported_reset_modes(self) -> tuple[tuple[str, str], ...]:
        return (("learned", "SSM2 Reset Learned Values & Clear DTCs"),)

    def _build_poll_chunks(
        self,
        selected: Sequence[str],
        avail: dict[str, LoggerResolvedItem],
    ) -> list[_PollChunk]:
        max_chunk = (
            SSM_MAX_ADDRS_PER_CAN_REQ
            if self.transport_mode == "can"
            else SSM_MAX_ADDRS_PER_KLINE_REQ
        )
        chunks: list[_PollChunk] = []
        cur_addrs: list[int] = []
        cur_addr_pos: dict[int, int] = {}
        cur_params: list[_PollParamEntry] = []

        for key in selected:
            param, defn = avail[key]
            if param.address is None:
                continue
            p_addrs = [param.address + off for off in range(max(1, param.length))]
            new_needed = sum(1 for a in p_addrs if a not in cur_addr_pos)
            if cur_params and (len(cur_addrs) + new_needed) > max_chunk:
                chunks.append((cur_addrs, cur_params))
                cur_addrs = []
                cur_addr_pos = {}
                cur_params = []
            indices: list[int] = []
            for a in p_addrs:
                if a not in cur_addr_pos:
                    cur_addr_pos[a] = len(cur_addrs)
                    cur_addrs.append(a)
                indices.append(cur_addr_pos[a])
            cur_params.append((param, defn, indices))
        if cur_params:
            chunks.append((cur_addrs, cur_params))
        return chunks

    def _decode_poll_value(
        self,
        param: ProtocolParameter,
        defn: LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef,
        chunk: bytes,
    ) -> float | None:
        try:
            raw_num = decode_logger_raw_bytes(
                chunk,
                storage_type=param.storage_type,
                endian=param.endian,
                bit=param.bit,
            )
            if isinstance(defn, (LoggerParamDef, LoggerEcuParamDef)):
                conv = defn.select_conversion(unit_system=self.unit_system)
                val = conv.evaluate(raw_num)
            else:
                val = raw_num
            val_f = float(val)
        except (ZeroDivisionError, ValueError, OverflowError):
            return None
        return val_f if math.isfinite(val_f) else None

    def _poll_wire_chunks(
        self,
        chunks: Sequence[_PollChunk],
        selected_set: set[str],
        *,
        timeout_s: float,
    ) -> tuple[dict[str, float], dict[str, float], dict[str, bytes]]:
        values: dict[str, float] = {}
        logparam_values: dict[str, float] = {}
        raw_chunks_by_id: dict[str, bytes] = {}
        for chunk_addrs, chunk_params in chunks:
            if self._stop_event.is_set():
                break
            raw_bytes = self.read_addresses(chunk_addrs, timeout_s=timeout_s)
            for param, defn, indices in chunk_params:
                chunk = bytes(raw_bytes[i] for i in indices)
                raw_chunks_by_id[defn.id] = chunk
                if param.key not in selected_set:
                    continue
                val_f = self._decode_poll_value(param, defn, chunk)
                if val_f is None:
                    continue
                values[param.key] = val_f
                if param.logparam is not None and param.logparam:
                    logparam_values[param.logparam] = val_f
        return values, logparam_values, raw_chunks_by_id

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        """Batch-poll selected ``P*``/``E*``/``S*`` parameters via ``0xA8`` chunks."""
        with self._lock:
            if self.logger_def is None:
                return ProtocolSample(
                    protocol_id=self.protocol_id, timestamp=self._clock(), values={}
                )
            init_bytes = self._init_info.raw[1:] if self._init_info is not None else None
            resolved_list = self.logger_def.resolve_parameters_for_ecu(
                ecu_id=self.ecu_id or None,
                capability_bytes=init_bytes,
                protocol_prefix="ssm",
                unit_system=self.unit_system,
                target_mask=self.target_mask,
                include_computed=True,
            )
            avail = {p.key: (p, defn) for p, defn in resolved_list}
            sel_keys = self.selected_parameters()
            selected = (
                [k for k in sel_keys if k in avail]
                if sel_keys
                else [p.key for p, _d in resolved_list[:16]]
            )
            if not selected:
                return ProtocolSample(
                    protocol_id=self.protocol_id, timestamp=self._clock(), values={}
                )
            wire_keys, computed_keys = collect_computed_dependencies(
                selected, resolved_list, unit_system=self.unit_system
            )
            chunks = self._build_poll_chunks(wire_keys, avail) if wire_keys else []
            if not chunks:
                return ProtocolSample(
                    protocol_id=self.protocol_id, timestamp=self._clock(), values={}
                )
            values, logparam_values, raw_chunks_by_id = self._poll_wire_chunks(
                chunks, set(selected), timeout_s=timeout_s
            )
            if computed_keys and not self._stop_event.is_set():
                comp_vals, comp_lps = evaluate_computed_batch(
                    computed_keys,
                    resolved_list,
                    raw_chunks_by_id,
                    decode_logger_raw_bytes,
                    unit_system=self.unit_system,
                )
                values.update(comp_vals)
                logparam_values.update(comp_lps)
            return ProtocolSample(
                protocol_id=self.protocol_id,
                timestamp=self._clock(),
                values=values,
                logparam_values=logparam_values,
            )


class SsmProtocol(ProtocolProvider):
    """ProtocolProvider for Subaru Select Monitor 2 (CAN & K-Line + logger.xml)."""

    protocol_id = "ssm"
    display_name = "Subaru SSM2 (CAN / K-Line + RomRaider logger.xml)"
    capabilities = ProtocolCapabilities(
        live_polling=True,
        fast_poll=True,
        read_dtc=True,
        clear_dtc=True,
        read_ecu_info=True,
        read_memory=True,
        supported_transports=("can", "iso15765", "kline", "ssm"),
    )

    def supported_reset_modes(self) -> tuple[tuple[str, str], ...]:
        return (("learned", "SSM2 Reset Learned Values & Clear DTCs"),)

    def create_session(
        self,
        connection: TransportConnection,
        **options: Any,  # noqa: ANN401
    ) -> SsmSession:
        return SsmSession(
            connection,
            logger_def=options.get("logger_def"),
            transport_mode=str(options.get("transport_mode", "auto")),
            tx_id=int(options.get("tx_id", SSM_CAN_TX_ID)),
            rx_id=int(options.get("rx_id", SSM_CAN_RX_ID)),
            kline_dst=int(options.get("kline_dst", SSM_ECU_DST)),
            kline_src=int(options.get("kline_src", SSM_TESTER_SRC)),
            use_hardware_isotp=options.get("use_hardware_isotp"),
            unit_system=str(options.get("unit_system", "metric")),
        )
