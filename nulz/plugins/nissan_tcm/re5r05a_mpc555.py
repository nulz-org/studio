"""RE5R05A Bosch MPC555 K-Line KWP2000 read-only backend for the Nissan TCM plugin.

Grounded in silicon-verified disassembly of Bosch MPC555 5AT TCM firmware
(``3102062368.dat`` -> ``31000-JK04D``, ``AT_IK2_SC005.ini``, V36 VQ25HR):

- Diagnostics and memory read run exclusively over K-Line (QSMCM SCI, DLC3 pin 7,
  ISO 14230-2/3 KWP2000 physical addressing: TCM ``0x18``, tester ``0xF1``,
  Fast Init at ``10 400`` bps).
- Native ``SID 0x23`` (``ReadMemoryByAddress``, ROM ``0x0104C0``) is enabled in
  the default session ``0x81`` without ``SID 0x27`` SecurityAccess (service
  table ``0x014570``, ``state_mask=0xFFFF``, ``session_mask=0xFFFFFFFF``).
- Bounds checker ``0x0147E8`` permits reading the complete 448 KiB internal
  flash ``[0x000000..0x06FFFF]`` (including the 64 KiB resident Bosch
  bootloader ``[0x000000..0x00FFFF]``) and 26 KiB internal RAM
  ``[0x3F9800..0x3FFFFF]``, up to ``63`` bytes (``0x3F``) per request.
- ``SID 0x10 0x81 <baud_id>`` (ROM ``0x01F684 -> 0x0201D8``) switches K-Line
  baud rate after transmitting the positive response (ROM ``0x01565C``).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import struct
import threading
import time
from typing import Any, Callable

from tools.can_dashboard.flashing.types import (
    FlashCapabilities,
    FlashEcuIdentity,
)
from tools.can_dashboard.plugins.api import FlashResult
from tools.can_dashboard.plugins.nissan_tcm.kwp2000 import (
    KWP_INIT_BAUDRATE,
    KWP_SID_ACCESS_TIMING,
    KWP_SID_NEGATIVE_RESPONSE,
    KWP_SID_READ_ECU_ID,
    KWP_SID_READ_MEM_BY_ADDR,
    Kwp2000KlineClient,
)
from tools.can_dashboard.protocols.base import ProtocolError
from tools.can_dashboard.rom.checksums import ChecksumDomainStatus, ChecksumReport
from tools.can_dashboard.transport.base import TransportConfig, TransportError

NISSAN_TCM_MPC555_PROVIDER_ID = "nissan.tcm.re5r05a_mpc555"

MPC555_ROM_SIZE = 0x70000  # 448 KiB (0x000000..0x06FFFF)
MPC555_BOOT_SIZE = 0x10000  # 64 KiB resident Bosch bootloader
MPC555_APP_START = 0x010000
MPC555_CAL_START = 0x060000
MPC555_RAM_START = 0x3F9800
MPC555_RAM_END = 0x400000  # exclusive (26 KiB internal RAM)
MPC555_MAX_READ_CHUNK = 0x3F  # 63 bytes (ROM constant at 0x014540)
MPC555_DEFAULT_READ_CHUNK = 62  # keeps response inside compact short KWP2000 header

MPC555_ERASE_BLOCKS: tuple[tuple[int, int], ...] = (
    (0x000000, 0x010000),  # Resident Bosch bootloader (protected)
    (0x010000, 0x060000),  # Application code (320 KiB)
    (0x060000, 0x070000),  # Calibration area (64 KiB)
)

KWP_TCM_TARGET_ADDR = 0x18
KWP_TESTER_SOURCE_ADDR = 0xF1
KWP_SESSION_DEFAULT = 0x81

# Supported SID 0x10 0x81 <baud_id> rates from ROM 0x0201D8
MPC555_BAUD_IDS: dict[int, int] = {
    9_600: 0x01,
    19_200: 0x02,
    38_400: 0x03,
    57_600: 0x04,
    115_200: 0x05,
}
MPC555_READ_BAUD_OPTIONS: tuple[tuple[str, int], ...] = (
    ("10 400 bps (default, safest)", 10_400),
    ("38 400 bps (fast, ~4 min)", 38_400),
    ("57 600 bps (faster, ~3 min)", 57_600),
    ("115 200 bps (max, ~2 min)", 115_200),
)

# Standard C3P AT_IK2_SC005 timing set (P2min=0, P2max=5s, P3min=1ms, P3max=5s, P4min=0ms)
_AT_IK2_TIMING_SET_PDU = bytes((KWP_SID_ACCESS_TIMING, 0x03, 0x00, 0xC8, 0x02, 0x14, 0x00))

# Bosch MPC555 16-byte block descriptors verified at startup by 0x010258:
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
    """Compute 16-bit byte sum over ``[0x010000..0x070000)`` (matches ROM ``0x01D604`` and ``.dat`` meta0)."""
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


def _extract_ascii_tag(raw: bytes) -> str:
    return "".join(chr(b) for b in raw if 0x20 <= b <= 0x7E).strip()


def _parse_sid1a_text(resp: bytes, subfn: int) -> str:
    if len(resp) < 2 or resp[0] != (KWP_SID_READ_ECU_ID + 0x40):
        return ""
    body = resp[1:]
    if len(body) > 2 and body[0] == (subfn & 0xFF):
        body = body[1:]
    return _extract_ascii_tag(body)


def _read_memory_chunk(client: Kwp2000KlineClient, address: int, length: int) -> bytes:
    """Read ``1..63`` bytes from 24-bit physical address via native ``SID 0x23``."""
    addr = int(address)
    size = int(length)
    if not (0 <= addr <= 0xFFFFFF):
        raise ProtocolError(f"Address 0x{addr:X} out of 24-bit KWP2000 range")
    if not (1 <= size <= MPC555_MAX_READ_CHUNK):
        raise ProtocolError(f"SID 0x23 length must be in 1..{MPC555_MAX_READ_CHUNK}, got {size}")
    req = bytes(
        (
            KWP_SID_READ_MEM_BY_ADDR,
            (addr >> 16) & 0xFF,
            (addr >> 8) & 0xFF,
            addr & 0xFF,
            size & 0xFF,
        )
    )
    resp = client.request(req)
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


@dataclass(frozen=True)
class NissanTcmMpc555Config:
    """Immutable configuration for RE5R05A Bosch MPC555 K-Line read-only sessions."""

    target_addr: int = KWP_TCM_TARGET_ADDR
    source_addr: int = KWP_TESTER_SOURCE_ADDR
    init_baudrate: int = KWP_INIT_BAUDRATE
    read_baudrate: int = KWP_INIT_BAUDRATE
    read_chunk_size: int = MPC555_DEFAULT_READ_CHUNK
    rom_size: int = MPC555_ROM_SIZE
    tighten_timings: bool = True
    timeout_s: float = 1.5
    max_retries: int = 3
    idle_before_init_s: float = 0.35
    post_baud_delay_s: float = 0.05
    session_timeout_s: float = 5.2

    def __post_init__(self) -> None:
        if not (1 <= int(self.read_chunk_size) <= MPC555_MAX_READ_CHUNK):
            raise ValueError(
                f"read_chunk_size must be in 1..{MPC555_MAX_READ_CHUNK}, got {self.read_chunk_size}"
            )
        if int(self.rom_size) <= 0 or int(self.rom_size) > MPC555_ROM_SIZE:
            raise ValueError(f"rom_size must be in 1..{MPC555_ROM_SIZE}, got {self.rom_size}")
        if (
            int(self.read_baudrate) != int(self.init_baudrate)
            and int(self.read_baudrate) not in MPC555_BAUD_IDS
        ):
            raise ValueError(
                f"unsupported MPC555 read_baudrate {self.read_baudrate}; "
                f"expected {self.init_baudrate} or one of {sorted(MPC555_BAUD_IDS)}"
            )


class NissanTcmMpc555FlashProvider:
    """Read-only ``FlashProvider`` for Nissan RE5R05A Bosch MPC555 TCM over K-Line."""

    provider_id = NISSAN_TCM_MPC555_PROVIDER_ID
    display_name = "Nissan TCM: RE5R05A (Bosch MPC555 K-Line)"
    supported_ecus = (
        "RE5R05A Bosch MPC555 5AT TCM (448 KB)",
        "Nissan AT_IK2_SC005 (K-Line KWP2000)",
    )

    def __init__(
        self,
        config: NissanTcmMpc555Config | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config if config is not None else NissanTcmMpc555Config()
        self._baud_lock = threading.Lock()
        self._read_baudrate = int(self._config.read_baudrate)
        self._clock = clock
        self._sleep = sleep

    @property
    def config(self) -> NissanTcmMpc555Config:
        return self._config

    @property
    def read_baudrate(self) -> int:
        with self._baud_lock:
            return self._read_baudrate

    def read_baud_options(self) -> tuple[tuple[str, int], ...]:
        return MPC555_READ_BAUD_OPTIONS

    def set_read_baudrate(self, baudrate: int) -> None:
        baud = int(baudrate)
        if baud != self._config.init_baudrate and baud not in MPC555_BAUD_IDS:
            raise ValueError(
                f"unsupported read_baudrate {baud}; expected {self._config.init_baudrate} "
                f"or one of {sorted(MPC555_BAUD_IDS)}"
            )
        with self._baud_lock:
            self._read_baudrate = baud

    def preferred_transport_config(self, transport_id: str, channel: str) -> TransportConfig | None:
        tid = transport_id.strip().lower()
        ch = channel.strip()
        if tid == "j2534":
            return TransportConfig(
                provider_id="j2534",
                channel=ch,
                interface="iso14230",
                protocol="iso14230",
                bitrate=int(self._config.init_baudrate),
                listen_only=False,
            )
        if tid == "serial-kline":
            return TransportConfig(
                provider_id="serial-kline",
                channel=ch,
                interface="kline",
                protocol="kline",
                bitrate=int(self._config.init_baudrate),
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
            expected_rom_sizes=(int(self._config.rom_size),),
            block_size=MPC555_BOOT_SIZE,
            erase_blocks=MPC555_ERASE_BLOCKS,
            protected_prefix_bytes=MPC555_BOOT_SIZE,
            notes=(
                "Read-only RE5R05A Bosch MPC555 K-Line KWP2000 dumper "
                "(Fast Init 0x18/0xF1 -> SID 0x23 across full 448 KiB flash including 64 KiB bootloader)."
            ),
        )

    def _make_client(self, connection: Any) -> Kwp2000KlineClient:
        return Kwp2000KlineClient(
            connection,
            target_addr=self._config.target_addr,
            source_addr=self._config.source_addr,
            init_baudrate=self._config.init_baudrate,
            timeout_s=self._config.timeout_s,
            idle_before_init_s=self._config.idle_before_init_s,
            post_baud_delay_s=self._config.post_baud_delay_s,
            session_timeout_s=self._config.session_timeout_s,
            clock=self._clock,
            sleep=self._sleep,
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

    def _query_sid1a(self, client: Kwp2000KlineClient, subfn: int) -> bytes | None:
        try:
            resp = client.request(bytes((KWP_SID_READ_ECU_ID, subfn & 0xFF)), timeout_s=0.8)
            if resp and resp[0] == (KWP_SID_READ_ECU_ID + 0x40):
                return resp
        except Exception:
            pass
        return None

    def identify_ecu(self, connection: Any) -> FlashEcuIdentity:
        client = self._make_client(connection)
        vbat = self.read_battery_voltage(connection)
        extra: dict[str, str] = {}
        summary_parts: list[str] = []
        sw_id = ""
        cal_suffix = ""
        cal_tag = ""
        try:
            kb1, kb2 = client.start_communication()
            extra["kwp_keybytes"] = f"0x{kb1:02X} 0x{kb2:02X}"

            r80 = self._query_sid1a(client, 0x80)
            if r80 is not None and len(r80) > 1:
                extra["id_1a80"] = r80[1:].hex().upper()
            r81 = self._query_sid1a(client, 0x81)
            if r81 is not None:
                sw_id = _parse_sid1a_text(r81, 0x81)
                if sw_id:
                    extra["hw_id"] = sw_id
            r84 = self._query_sid1a(client, 0x84)
            if r84 is not None:
                cal_suffix = _parse_sid1a_text(r84, 0x84)
                if cal_suffix:
                    extra["cal_id"] = cal_suffix

            # Non-destructive SID 0x23 probes: report exact reason rather than aborting
            # Identify if a different TCM platform answers Fast Init without SID 0x23.
            try:
                app_hdr = _read_memory_chunk(client, 0x010080, 16)
                app_tag = _extract_ascii_tag(app_hdr[:8])
                if app_tag:
                    extra["app_header"] = app_tag
                    summary_parts.append(f"app={app_tag}")

                cal_hdr = _read_memory_chunk(client, 0x060080, 16)
                cal_tag = _extract_ascii_tag(cal_hdr[:8])
                if cal_tag:
                    extra["cal_header"] = cal_tag
                    summary_parts.append(f"cal={cal_tag}")
                    if not extra.get("cal_id"):
                        extra["cal_id"] = cal_tag

                boot_sample = _read_memory_chunk(client, 0x000000, 16)
                extra["boot_readable"] = "yes"
                extra["boot_head"] = boot_sample[:8].hex().upper()
                summary_parts.append("boot=readable")
            except (ProtocolError, TransportError) as exc:
                extra["boot_readable"] = f"no ({exc})"
                summary_parts.append(f"SID 0x23 failed: {exc}")
        finally:
            client.stop_communication()

        if summary_parts:
            extra["summary"] = ", ".join(summary_parts)

        ecu_id = sw_id or cal_tag or "MPC555_TCM"
        rom_id = (
            f"{sw_id}_{cal_suffix}"
            if (sw_id and cal_suffix)
            else (sw_id or cal_tag or "MPC555_TCM")
        )
        return FlashEcuIdentity(
            ecu_id=ecu_id,
            rom_id=rom_id,
            mcu="MPC555",
            rom_size=int(self._config.rom_size),
            protocol="kwp2000-kline-mpc555",
            battery_voltage=vbat,
            in_bootloader=False,
            extra=extra,
        )

    def _read_chunk_with_retries(
        self,
        client: Kwp2000KlineClient,
        offset: int,
        want: int,
        *,
        max_retries: int,
    ) -> bytes:
        last_exc: Exception | None = None
        for attempt in range(max_retries):
            try:
                return _read_memory_chunk(client, offset, want)
            except (ProtocolError, TransportError) as exc:
                last_exc = exc
                client.flush()
                if attempt + 1 < max_retries and self._config.post_baud_delay_s > 0:
                    self._sleep(float(self._config.post_baud_delay_s))
        raise ProtocolError(
            f"Failed to read TCM flash at 0x{offset:06X} after {max_retries} attempt(s): {last_exc}"
        )

    def read_rom(
        self,
        connection: Any,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> bytes:
        total = int(self._config.rom_size)
        chunk_max = int(self._config.read_chunk_size)
        max_retries = max(1, int(self._config.max_retries))
        target_baud = self.read_baudrate
        client = self._make_client(connection)
        out = bytearray()
        if on_progress is not None:
            on_progress(0, total)
        try:
            client.start_communication()
            if target_baud != self._config.init_baudrate:
                baud_id = MPC555_BAUD_IDS.get(target_baud)
                if baud_id is not None:
                    client.switch_baudrate(
                        session_id=KWP_SESSION_DEFAULT,
                        baud_id=baud_id,
                        target_baud=target_baud,
                        timing_payload=_AT_IK2_TIMING_SET_PDU if self._config.tighten_timings else None,
                    )
            elif self._config.tighten_timings:
                # Even at 10 400 bps, tighten J2534 P3_MIN/P4_MIN so the adapter does not
                # insert 55 ms idle padding before every SID 0x23 request.
                try:
                    t_resp = client.request(_AT_IK2_TIMING_SET_PDU, timeout_s=0.6)
                    if t_resp and t_resp[0] == (KWP_SID_ACCESS_TIMING + 0x40):
                        client.set_timings(p3_min_ms=5.0, p4_min_ms=1.0)
                except Exception:
                    pass

            offset = 0
            while offset < total:
                want = min(chunk_max, total - offset)
                try:
                    chunk = self._read_chunk_with_retries(
                        client, offset, want, max_retries=max_retries
                    )
                except ProtocolError:
                    if client.active_baudrate == self._config.init_baudrate:
                        raise
                    # Elevated baud lost sync: wait P3max if unacked, re-init at 10 400 bps,
                    # and retry the exact same chunk with full retry budget.
                    client.recover_to_init_baud()
                    chunk = self._read_chunk_with_retries(
                        client, offset, want, max_retries=max_retries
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
        if len(expected) != int(self._config.rom_size):
            return FlashResult(
                ok=False,
                detail=(
                    f"Expected image size {len(expected)} B does not match "
                    f"MPC555 flash size {self._config.rom_size} B"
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


__all__ = [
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
    "MPC555_READ_BAUD_OPTIONS",
    "MPC555_ROM_SIZE",
    "NISSAN_TCM_MPC555_PROVIDER_ID",
    "NissanTcmMpc555Config",
    "NissanTcmMpc555FlashProvider",
    "crc16_xmodem",
    "mpc555_app_sum16",
    "verify_mpc555_image_checksums",
]
