"""Nissan RE5R05A TCM (Bosch MPC555) K-Line KWP2000 FlashProvider plugin.

Grounded in silicon-verified disassembly of Bosch MPC555 5AT TCM firmware
(``3102062368.dat`` -> ``31000-JK04D``, ``AT_IK2_SC005.ini``, V36 VQ25HR):

- Diagnostics and memory read run exclusively over K-Line (QSMCM SCI,
  DLC3 pin 7, ISO 14230-2/3 KWP2000 physical addressing: TCM ``0x18``,
  tester ``0xF1``, Fast Init at ``10 400`` bps).
- Native ``SID 0x23`` (``ReadMemoryByAddress``, ROM ``0x0104C0``) is enabled in
  the default diagnostic session (``0x81``) with no ``SID 0x27`` SecurityAccess
  required (service table ``0x014570``, ``state_mask=0xFFFF``,
  ``session_mask=0xFFFFFFFF``).
- Bounds checker ``0x0147E8`` allows reading the complete 448 KiB internal
  flash ``[0x000000..0x06FFFF]`` (including the 64 KiB resident Bosch
  bootloader ``[0x000000..0x00FFFF]``) and 26 KiB internal RAM
  ``[0x3F9800..0x3FFFFF]``, up to ``63`` bytes (``0x3F``) per request.
- ``SID 0x10 0x81 <baud_id>`` (ROM ``0x01F684 -> 0x0201D8``) supports switching
  K-Line baud rate inside the default session (``0x01=9600``, ``0x02=19200``,
  ``0x03=38400``, ``0x04=57600``, ``0x05=115200`` bps), with automatic fallback
  to ``10 400`` bps.
- Strictly read-only: write, erase, and recovery remain disabled until the
  resident bootloader ``[0x000000..0x00FFFF]`` is dumped and analyzed.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import struct
import time
from typing import Any, Callable, Mapping

from tools.can_dashboard.flashing.types import (
    FlashAbortedError,
    FlashCapabilities,
    FlashEcuIdentity,
)
from tools.can_dashboard.plugins.api import (
    PLUGIN_API_VERSION,
    FlashResult,
    PluginManifest,
)
from tools.can_dashboard.plugins.host import PluginContext
from tools.can_dashboard.protocols.base import ProtocolError
from tools.can_dashboard.rom.checksums import ChecksumDomainStatus, ChecksumReport
from tools.can_dashboard.transport.base import (
    TransportConfig,
    TransportConnection,
    TransportError,
)

NISSAN_TCM_PLUGIN_ID = "nissan_tcm_flash"
NISSAN_TCM_PROVIDER_ID = "nissan.tcm_mpc555"

MPC555_ROM_SIZE = 0x70000  # 448 KiB (0x000000..0x06FFFF)
MPC555_BOOT_SIZE = 0x10000  # 64 KiB resident Bosch bootloader
MPC555_APP_START = 0x010000
MPC555_CAL_START = 0x060000
MPC555_RAM_START = 0x3F9800
MPC555_RAM_END = 0x400000  # exclusive (26 KiB internal RAM)
MPC555_MAX_READ_CHUNK = 0x3F  # 63 bytes (ROM constant at 0x014540)
MPC555_DEFAULT_READ_CHUNK = 62  # keeps response inside short KWP2000 header (<= 63 B payload)

MPC555_ERASE_BLOCKS: tuple[tuple[int, int], ...] = (
    (0x000000, 0x010000),  # Resident Bosch bootloader (protected)
    (0x010000, 0x060000),  # Application code (320 KiB)
    (0x060000, 0x070000),  # Calibration area (64 KiB)
)

KWP_TCM_TARGET_ADDR = 0x18
KWP_TESTER_SOURCE_ADDR = 0xF1
KWP_INIT_BAUDRATE = 10_400

# KWP2000 service IDs (read-only subset used by this plugin)
KWP_SID_START_SESSION = 0x10
KWP_SID_READ_ECU_ID = 0x1A
KWP_SID_READ_MEM_BY_ADDR = 0x23
KWP_SID_TESTER_PRESENT = 0x3E
KWP_SID_NEGATIVE_RESPONSE = 0x7F
KWP_SID_START_COMM = 0x81
KWP_SID_STOP_COMM = 0x82
KWP_SID_ACCESS_TIMING = 0x83

KWP_SESSION_DEFAULT = 0x81
KWP_NRC_RESPONSE_PENDING = 0x78

# Supported SID 0x10 0x81 <baud_id> rates from ROM 0x0201D8
MPC555_BAUD_IDS: dict[int, int] = {
    9_600: 0x01,
    19_200: 0x02,
    38_400: 0x03,
    57_600: 0x04,
    115_200: 0x05,
}
MPC555_SUPPORTED_READ_BAUDRATES: tuple[int, ...] = (10_400, 38_400, 57_600, 115_200)

# Bosch MPC555 16-byte block descriptors checked by startup verifier 0x010258:
# [8B ASCII tag][4B peer_addr][2B 0xFFFF][2B CRC-16/XMODEM over bytes 0..13]
MPC555_BLOCK_DESCRIPTOR_OFFSETS: tuple[tuple[str, int], ...] = (
    ("code_start", 0x0107DC),
    ("code_end", 0x05FF6C),
    ("cal_start", 0x060080),
    ("cal_end", 0x06FFEC),
)


def crc16_xmodem(data: bytes | bytearray, *, init: int = 0x0000) -> int:
    """Compute non-reflected MSB-first CRC-16/XMODEM (poly ``0x1021``, init ``0x0000``).

    Matches Bosch MPC555 ROM routine ``0x0101AC`` (table at ``0x0105C8``).
    """
    crc = init & 0xFFFF
    for byte in data:
        crc ^= (byte & 0xFF) << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def mpc555_app_sum16(image: bytes | bytearray) -> int:
    """Compute the 16-bit byte sum over ``[0x010000..0x070000)`` (matches ROM ``0x01D604`` and ``.dat`` meta0)."""
    if len(image) < MPC555_ROM_SIZE:
        raise ValueError(f"MPC555 image must be at least {MPC555_ROM_SIZE} bytes, got {len(image)}")
    return sum(image[MPC555_APP_START:MPC555_ROM_SIZE]) & 0xFFFF


def verify_mpc555_image_checksums(image: bytes | bytearray) -> ChecksumReport:
    """Verify Bosch MPC555 startup CRC-16/XMODEM block descriptors on a 448 KiB image."""
    raw = bytes(image)
    if len(raw) != MPC555_ROM_SIZE:
        return ChecksumReport(
            layout_key="bosch_mpc555_re5r05a",
            provider_id="bosch-mpc555",
            domains=(
                ChecksumDomainStatus(
                    key="image_size",
                    kind="size",
                    field=0,
                    stored=len(raw),
                    calculated=MPC555_ROM_SIZE,
                ),
            ),
        )
    domains: list[ChecksumDomainStatus] = []
    for key, offset in MPC555_BLOCK_DESCRIPTOR_OFFSETS:
        body = raw[offset : offset + 14]
        stored = struct.unpack_from(">H", raw, offset + 14)[0]
        calc = crc16_xmodem(body)
        domains.append(
            ChecksumDomainStatus(
                key=key,
                kind="crc16_xmodem",
                field=offset + 14,
                stored=stored,
                calculated=calc,
            )
        )
    return ChecksumReport(
        layout_key="bosch_mpc555_re5r05a",
        provider_id="bosch-mpc555",
        domains=tuple(domains),
    )


def _kwp_checksum(frame_no_cs: bytes) -> int:
    return sum(frame_no_cs) & 0xFF


def encode_kwp2000_frame(
    payload: bytes,
    *,
    target: int = KWP_TCM_TARGET_ADDR,
    source: int = KWP_TESTER_SOURCE_ADDR,
    include_checksum: bool = True,
) -> bytes:
    """Encode one ISO 14230-2 KWP2000 frame with physical addressing header."""
    n = len(payload)
    if n == 0 or n > 255:
        raise ProtocolError(f"KWP2000 payload length must be in 1..255, got {n}")
    if n <= 63:
        header = bytes((0x80 | n, target & 0xFF, source & 0xFF))
    else:
        header = bytes((0x80, target & 0xFF, source & 0xFF, n))
    body = header + bytes(payload)
    if include_checksum:
        return body + bytes((_kwp_checksum(body),))
    return body


def decode_kwp2000_frame(raw: bytes, *, has_checksum: bool) -> bytes:
    """Parse one complete ISO 14230-2 frame and return its service payload.

    When ``has_checksum=False`` (J2534 hardware checksum mode), accepts frames
    stripped of the trailing checksum byte while also tolerating drivers that
    append a valid checksum byte anyway.
    """
    if len(raw) < 2:
        raise ProtocolError(f"KWP2000 frame too short ({len(raw)} B): {raw.hex(' ')}")
    fmt = raw[0]
    fmt_mode = fmt & 0xC0
    if fmt_mode == 0x40:
        raise ProtocolError(f"Unsupported CARB format byte 0x{fmt:02X}")
    idx = 1
    if fmt_mode in (0x80, 0xC0):
        if len(raw) < 4:
            raise ProtocolError(f"Truncated KWP2000 addressed header: {raw.hex(' ')}")
        idx += 2  # target, source
    length = fmt & 0x3F
    if length == 0:
        if idx >= len(raw):
            raise ProtocolError(f"Truncated KWP2000 extended length byte: {raw.hex(' ')}")
        length = raw[idx]
        idx += 1
    if length == 0:
        raise ProtocolError(f"KWP2000 frame declared zero payload length (fmt=0x{fmt:02X})")
    payload_end = idx + length
    if has_checksum:
        if len(raw) != payload_end + 1:
            raise ProtocolError(
                f"KWP2000 length mismatch: expected {payload_end + 1} B, got {len(raw)} B"
            )
        expected_cs = _kwp_checksum(raw[:payload_end])
        if raw[payload_end] != expected_cs:
            raise ProtocolError(
                f"KWP2000 checksum mismatch: got 0x{raw[payload_end]:02X}, expected 0x{expected_cs:02X}"
            )
        return bytes(raw[idx:payload_end])

    if len(raw) == payload_end:
        return bytes(raw[idx:payload_end])
    if len(raw) == payload_end + 1:
        expected_cs = _kwp_checksum(raw[:payload_end])
        if raw[payload_end] == expected_cs:
            return bytes(raw[idx:payload_end])
    raise ProtocolError(
        f"KWP2000 message length mismatch: header declares {length} B payload "
        f"(total {payload_end} B without CS), got {len(raw)} B"
    )


def _extract_ascii_tag(raw: bytes) -> str:
    chars = [chr(b) for b in raw if 0x20 <= b <= 0x7E]
    return "".join(chars).strip()


def _parse_sid1a_text(resp: bytes, subfn: int) -> str:
    """Extract clean ASCII text from a SID 0x1A positive response (0x5A ...)."""
    if len(resp) < 2 or resp[0] != (KWP_SID_READ_ECU_ID + 0x40):
        return ""
    body = resp[1:]
    # Handle both Bosch 0x0260A4 (returns 6 bytes directly after 0x5A) and
    # standard KWP2000 (echoes subfunction byte after 0x5A).
    if len(body) > 2 and body[0] == (subfn & 0xFF):
        body = body[1:]
    return _extract_ascii_tag(body)


@dataclass(frozen=True)
class NissanTcmMpc555Config:
    """Configuration for Nissan RE5R05A Bosch MPC555 K-Line read-only sessions."""

    target_addr: int = KWP_TCM_TARGET_ADDR
    source_addr: int = KWP_TESTER_SOURCE_ADDR
    init_baudrate: int = KWP_INIT_BAUDRATE
    read_baudrate: int = KWP_INIT_BAUDRATE
    read_chunk_size: int = MPC555_DEFAULT_READ_CHUNK
    rom_size: int = MPC555_ROM_SIZE
    tighten_timings: bool = True
    timeout_s: float = 1.5
    max_retries: int = 3
    idle_before_init_s: float = 0.05
    post_baud_delay_s: float = 0.05

    def __post_init__(self) -> None:
        if not (1 <= int(self.read_chunk_size) <= MPC555_MAX_READ_CHUNK):
            raise ValueError(
                f"read_chunk_size must be in 1..{MPC555_MAX_READ_CHUNK}, got {self.read_chunk_size}"
            )
        if int(self.rom_size) <= 0 or int(self.rom_size) > MPC555_ROM_SIZE:
            raise ValueError(
                f"rom_size must be in 1..{MPC555_ROM_SIZE}, got {self.rom_size}"
            )
        if int(self.read_baudrate) != int(self.init_baudrate) and int(self.read_baudrate) not in MPC555_BAUD_IDS:
            raise ValueError(
                f"unsupported MPC555 read_baudrate {self.read_baudrate}; "
                f"expected {self.init_baudrate} or one of {sorted(MPC555_BAUD_IDS)}"
            )


class NissanTcmMpc555Client:
    """Low-level KWP2000 K-Line client for Bosch MPC555 RE5R05A TCM."""

    def __init__(
        self,
        connection: Any,
        config: NissanTcmMpc555Config | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._conn = connection
        self.config = config if config is not None else NissanTcmMpc555Config()
        self._clock = clock
        self._sleep = sleep
        self._active_baud: int = int(self.config.init_baudrate)
        self._comm_started: bool = False

    @property
    def active_baudrate(self) -> int:
        return self._active_baud

    @property
    def _has_hw_checksum(self) -> bool:
        return bool(getattr(self._conn, "has_hardware_checksum", False))

    def _read_exact_stream(self, nbytes: int, *, deadline: float) -> bytes:
        buf = bytearray()
        while len(buf) < nbytes:
            rem = deadline - self._clock()
            if rem <= 0:
                raise ProtocolError(
                    f"K-Line timeout waiting for {nbytes} byte(s) (got {len(buf)})"
                )
            chunk = self._conn.read_bytes(nbytes - len(buf), timeout_s=min(0.25, rem))
            if chunk:
                buf.extend(chunk)
        return bytes(buf)

    def _recv_frame_payload(self, *, timeout_s: float) -> bytes:
        read_msg_fn = getattr(self._conn, "read_kline_message", None)
        if callable(read_msg_fn):
            raw = read_msg_fn(timeout_s=timeout_s)
            if not raw:
                raise ProtocolError(f"K-Line timeout waiting for KWP2000 response ({timeout_s:.2f} s)")
            return decode_kwp2000_frame(bytes(raw), has_checksum=not self._has_hw_checksum)

        # Raw byte-stream K-Line (e.g. SerialKlineConnection / FTDI KKL)
        deadline = self._clock() + max(0.05, float(timeout_s))
        fmt = self._read_exact_stream(1, deadline=deadline)[0]
        fmt_mode = fmt & 0xC0
        if fmt_mode == 0x40:
            raise ProtocolError(f"Unsupported CARB format byte 0x{fmt:02X}")
        header = bytearray((fmt,))
        if fmt_mode in (0x80, 0xC0):
            header.extend(self._read_exact_stream(2, deadline=deadline))
        length = fmt & 0x3F
        if length == 0:
            len_b = self._read_exact_stream(1, deadline=deadline)[0]
            header.append(len_b)
            length = len_b
        if length == 0:
            raise ProtocolError(f"KWP2000 frame declared zero payload length (fmt=0x{fmt:02X})")
        payload = self._read_exact_stream(length, deadline=deadline)
        cs = self._read_exact_stream(1, deadline=deadline)[0]
        expected_cs = _kwp_checksum(bytes(header) + payload)
        if cs != expected_cs:
            raise ProtocolError(
                f"KWP2000 checksum mismatch: got 0x{cs:02X}, expected 0x{expected_cs:02X}"
            )
        return payload

    def request(self, payload: bytes, *, timeout_s: float | None = None) -> bytes:
        """Send one KWP2000 service payload and return the response payload (handling NRC 0x78)."""
        eff_timeout = float(self.config.timeout_s if timeout_s is None else timeout_s)
        frame = encode_kwp2000_frame(
            payload,
            target=self.config.target_addr,
            source=self.config.source_addr,
            include_checksum=not self._has_hw_checksum,
        )
        self._conn.write_bytes(frame)
        req_sid = payload[0]
        for _ in range(8):
            resp = self._recv_frame_payload(timeout_s=eff_timeout)
            if (
                len(resp) >= 3
                and resp[0] == KWP_SID_NEGATIVE_RESPONSE
                and resp[1] == req_sid
                and resp[2] == KWP_NRC_RESPONSE_PENDING
            ):
                continue
            return resp
        raise ProtocolError(f"KWP2000 SID 0x{req_sid:02X} exceeded NRC 0x78 pending limit")

    def start_communication(self) -> tuple[int, int]:
        """Execute ISO 14230 Fast Init + StartCommunication (0x81) at 10 400 bps."""
        set_timings = getattr(self._conn, "set_kline_timings", None)
        if callable(set_timings):
            try:
                set_timings(loopback=0)
            except Exception:
                pass
        set_baud = getattr(self._conn, "set_baudrate", None)
        if callable(set_baud) and self._active_baud != self.config.init_baudrate:
            try:
                set_baud(int(self.config.init_baudrate))
            except Exception:
                pass
        self._active_baud = int(self.config.init_baudrate)

        flush_fn = getattr(self._conn, "flush", None)
        if callable(flush_fn):
            try:
                flush_fn()
            except Exception:
                pass
        if self.config.idle_before_init_s > 0:
            self._sleep(float(self.config.idle_before_init_s))

        start_frame = encode_kwp2000_frame(
            bytes((KWP_SID_START_COMM,)),
            target=self.config.target_addr,
            source=self.config.source_addr,
            include_checksum=not self._has_hw_checksum,
        )
        fast_init_fn = getattr(self._conn, "fast_init", None)
        resp_payload: bytes | None = None
        if callable(fast_init_fn):
            raw_rx = fast_init_fn(start_frame)
            if raw_rx:
                resp_payload = decode_kwp2000_frame(
                    bytes(raw_rx), has_checksum=not self._has_hw_checksum
                )
            else:
                resp_payload = self._recv_frame_payload(timeout_s=self.config.timeout_s)
        else:
            resp_payload = self.request(bytes((KWP_SID_START_COMM,)))

        if not resp_payload or resp_payload[0] != (KWP_SID_START_COMM + 0x40):
            raise ProtocolError(
                f"StartCommunication (0x81) failed: {resp_payload.hex(' ') if resp_payload else 'empty'}"
            )
        kb1 = resp_payload[1] if len(resp_payload) > 1 else 0
        kb2 = resp_payload[2] if len(resp_payload) > 2 else 0
        self._comm_started = True
        return kb1, kb2

    def stop_communication(self) -> None:
        """Send StopCommunication (0x82) and restore initial K-Line baud rate (best-effort)."""
        if self._comm_started:
            try:
                self.request(bytes((KWP_SID_STOP_COMM,)), timeout_s=0.4)
            except Exception:
                pass
            self._comm_started = False
        if self._active_baud != self.config.init_baudrate:
            set_baud = getattr(self._conn, "set_baudrate", None)
            if callable(set_baud):
                try:
                    set_baud(int(self.config.init_baudrate))
                except Exception:
                    pass
            self._active_baud = int(self.config.init_baudrate)

    def tester_present(self) -> bool:
        try:
            resp = self.request(bytes((KWP_SID_TESTER_PRESENT,)), timeout_s=0.8)
            return bool(resp) and resp[0] == (KWP_SID_TESTER_PRESENT + 0x40)
        except Exception:
            return False

    def try_switch_baudrate(self, target_baud: int) -> bool:
        """Attempt SID 0x10 0x81 <baud_id> speed switch with automatic fallback to 10 400 bps."""
        baud = int(target_baud)
        if baud == self._active_baud:
            return True
        baud_id = MPC555_BAUD_IDS.get(baud)
        set_baud = getattr(self._conn, "set_baudrate", None)
        if baud_id is None or not callable(set_baud):
            return False
        try:
            resp = self.request(bytes((KWP_SID_START_SESSION, KWP_SESSION_DEFAULT, baud_id)))
            if not resp or resp[0] != (KWP_SID_START_SESSION + 0x40):
                return False
            if self.config.post_baud_delay_s > 0:
                self._sleep(float(self.config.post_baud_delay_s))
            set_baud(baud)
            self._active_baud = baud
            flush_fn = getattr(self._conn, "flush", None)
            if callable(flush_fn):
                try:
                    flush_fn()
                except Exception:
                    pass
            if self.config.post_baud_delay_s > 0:
                self._sleep(float(self.config.post_baud_delay_s))
            if not self.tester_present():
                raise ProtocolError(f"TesterPresent failed after switching to {baud} bps")
            if self.config.tighten_timings:
                try:
                    # Standard C3P AT_IK2_SC005 timing set (00 C8 02 14 00) – best-effort.
                    self.request(
                        bytes((KWP_SID_ACCESS_TIMING, 0x03, 0x00, 0xC8, 0x02, 0x14, 0x00)),
                        timeout_s=0.6,
                    )
                except Exception:
                    pass
            return True
        except Exception:
            # Fail safely back to 10 400 bps and re-establish communication.
            try:
                set_baud(int(self.config.init_baudrate))
            except Exception:
                pass
            self._active_baud = int(self.config.init_baudrate)
            self._comm_started = False
            if self.config.idle_before_init_s > 0:
                self._sleep(max(0.35, float(self.config.idle_before_init_s)))
            self.start_communication()
            return False

    def read_ecu_id(self, subfn: int) -> bytes | None:
        try:
            resp = self.request(bytes((KWP_SID_READ_ECU_ID, subfn & 0xFF)), timeout_s=0.8)
            if resp and resp[0] == (KWP_SID_READ_ECU_ID + 0x40):
                return resp
        except Exception:
            pass
        return None

    def read_memory(self, address: int, length: int) -> bytes:
        """Read ``1..63`` bytes from 24-bit physical address via native ``SID 0x23``."""
        addr = int(address)
        size = int(length)
        if not (0 <= addr <= 0xFFFFFF):
            raise ProtocolError(f"Address 0x{addr:X} out of 24-bit KWP2000 range")
        if not (1 <= size <= MPC555_MAX_READ_CHUNK):
            raise ProtocolError(
                f"SID 0x23 length must be in 1..{MPC555_MAX_READ_CHUNK}, got {size}"
            )
        req = bytes(
            (
                KWP_SID_READ_MEM_BY_ADDR,
                (addr >> 16) & 0xFF,
                (addr >> 8) & 0xFF,
                addr & 0xFF,
                size & 0xFF,
            )
        )
        resp = self.request(req)
        if not resp:
            raise ProtocolError(f"Empty SID 0x23 response at 0x{addr:06X}")
        if resp[0] == KWP_SID_NEGATIVE_RESPONSE:
            nrc = resp[2] if len(resp) >= 3 else 0
            raise ProtocolError(
                f"SID 0x23 negative response at 0x{addr:06X} (len={size}): NRC 0x{nrc:02X}"
            )
        if resp[0] != (KWP_SID_READ_MEM_BY_ADDR + 0x40):
            raise ProtocolError(
                f"Unexpected SID 0x23 response header 0x{resp[0]:02X} at 0x{addr:06X}"
            )
        data = resp[1:]
        if len(data) != size:
            raise ProtocolError(
                f"SID 0x23 length mismatch at 0x{addr:06X}: expected {size} B, got {len(data)} B"
            )
        return bytes(data)


class NissanTcmMpc555FlashProvider:
    """Read-only ``FlashProvider`` for Nissan RE5R05A Bosch MPC555 TCM over K-Line."""

    provider_id = NISSAN_TCM_PROVIDER_ID
    display_name = "Nissan TCM RE5R05A (Bosch MPC555 K-Line)"
    supported_ecus = (
        "Bosch MPC555 5AT TCM (448 KB)",
        "Nissan RE5R05A (AT_IK2_SC005 / K-Line)",
    )

    def __init__(
        self,
        config: NissanTcmMpc555Config | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config if config is not None else NissanTcmMpc555Config()
        self._clock = clock
        self._sleep = sleep

    @property
    def read_baudrate(self) -> int:
        return int(self.config.read_baudrate)

    def supported_read_baudrates(self) -> tuple[int, ...]:
        return MPC555_SUPPORTED_READ_BAUDRATES

    def set_read_baudrate(self, baudrate: int) -> None:
        baud = int(baudrate)
        if baud != self.config.init_baudrate and baud not in MPC555_BAUD_IDS:
            raise ValueError(
                f"unsupported read_baudrate {baud}; expected {self.config.init_baudrate} or {sorted(MPC555_BAUD_IDS)}"
            )
        self.config = NissanTcmMpc555Config(
            target_addr=self.config.target_addr,
            source_addr=self.config.source_addr,
            init_baudrate=self.config.init_baudrate,
            read_baudrate=baud,
            read_chunk_size=self.config.read_chunk_size,
            rom_size=self.config.rom_size,
            tighten_timings=self.config.tighten_timings,
            timeout_s=self.config.timeout_s,
            max_retries=self.config.max_retries,
            idle_before_init_s=self.config.idle_before_init_s,
            post_baud_delay_s=self.config.post_baud_delay_s,
        )

    def preferred_transport_config(self, transport_id: str, channel: str) -> TransportConfig | None:
        tid = transport_id.strip().lower()
        ch = channel.strip()
        if tid == "j2534":
            return TransportConfig(
                provider_id="j2534",
                channel=ch,
                interface="iso14230",
                protocol="iso14230",
                bitrate=int(self.config.init_baudrate),
                listen_only=False,
            )
        if tid == "serial-kline":
            return TransportConfig(
                provider_id="serial-kline",
                channel=ch,
                interface="kline",
                protocol="kline",
                bitrate=int(self.config.init_baudrate),
                listen_only=False,
            )
        return None

    def capabilities(self) -> FlashCapabilities:
        return FlashCapabilities(
            supports_read=True,
            supports_verify=True,
            supports_write=False,
            supports_block_write=False,
            supports_recovery=False,
            write_hardware_qualified=False,
            read_only_default=True,
            supported_transports=("j2534", "serial-kline"),
            expected_rom_sizes=(int(self.config.rom_size),),
            block_size=MPC555_BOOT_SIZE,
            erase_blocks=MPC555_ERASE_BLOCKS,
            protected_prefix_bytes=MPC555_BOOT_SIZE,
            notes=(
                "Read-only Bosch MPC555 K-Line KWP2000 dumper (Fast Init 0x18/0xF1 -> SID 0x23 "
                "across full 448 KiB flash including 64 KiB resident bootloader)."
            ),
        )

    def read_battery_voltage(self, connection: Any) -> float | None:
        reader = getattr(connection, "read_battery_voltage", None)
        if callable(reader):
            try:
                val = reader()
                return float(val) if val is not None else None
            except Exception:
                return None
        return None

    def verify_image_checksums(self, image: bytes | bytearray) -> ChecksumReport:
        return verify_mpc555_image_checksums(image)

    def identify_ecu(self, connection: Any) -> FlashEcuIdentity:
        client = NissanTcmMpc555Client(
            connection, self.config, clock=self._clock, sleep=self._sleep
        )
        vbat = self.read_battery_voltage(connection)
        extra: dict[str, str] = {}
        sw_id = ""
        cal_suffix = ""
        cal_tag = ""
        try:
            kb1, kb2 = client.start_communication()
            extra["kwp_keybytes"] = f"0x{kb1:02X} 0x{kb2:02X}"

            r80 = client.read_ecu_id(0x80)
            if r80 is not None and len(r80) > 1:
                extra["id_1a80"] = r80[1:].hex().upper()
            r81 = client.read_ecu_id(0x81)
            if r81 is not None:
                sw_id = _parse_sid1a_text(r81, 0x81)
                if sw_id:
                    extra["hw_id"] = sw_id
            r84 = client.read_ecu_id(0x84)
            if r84 is not None:
                cal_suffix = _parse_sid1a_text(r84, 0x84)
                if cal_suffix:
                    extra["cal_id"] = cal_suffix

            # Non-destructive SID 0x23 probes verifying both app and bootloader readability.
            app_hdr = client.read_memory(0x010080, 16)
            app_tag = _extract_ascii_tag(app_hdr[:8])
            if app_tag:
                extra["app_header"] = app_tag

            cal_hdr = client.read_memory(0x060080, 16)
            cal_tag = _extract_ascii_tag(cal_hdr[:8])
            if cal_tag:
                extra["cal_header"] = cal_tag
                if not extra.get("cal_id"):
                    extra["cal_id"] = cal_tag

            boot_sample = client.read_memory(0x000000, 16)
            extra["boot_readable"] = "yes"
            extra["boot_head"] = boot_sample[:8].hex().upper()
        finally:
            client.stop_communication()

        ecu_id = sw_id or cal_tag or "MPC555_TCM"
        rom_id = f"{sw_id}_{cal_suffix}" if (sw_id and cal_suffix) else (sw_id or cal_tag or "MPC555_TCM")
        return FlashEcuIdentity(
            ecu_id=ecu_id,
            rom_id=rom_id,
            mcu="MPC555",
            rom_size=int(self.config.rom_size),
            protocol="kwp2000-kline-mpc555",
            battery_voltage=vbat,
            in_bootloader=False,
            extra=extra,
        )

    def read_rom(
        self,
        connection: Any,
        *,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> bytes:
        total = int(self.config.rom_size)
        chunk_max = int(self.config.read_chunk_size)
        max_retries = max(1, int(self.config.max_retries))
        client = NissanTcmMpc555Client(
            connection, self.config, clock=self._clock, sleep=self._sleep
        )
        out = bytearray()
        if on_progress is not None:
            on_progress(0, total)
        try:
            client.start_communication()
            if self.config.read_baudrate != self.config.init_baudrate:
                client.try_switch_baudrate(self.config.read_baudrate)

            offset = 0
            while offset < total:
                if cancel_check is not None and cancel_check():
                    raise FlashAbortedError("Nissan TCM ROM read cancelled by operator")
                want = min(chunk_max, total - offset)
                chunk: bytes | None = None
                last_exc: Exception | None = None
                for attempt in range(max_retries):
                    if cancel_check is not None and cancel_check():
                        raise FlashAbortedError("Nissan TCM ROM read cancelled by operator")
                    try:
                        chunk = client.read_memory(offset, want)
                        break
                    except (ProtocolError, TransportError) as exc:
                        last_exc = exc
                        flush_fn = getattr(connection, "flush", None)
                        if callable(flush_fn):
                            try:
                                flush_fn()
                            except Exception:
                                pass
                        if attempt + 1 < max_retries:
                            if self.config.idle_before_init_s > 0:
                                self._sleep(float(self.config.idle_before_init_s))
                if chunk is None and client.active_baudrate != self.config.init_baudrate:
                    # Elevated baud lost sync: drop cleanly back to 10 400 bps and retry chunk.
                    client.stop_communication()
                    if self.config.idle_before_init_s > 0:
                        self._sleep(max(0.35, float(self.config.idle_before_init_s)))
                    client.start_communication()
                    chunk = client.read_memory(offset, want)
                if chunk is None:
                    raise ProtocolError(
                        f"Failed to read TCM flash at 0x{offset:06X} after {max_retries} attempt(s): {last_exc}"
                    )
                out.extend(chunk)
                offset += len(chunk)
                if on_progress is not None:
                    on_progress(offset, total)
        finally:
            client.stop_communication()
        return bytes(out)

    def verify_rom(
        self,
        connection: Any,
        expected_image: bytes,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        expected = bytes(expected_image)
        if len(expected) != int(self.config.rom_size):
            return FlashResult(
                ok=False,
                detail=(
                    f"Expected image size {len(expected)} B does not match "
                    f"MPC555 flash size {self.config.rom_size} B"
                ),
            )
        actual = self.read_rom(connection, on_progress=on_progress)
        sha_actual = hashlib.sha256(actual).hexdigest()
        sha_expected = hashlib.sha256(expected).hexdigest()
        if actual == expected:
            return FlashResult(
                ok=True,
                bytes_transferred=len(actual),
                sha256=sha_actual,
                detail=f"Verified {len(actual)} B (SHA-256 {sha_actual[:12]})",
            )
        first_diff = next((i for i, (a, b) in enumerate(zip(actual, expected)) if a != b), 0)
        return FlashResult(
            ok=False,
            bytes_transferred=len(actual),
            sha256=sha_actual,
            detail=(
                f"ROM verification mismatch at 0x{first_diff:06X} "
                f"(ECU {sha_actual[:12]} vs expected {sha_expected[:12]})"
            ),
        )


class NissanTcmFlashPlugin:
    """Built-in plugin registering ``NissanTcmMpc555FlashProvider``."""

    manifest = PluginManifest(
        plugin_id=NISSAN_TCM_PLUGIN_ID,
        name="Nissan TCM RE5R05A Flasher (Bosch MPC555)",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        description=(
            "Read-only K-Line KWP2000 dumper for Nissan RE5R05A Bosch MPC555 5AT TCM "
            "(J2534 ISO 14230 / SM2 Pro and Serial K-Line)."
        ),
        capabilities=("flash",),
        builtin=True,
        source="builtin",
    )

    def __init__(self, config: NissanTcmMpc555Config | None = None) -> None:
        self._config = config

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_flash(NissanTcmMpc555FlashProvider(config=self._config))


# ---------------------------------------------------------------------------
# Silicon-faithful Bosch MPC555 TCM K-Line simulator (for offline tests)
# ---------------------------------------------------------------------------


def build_synthetic_mpc555_rom(
    *,
    sw_id: str = " 62368",
    cal_suffix: str = "RX2501",
    cal_tag: str = "DAC14933",
    boot_magic: bytes = b"\x48\x00\x01\x18",
) -> bytes:
    """Build a valid 448 KiB synthetic Bosch MPC555 TCM ROM image with valid CRC-16 descriptors."""
    rom = bytearray(0xFF for _ in range(MPC555_ROM_SIZE))
    # Resident bootloader sample at 0x000000
    rom[0x000000 : 0x000000 + len(boot_magic)] = boot_magic
    for i in range(len(boot_magic), 0x100):
        rom[i] = (i * 13 + 7) & 0xFF
    # App start header at 0x010080 (CBBB0202)
    rom[0x010080:0x010088] = b"CBBB0202"
    struct.pack_into(">IHH", rom, 0x010088, 0x000107C8, 0xFFFF, 0xC0AF)
    # App code filler
    for i in range(0x010800, 0x012000):
        rom[i] = (i * 5 + 11) & 0xFF
    # SID 0x1A identification fields (0x054E0C / 0x054E6B / 0x054E71)
    rom[0x054E0C:0x054E0E] = b"\x01\x08"
    rom[0x054E6B:0x054E71] = sw_id.encode("ascii")[:6].ljust(6, b" ")
    rom[0x054E71:0x054E77] = cal_suffix.encode("ascii")[:6].ljust(6, b" ")
    # Calibration filler
    for i in range(0x060100, 0x061000):
        rom[i] = (i * 3 + 19) & 0xFF

    # Valid CRC-16/XMODEM block descriptors matching 0x010258
    descriptors = (
        (0x0107DC, b"COBB0202", 0x0005FF6C),
        (0x05FF6C, b"COBB0202", 0x000107DC),
        (0x060080, cal_tag.encode("ascii")[:8].ljust(8, b" "), 0x0006FFEC),
        (0x06FFEC, cal_tag.encode("ascii")[:8].ljust(8, b" "), 0x00060080),
    )
    for offset, tag, peer in descriptors:
        body = tag + struct.pack(">IH", peer, 0xFFFF)
        crc = crc16_xmodem(body)
        rom[offset : offset + 14] = body
        struct.pack_into(">H", rom, offset + 14, crc)
    return bytes(rom)


class BoschMpc555TcmSimulator:
    """In-memory silicon-faithful Bosch MPC555 K-Line KWP2000 TCM responder for testing."""

    def __init__(
        self,
        rom: bytes | bytearray,
        *,
        ram: bytes | bytearray | None = None,
        allow_baud_switch: bool = True,
        fail_read_offsets: Mapping[int, int] | None = None,
    ) -> None:
        if len(rom) != MPC555_ROM_SIZE:
            raise ValueError(f"MPC555 simulator requires {MPC555_ROM_SIZE}-byte ROM, got {len(rom)}")
        self.rom = bytes(rom)
        self.ram = bytes(ram) if ram is not None else bytes(MPC555_RAM_END - MPC555_RAM_START)
        self.allow_baud_switch = bool(allow_baud_switch)
        self.comm_active = False
        self.baudrate = KWP_INIT_BAUDRATE
        self.session = KWP_SESSION_DEFAULT
        self._remaining_failures: dict[int, int] = dict(fail_read_offsets or {})
        self.request_log: list[bytes] = []

    def handle_payload(self, payload: bytes) -> bytes:
        self.request_log.append(bytes(payload))
        if not payload:
            return bytes((KWP_SID_NEGATIVE_RESPONSE, 0x00, 0x12))
        sid = payload[0]

        if sid == KWP_SID_START_COMM:
            self.comm_active = True
            self.session = KWP_SESSION_DEFAULT
            self.baudrate = KWP_INIT_BAUDRATE
            return bytes((0xC1, 0xEA, 0x8F))

        if not self.comm_active:
            return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x22))

        if sid == KWP_SID_STOP_COMM:
            self.comm_active = False
            self.baudrate = KWP_INIT_BAUDRATE
            return bytes((0xC2,))

        if sid == KWP_SID_TESTER_PRESENT:
            return bytes((0x7E,))

        if sid == KWP_SID_ACCESS_TIMING:
            if len(payload) >= 2 and payload[1] == 0x03:
                return bytes((0xC3, 0x03))
            return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))

        if sid == KWP_SID_START_SESSION:
            if len(payload) < 2 or payload[1] not in (0x81, 0x84, 0x85, 0x86, 0x87):
                return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))
            sess = payload[1]
            if len(payload) == 2:
                self.session = sess
                return bytes((0x50, sess))
            if len(payload) == 3:
                baud_id = payload[2]
                rev = {v: k for k, v in MPC555_BAUD_IDS.items()}
                if not self.allow_baud_switch or baud_id not in rev:
                    return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x31))
                self.session = sess
                self.baudrate = rev[baud_id]
                return bytes((0x50, sess, baud_id))
            return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))

        if sid == KWP_SID_READ_ECU_ID:
            if len(payload) < 2:
                return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))
            sub = payload[1]
            if sub == 0x80:
                return bytes((0x5A,)) + self.rom[0x054E0C:0x054E0E]
            if sub == 0x81:
                return bytes((0x5A,)) + self.rom[0x054E6B:0x054E71]
            if sub == 0x84:
                return bytes((0x5A,)) + self.rom[0x054E71:0x054E77]
            return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))

        if sid == KWP_SID_READ_MEM_BY_ADDR:
            if len(payload) != 5:
                return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x12))
            addr = (payload[1] << 16) | (payload[2] << 8) | payload[3]
            size = payload[4]
            if size == 0 or size > MPC555_MAX_READ_CHUNK:
                return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x31))
            if self._remaining_failures.get(addr, 0) > 0:
                self._remaining_failures[addr] -= 1
                return b""  # simulate dropped/timeout frame
            if addr < MPC555_ROM_SIZE and (addr + size) <= MPC555_ROM_SIZE:
                return bytes((0x63,)) + self.rom[addr : addr + size]
            if MPC555_RAM_START <= addr < MPC555_RAM_END and (addr + size) <= MPC555_RAM_END:
                off = addr - MPC555_RAM_START
                return bytes((0x63,)) + self.ram[off : off + size]
            return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x31))

        return bytes((KWP_SID_NEGATIVE_RESPONSE, sid, 0x11))


__all__ = [
    "BoschMpc555TcmSimulator",
    "KWP_INIT_BAUDRATE",
    "KWP_TCM_TARGET_ADDR",
    "KWP_TESTER_SOURCE_ADDR",
    "MPC555_APP_START",
    "MPC555_BAUD_IDS",
    "MPC555_BLOCK_DESCRIPTOR_OFFSETS",
    "MPC555_BOOT_SIZE",
    "MPC555_CAL_START",
    "MPC555_DEFAULT_READ_CHUNK",
    "MPC555_ERASE_BLOCKS",
    "MPC555_MAX_READ_CHUNK",
    "MPC555_RAM_END",
    "MPC555_RAM_START",
    "MPC555_ROM_SIZE",
    "MPC555_SUPPORTED_READ_BAUDRATES",
    "NISSAN_TCM_PLUGIN_ID",
    "NISSAN_TCM_PROVIDER_ID",
    "NissanTcmFlashPlugin",
    "NissanTcmMpc555Client",
    "NissanTcmMpc555Config",
    "NissanTcmMpc555FlashProvider",
    "build_synthetic_mpc555_rom",
    "crc16_xmodem",
    "decode_kwp2000_frame",
    "encode_kwp2000_frame",
    "mpc555_app_sum16",
    "verify_mpc555_image_checksums",
]
