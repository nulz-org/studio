"""Subaru Select Monitor 2 (SSM2) protocol over CAN (ISO-TP) and K-Line (4800 baud).

Implements:
- SSM2 K-Line framing: ``[0x80, dst(0x10), src(0xF0), len, cmd, payload..., checksum]``
  (sum of all preceding bytes mod 256) with single-wire TX echo stripping via
  ``SerialKlineConnection`` or ``J2534Connection``
- SSM2 over CAN framing: raw SSM2 command payload over ISO-TP ``0x7E0`` / ``0x7E8``
  using the shared ``IsoTpRequestClient``
- ``0xBF`` ECU Init: parses 3-byte SSM ID, 5-byte ECU ID (10-hex-char string matching
  RomRaider ``logger_*.xml`` ``<ecu id="...">``), and ECU capability bitmap
- ``0xA8`` Read Addresses fast-poll: deduplicates byte addresses across selected
  ``P*`` / ``E*`` / ``S*`` parameters and chunks requests cleanly
- ``0xA0`` Read Block (contiguous RAM/ROM reads)
- ``0xB8`` Write Address (``0x000060 = 0x40`` clear DTCs / reset ECU)
- Stored and temporary DTC reading via ``logger_*.xml`` ``<dtcodes>`` definitions
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Callable, Sequence

from tools.can_dashboard.protocols.base import (
    DtcEntry,
    EcuInfo,
    IsoTpRequestClient,
    ProtocolCapabilities,
    ProtocolError,
    ProtocolParameter,
    ProtocolProvider,
    ProtocolSample,
    ProtocolSession,
)
from tools.can_dashboard.protocols.logger_xml import (
    LoggerEcuParamDef,
    LoggerParamDef,
    LoggerSwitchDef,
    LoggerXmlDefinition,
    decode_logger_raw_bytes,
)
from tools.can_dashboard.transport.base import TransportConnection, TransportError

SSM_HEADER_BYTE = 0x80
SSM_ECU_DST = 0x10
SSM_TCU_DST = 0x18
SSM_TESTER_SRC = 0xF0

SSM_CMD_READ_BLOCK = 0xA0
SSM_CMD_READ_ADDRS = 0xA8
SSM_CMD_WRITE_BLOCK = 0xB0
SSM_CMD_WRITE_ADDR = 0xB8
SSM_CMD_ECU_INIT = 0xBF

SSM_RESP_READ_BLOCK = 0xE0
SSM_RESP_READ_ADDRS = 0xE8
SSM_RESP_WRITE_BLOCK = 0xF0
SSM_RESP_WRITE_ADDR = 0xF8
SSM_RESP_ECU_INIT = 0xFF

SSM_CAN_TX_ID = 0x7E0
SSM_CAN_RX_ID = 0x7E8
SSM_MAX_ADDRS_PER_KLINE_REQ = 48
SSM_MAX_ADDRS_PER_CAN_REQ = 64
SSM_RESET_ADDR = 0x000060
SSM_RESET_VALUE = 0x40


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
    total = 4 + plen + 1
    if len(raw) < total:
        raise ProtocolError(
            f"truncated SSM2 K-Line packet: expected {total} bytes, got {len(raw)}"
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
    """Decoded response from SSM2 ``0xBF`` ECU Init."""

    ssm_id: str
    ecu_id: str
    capability_bytes: bytes
    raw: bytes


def parse_ssm_init_payload(payload: bytes) -> SsmInitResponse:
    """Parse ``0xFF <3B SSM ID> <5B ECU ID> <capability bytes...>``."""
    if len(payload) < 9 or payload[0] != SSM_RESP_ECU_INIT:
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


class SsmSession(ProtocolSession):
    """Active Subaru Select Monitor 2 (SSM2) session over CAN or K-Line."""

    protocol_id = "ssm"

    def __init__(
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
        return self._init_info.ecu_id if self._init_info is not None else ""

    @property
    def init_info(self) -> SsmInitResponse | None:
        return self._init_info

    def _exchange(self, payload: bytes, *, timeout_s: float = 1.0) -> bytes:
        if self.transport_mode == "can":
            assert self._isotp is not None
            return self._isotp.request(payload, timeout_s=timeout_s, handle_nrc78=False)

        pkt = encode_ssm_kline_packet(payload, dst=self.kline_dst, src=self.kline_src)
        try:
            self.connection.flush()
            self.connection.write_bytes(pkt, strip_echo=True)
            hdr = self.connection.read_bytes(4, timeout_s=timeout_s)
            if len(hdr) < 4:
                raise ProtocolError(
                    f"SSM2 K-Line header timeout (got {len(hdr)}/4 bytes: {hdr.hex(' ')})"
                )
            if hdr[0] != SSM_HEADER_BYTE:
                raise ProtocolError(f"SSM2 K-Line invalid header byte 0x{hdr[0]:02X}")
            plen = hdr[3]
            rem = self.connection.read_bytes(plen + 1, timeout_s=timeout_s)
            if len(rem) < plen + 1:
                raise ProtocolError(
                    f"SSM2 K-Line body timeout (expected {plen + 1} bytes, got {len(rem)})"
                )
            _dst, _src, resp_payload = decode_ssm_kline_packet(hdr + rem)
            return resp_payload
        except TransportError as exc:
            raise ProtocolError(str(exc)) from exc

    def ecu_init(self, *, timeout_s: float = 1.0) -> SsmInitResponse:
        """Issue SSM2 ``0xBF`` ECU Init and cache ECU ID & capability bitmap."""
        resp = self._exchange(bytes([SSM_CMD_ECU_INIT]), timeout_s=timeout_s)
        info = parse_ssm_init_payload(resp)
        self._init_info = info
        return info

    def read_addresses(
        self,
        addresses: Sequence[int],
        *,
        timeout_s: float = 1.0,
    ) -> bytes:
        """Issue SSM2 ``0xA8`` Read Addresses (chunking automatically if needed)."""
        if not addresses:
            return b""
        max_chunk = (
            SSM_MAX_ADDRS_PER_CAN_REQ
            if self.transport_mode == "can"
            else SSM_MAX_ADDRS_PER_KLINE_REQ
        )
        out = bytearray()
        for start in range(0, len(addresses), max_chunk):
            chunk = addresses[start : start + max_chunk]
            req = bytearray([SSM_CMD_READ_ADDRS, 0x00])
            for addr in chunk:
                req.extend((int(addr) & 0xFFFFFF).to_bytes(3, "big"))
            resp = self._exchange(bytes(req), timeout_s=timeout_s)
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
        """Issue SSM2 ``0xA0`` Read Block (1..256 contiguous bytes)."""
        if not (1 <= length <= 256):
            raise ProtocolError(f"SSM2 0xA0 length must be 1..256, got {length}")
        req = (
            bytes([SSM_CMD_READ_BLOCK, 0x00])
            + (int(address) & 0xFFFFFF).to_bytes(3, "big")
            + bytes([(length - 1) & 0xFF])
        )
        resp = self._exchange(req, timeout_s=timeout_s)
        if not resp or resp[0] != SSM_RESP_READ_BLOCK:
            raise ProtocolError(f"unexpected SSM2 0xA0 response: {resp.hex(' ')}")
        data = resp[1:]
        if len(data) < length:
            raise ProtocolError(f"SSM2 0xA0 returned {len(data)}/{length} bytes")
        return bytes(data[:length])

    def write_address(
        self,
        address: int,
        value: int,
        *,
        timeout_s: float = 1.0,
    ) -> int:
        """Issue SSM2 ``0xB8`` Write Single Address (guarded by listen_only)."""
        if self.connection.config.listen_only:
            raise ProtocolError("cannot write SSM2 address in listen-only mode")
        req = (
            bytes([SSM_CMD_WRITE_ADDR])
            + (int(address) & 0xFFFFFF).to_bytes(3, "big")
            + bytes([int(value) & 0xFF])
        )
        resp = self._exchange(req, timeout_s=timeout_s)
        if len(resp) < 2 or resp[0] != SSM_RESP_WRITE_ADDR:
            raise ProtocolError(f"unexpected SSM2 0xB8 response: {resp.hex(' ')}")
        return resp[1]

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        if self.logger_def is None:
            return ()
        return self.logger_def.parameters_for_ecu(
            ecu_id=self.ecu_id or None,
            capability_bytes=(
                self._init_info.capability_bytes if self._init_info is not None else None
            ),
            protocol_prefix="ssm",
            unit_system=self.unit_system,
        )

    def discover_parameters(self) -> tuple[ProtocolParameter, ...]:
        self.ecu_init()
        return self.available_parameters()

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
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
            stored_set = (
                dtc.mem_addr is not None
                and bool(raw_vals[addr_index[dtc.mem_addr]] & bit_mask)
            )
            tmp_set = (
                dtc.tmp_addr is not None
                and bool(raw_vals[addr_index[dtc.tmp_addr]] & bit_mask)
            )
            if stored_set:
                entries.append(
                    DtcEntry(
                        code=dtc.dtc_code,
                        raw_code=dtc.mem_addr or 0,
                        status="confirmed",
                        description=dtc.name,
                    )
                )
            elif tmp_set:
                entries.append(
                    DtcEntry(
                        code=dtc.dtc_code,
                        raw_code=dtc.tmp_addr or 0,
                        status="pending",
                        description=dtc.name,
                    )
                )
        return entries

    def clear_dtcs(self, *, timeout_s: float = 1.0) -> bool:
        """Clear SSM2 DTCs / reset learned ECU state via ``0xB8 0x000060 0x40``."""
        self.write_address(SSM_RESET_ADDR, SSM_RESET_VALUE, timeout_s=timeout_s)
        return True

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        """Batch-poll selected ``P*``/``E*``/``S*`` parameters via deduplicated ``0xA8`` reads."""
        avail = {p.key: p for p in self.available_parameters()}
        selected = (
            [k for k in self._selected_keys if k in avail]
            if self._selected_keys
            else list(avail.keys())[:16]
        )
        if not selected:
            return ProtocolSample(protocol_id=self.protocol_id, timestamp=self._clock(), values={})

        # Collect unique byte addresses across all selected parameters.
        unique_addrs: list[int] = []
        addr_pos: dict[int, int] = {}
        param_slices: list[tuple[ProtocolParameter, list[int]]] = []
        for key in selected:
            param = avail[key]
            if param.address is None:
                continue
            indices: list[int] = []
            for off in range(max(1, param.length)):
                a = param.address + off
                if a not in addr_pos:
                    addr_pos[a] = len(unique_addrs)
                    unique_addrs.append(a)
                indices.append(addr_pos[a])
            param_slices.append((param, indices))

        if not unique_addrs:
            return ProtocolSample(protocol_id=self.protocol_id, timestamp=self._clock(), values={})

        raw_bytes = self.read_addresses(unique_addrs, timeout_s=timeout_s)
        values: dict[str, float] = {}
        logparam_values: dict[str, float] = {}

        for param, indices in param_slices:
            chunk = bytes(raw_bytes[i] for i in indices)
            raw_num = decode_logger_raw_bytes(
                chunk,
                storage_type=param.storage_type,
                endian=param.endian,
                bit=param.bit,
            )
            val = raw_num
            if self.logger_def is not None and param.bit is None:
                defn = self.logger_def.param_by_id(param.param_id)
                if isinstance(defn, (LoggerParamDef, LoggerEcuParamDef)):
                    conv = defn.select_conversion(unit_system=self.unit_system)
                    val = conv.evaluate(raw_num)
                elif isinstance(defn, LoggerSwitchDef):
                    val = raw_num
            values[param.key] = float(val)
            if param.logparam:
                logparam_values[param.logparam] = float(val)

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

    def create_session(
        self,
        connection: TransportConnection,
        **options: Any,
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
