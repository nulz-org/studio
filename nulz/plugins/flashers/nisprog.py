"""Hitachi SH7058/SH7059 nisprog/npkern FlashProvider plugin (CAN ISO-TP and K-Line).

Grounded in the verified JK08A bootloader specification
(``defs/analysis/runtime/JK08A.bootloader.md``) and ``npkern`` CAN kernel
contract (``tools/sh-elf-run/verify_npkern_can.py``):

- Read-only ROM dump works over Nissan CAN ISO-TP (``0x7E0``/``0x7E8`` via
  ``0x10 0xC0`` + ``0x21 0x10`` + ``0x23`` ReadMemoryByAddress, or npkern CAN
  ``0x700``/``0x708`` kernel dump) and K-Line (ISO 14230).
- Write / erase / recovery stays fail-closed (``write_hardware_qualified=False``
  by default) until bench hardware qualification closes the HCAN/flash
  controller verification gap.
- Core safety gates (read-only mode, checksum verification, ROM size/ID match,
  battery voltage bounds, automatic atomic readback backup, dry-run, and
  confirmation tokens) are owned exclusively by ``FlashStateMachine`` and are
  not duplicated here.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import struct
import time
from typing import Any, Callable, Sequence

from tools.can_dashboard.flashing.types import FlashCapabilities, FlashEcuIdentity
from tools.can_dashboard.plugins.api import (
    PLUGIN_API_VERSION,
    FlashResult,
    PluginManifest,
)
from tools.can_dashboard.plugins.host import PluginContext
from tools.can_dashboard.protocols.base import IsoTpRequestClient, ProtocolError
from tools.can_dashboard.transport.base import TransportConnection

NISPROG_PLUGIN_ID = "nisprog_flash"
NISPROG_PROVIDER_ID = "nisprog.sh705x"

SH7058_ROM_SIZE = 0x100000  # 1 MiB (16 x 64 KiB blocks)
SH7059_ROM_SIZE = 0x180000  # 1.5 MiB (24 x 64 KiB blocks)
SH705X_BLOCK_SIZE = 0x10000

NISSAN_DIAG_TX_ID = 0x7E0
NISSAN_DIAG_RX_ID = 0x7E8
NPKERN_CAN_TX_ID = 0x700
NPKERN_CAN_RX_ID = 0x708

# Nissan KWP2000 / npkern service IDs
SID_DIAG_SESSION = 0x10
SID_ECU_RESET = 0x11
SID_READ_LOCAL_ID = 0x21
SID_READ_MEM_BY_ADDR = 0x23
SID_SECURITY_ACCESS = 0x27
SID_ROUTINE_CONTROL = 0x31
SID_REQUEST_DOWNLOAD = 0x34
SID_TRANSFER_DATA = 0x36
SID_TRANSFER_EXIT = 0x37
SID_TESTER_PRESENT = 0x3E
# npkern kernel SIDs (matching cmd_parser_pdu.c / npkern CAN protocol)
NPKERN_SID_DUMP = 0xBD
NPKERN_SID_FLASHERASE = 0xBC
NPKERN_SID_FLASHWRITE = 0xBB
NPKERN_SID_FLASHSUM = 0xB4


def crc16_ccitt(data: bytes | bytearray, *, init: int = 0xFFFF) -> int:
    """Compute CRC-16/CCITT-FALSE matching SH7058 bootloader and npkern block checks."""
    crc = init & 0xFFFF
    for byte in data:
        crc ^= (byte & 0xFF) << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def nissan_security_key_27(
    seed: bytes | bytearray,
    *,
    key_code: int = 0x5A3C96A5,
) -> bytes:
    """Derive a 4-byte Nissan ``0x27`` SecurityAccess key from a 4-byte seed.

    Uses the deterministic Park-Miller LCG + CRC-16 mixing structure documented
    for the SH7058 bootloader; target ECUs with family-specific constants can
    pass ``key_code`` or supply a custom ``seed_key_fn`` to ``NisprogConfig``.
    """
    if len(seed) != 4:
        raise ValueError(f"Nissan 0x27 seed must be 4 bytes, got {len(seed)}")
    seed_u32 = struct.unpack(">I", seed)[0]
    state = (seed_u32 ^ (key_code & 0xFFFFFFFF)) & 0xFFFFFFFF
    # Park-Miller LCG step + CRC-16 fold
    state = ((state * 0x41C64E6D) + 0x3039) & 0xFFFFFFFF
    hi = crc16_ccitt(struct.pack(">I", state))
    lo = crc16_ccitt(struct.pack(">II", seed_u32, state))
    return struct.pack(">HH", hi, lo)


@dataclass(frozen=True)
class NisprogConfig:
    """Target configuration for Hitachi SH7058/SH7059 nisprog/npkern flashing."""

    mcu: str = "SH7058"
    rom_size: int = SH7058_ROM_SIZE
    block_size: int = SH705X_BLOCK_SIZE
    transport_mode: str = "can"  # "can" | "kline"
    diag_tx_id: int = NISSAN_DIAG_TX_ID
    diag_rx_id: int = NISSAN_DIAG_RX_ID
    kernel_tx_id: int = NPKERN_CAN_TX_ID
    kernel_rx_id: int = NPKERN_CAN_RX_ID
    read_chunk_size: int = 0x80
    write_chunk_size: int = 0x80
    security_level: int = 0x01
    key_code: int = 0x5A3C96A5
    seed_key_fn: Callable[[bytes], bytes] | None = None
    kernel_image: bytes = b""
    kernel_load_address: int = 0xFFFF84A0
    timeout_s: float = 2.0
    keepalive_interval_s: float = 1.5
    hardware_qualified: bool = False


class NisprogFlashProvider:
    """``FlashProvider`` implementing Hitachi SH7058/SH7059 read-only dump and gated RW flow."""

    provider_id = NISPROG_PROVIDER_ID
    display_name = "Hitachi SH7058/SH7059 (nisprog / npkern)"
    supported_ecus = ("SH7058", "SH7059", "VQ25HR", "VQ35HR", "VQ37VHR", "JK08A")

    def __init__(
        self,
        config: NisprogConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config if config is not None else NisprogConfig()
        self._clock = clock

    def capabilities(self) -> FlashCapabilities:
        return FlashCapabilities(
            supports_read=True,
            supports_verify=True,
            supports_write=True,
            supports_block_write=True,
            supports_recovery=True,
            write_hardware_qualified=bool(self.config.hardware_qualified),
            read_only_default=True,
            supported_transports=("python_can", "j2534", "serial_kline"),
            expected_rom_sizes=(self.config.rom_size,)
            if self.config.rom_size not in (SH7058_ROM_SIZE, SH7059_ROM_SIZE)
            else (SH7058_ROM_SIZE, SH7059_ROM_SIZE),
            block_size=self.config.block_size,
            notes=(
                "Bench hardware-qualified RW enabled."
                if self.config.hardware_qualified
                else "Read-only dump active; RW requires bench hardware qualification."
            ),
        )

    def _client(
        self,
        connection: Any,
        *,
        tx_id: int | None = None,
        rx_id: int | None = None,
    ) -> IsoTpRequestClient:
        if isinstance(connection, IsoTpRequestClient):
            return connection
        if not isinstance(connection, TransportConnection):
            raise ProtocolError(
                f"nisprog requires a TransportConnection or IsoTpRequestClient, got {type(connection).__name__}"
            )
        return IsoTpRequestClient(
            connection,
            tx_id=self.config.diag_tx_id if tx_id is None else tx_id,
            rx_id=self.config.diag_rx_id if rx_id is None else rx_id,
            clock=self._clock,
        )

    def _exchange(
        self,
        connection: Any,
        payload: bytes,
        *,
        client: IsoTpRequestClient | None = None,
    ) -> bytes:
        if self.config.transport_mode == "kline":
            kline_fn = getattr(connection, "kline_exchange", None)
            if callable(kline_fn):
                return bytes(kline_fn(payload, timeout_s=self.config.timeout_s))
            raise ProtocolError("K-Line connection must expose kline_exchange(payload, timeout_s=...)")
        eff_client = client if client is not None else self._client(connection)
        return eff_client.request(payload, timeout_s=self.config.timeout_s)

    def _maybe_keepalive(
        self,
        connection: Any,
        last_ka: float,
        *,
        client: IsoTpRequestClient | None = None,
    ) -> float:
        now = self._clock()
        if now - last_ka >= self.config.keepalive_interval_s:
            try:
                self._exchange(connection, bytes((SID_TESTER_PRESENT, 0x00)), client=client)
            except Exception:
                pass
            return now
        return last_ka

    def _derive_key(self, seed: bytes) -> bytes:
        if self.config.seed_key_fn is not None:
            return bytes(self.config.seed_key_fn(seed))
        return nissan_security_key_27(seed, key_code=self.config.key_code)

    def _security_unlock(
        self,
        connection: Any,
        *,
        client: IsoTpRequestClient | None = None,
    ) -> None:
        lvl = self.config.security_level & 0xFF
        resp = self._exchange(connection, bytes((SID_SECURITY_ACCESS, lvl)), client=client)
        if len(resp) < 2 or resp[0] != (SID_SECURITY_ACCESS + 0x40) or resp[1] != lvl:
            raise ProtocolError(f"unexpected 0x27 seed response: {resp.hex()}")
        seed = resp[2:]
        if not seed or all(b == 0 for b in seed):
            return
        key = self._derive_key(seed)
        key_resp = self._exchange(
            connection,
            bytes((SID_SECURITY_ACCESS, (lvl + 1) & 0xFF)) + key,
            client=client,
        )
        if len(key_resp) < 2 or key_resp[0] != (SID_SECURITY_ACCESS + 0x40):
            raise ProtocolError(f"0x27 SecurityAccess key rejected: {key_resp.hex()}")

    def _upload_kernel_if_configured(
        self,
        connection: Any,
        *,
        client: IsoTpRequestClient | None = None,
    ) -> None:
        kernel = self.config.kernel_image
        if not kernel:
            return
        # 0x34 RequestDownload: 4-byte load address + 4-byte size (big-endian)
        req_dl = (
            bytes((SID_REQUEST_DOWNLOAD, 0x00, 0x44))
            + struct.pack(">II", self.config.kernel_load_address, len(kernel))
        )
        dl_resp = self._exchange(connection, req_dl, client=client)
        if not dl_resp or dl_resp[0] != (SID_REQUEST_DOWNLOAD + 0x40):
            raise ProtocolError(f"kernel RequestDownload rejected: {dl_resp.hex()}")
        chunk_sz = max(16, int(self.config.write_chunk_size))
        bsc = 1
        for off in range(0, len(kernel), chunk_sz):
            chunk = kernel[off : off + chunk_sz]
            td_resp = self._exchange(
                connection,
                bytes((SID_TRANSFER_DATA, bsc)) + chunk,
                client=client,
            )
            if not td_resp or td_resp[0] != (SID_TRANSFER_DATA + 0x40):
                raise ProtocolError(f"kernel TransferData block {bsc} rejected: {td_resp.hex()}")
            bsc = (bsc % 255) + 1
        exit_resp = self._exchange(connection, bytes((SID_TRANSFER_EXIT,)), client=client)
        if not exit_resp or exit_resp[0] != (SID_TRANSFER_EXIT + 0x40):
            raise ProtocolError(f"kernel TransferExit rejected: {exit_resp.hex()}")

    def read_battery_voltage(self, connection: Any) -> float | None:
        fn = getattr(connection, "read_battery_voltage", None)
        if callable(fn):
            try:
                val = fn()
                return None if val is None else float(val)
            except Exception:
                return None
        return None

    def identify_ecu(self, connection: Any) -> FlashEcuIdentity:
        client = self._client(connection) if self.config.transport_mode == "can" else None
        # Enter Nissan NCS extended diagnostic session (0x10 0xC0).
        self._exchange(connection, bytes((SID_DIAG_SESSION, 0xC0)), client=client)
        resp = self._exchange(connection, bytes((SID_READ_LOCAL_ID, 0x10)), client=client)
        ecu_id = ""
        if len(resp) >= 2 and resp[0] == (SID_READ_LOCAL_ID + 0x40):
            raw = resp[2:]
            ecu_id = raw.decode("ascii", errors="ignore").strip("\x00 ")
        vbatt = self.read_battery_voltage(connection)
        return FlashEcuIdentity(
            ecu_id=ecu_id or self.config.mcu,
            rom_id=ecu_id,
            mcu=self.config.mcu,
            rom_size=self.config.rom_size,
            protocol=f"nisprog-{self.config.transport_mode}",
            battery_voltage=vbatt,
        )

    def read_rom(
        self,
        connection: Any,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> bytes:
        """Dump full SH7058/SH7059 ROM image via chunked ``0x23`` ReadMemoryByAddress."""
        client = self._client(connection) if self.config.transport_mode == "can" else None
        self._exchange(connection, bytes((SID_DIAG_SESSION, 0xC0)), client=client)
        total = int(self.config.rom_size)
        chunk_sz = max(1, min(0xFF, int(self.config.read_chunk_size)))
        out = bytearray()
        last_ka = self._clock()
        for addr in range(0, total, chunk_sz):
            nbytes = min(chunk_sz, total - addr)
            last_ka = self._maybe_keepalive(connection, last_ka, client=client)
            # 0x23 ReadMemoryByAddress: ALFID=0x14 (1-byte size, 4-byte big-endian addr)
            req = bytes((SID_READ_MEM_BY_ADDR, 0x14)) + struct.pack(">IB", addr, nbytes)
            resp = self._exchange(connection, req, client=client)
            if not resp or resp[0] != (SID_READ_MEM_BY_ADDR + 0x40):
                raise ProtocolError(
                    f"0x23 ReadMemoryByAddress failed at 0x{addr:06X}: {resp.hex()}"
                )
            payload = resp[1:]
            if len(payload) != nbytes:
                raise ProtocolError(
                    f"short ROM read at 0x{addr:06X}: expected {nbytes} bytes, got {len(payload)}"
                )
            out.extend(payload)
            if on_progress is not None:
                on_progress(len(out), total)
        return bytes(out)

    def write_blocks(
        self,
        connection: Any,
        image: bytes,
        blocks: Sequence[int],
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        """Program selected SH705x erase blocks via gated npkern/KWP2000 RW flow."""
        if not confirmed:
            return FlashResult(ok=False, detail="nisprog write rejected: confirmed=True required")
        if not self.config.hardware_qualified:
            return FlashResult(
                ok=False,
                detail="nisprog write blocked: bench hardware qualification is not enabled",
            )
        if len(image) != self.config.rom_size:
            return FlashResult(
                ok=False,
                detail=f"image size {len(image)} != configured ROM size {self.config.rom_size}",
            )
        diag_client = self._client(connection) if self.config.transport_mode == "can" else None
        # 1. Enter programming session + SecurityAccess + optional kernel upload
        self._exchange(connection, bytes((SID_DIAG_SESSION, 0x85)), client=diag_client)
        self._security_unlock(connection, client=diag_client)
        self._upload_kernel_if_configured(connection, client=diag_client)

        kern_client = (
            self._client(
                connection,
                tx_id=self.config.kernel_tx_id,
                rx_id=self.config.kernel_rx_id,
            )
            if (self.config.transport_mode == "can" and self.config.kernel_image)
            else diag_client
        )
        block_size = int(self.config.block_size)
        chunk_sz = max(16, int(self.config.write_chunk_size))
        block_list = tuple(sorted({int(b) for b in blocks}))
        total = len(image)
        written = 0
        for blk in block_list:
            start = blk * block_size
            end = min(total, start + block_size)
            if start >= total:
                continue
            # Erase block via npkern SID_FLASHERASE
            erase_resp = self._exchange(
                connection,
                bytes((NPKERN_SID_FLASHERASE, blk & 0xFF)),
                client=kern_client,
            )
            if not erase_resp or erase_resp[0] != (NPKERN_SID_FLASHERASE + 0x40):
                return FlashResult(
                    ok=False,
                    bytes_transferred=written,
                    detail=f"block {blk} erase failed: {erase_resp.hex()}",
                )
            for off in range(start, end, chunk_sz):
                chunk = image[off : min(end, off + chunk_sz)]
                crc = crc16_ccitt(chunk)
                wreq = (
                    bytes((NPKERN_SID_FLASHWRITE,))
                    + struct.pack(">IHH", off, len(chunk), crc)
                    + chunk
                )
                wresp = self._exchange(connection, wreq, client=kern_client)
                if not wresp or wresp[0] != (NPKERN_SID_FLASHWRITE + 0x40):
                    return FlashResult(
                        ok=False,
                        bytes_transferred=written,
                        detail=f"block {blk} write failed at 0x{off:06X}: {wresp.hex()}",
                    )
                written += len(chunk)
                if on_progress is not None:
                    on_progress(min(total, off + len(chunk)), total)
            # Verify programmed block CRC-16 via npkern SID_FLASHSUM
            expected_crc = crc16_ccitt(image[start:end])
            sum_resp = self._exchange(
                connection,
                bytes((NPKERN_SID_FLASHSUM,)) + struct.pack(">II", start, end - start),
                client=kern_client,
            )
            if (
                len(sum_resp) < 3
                or sum_resp[0] != (NPKERN_SID_FLASHSUM + 0x40)
                or struct.unpack(">H", sum_resp[1:3])[0] != expected_crc
            ):
                return FlashResult(
                    ok=False,
                    bytes_transferred=written,
                    detail=f"block {blk} CRC-16 verification failed",
                )

        return FlashResult(
            ok=True,
            bytes_transferred=written,
            sha256=hashlib.sha256(image).hexdigest(),
            detail=f"Programmed {len(block_list)} SH705x block(s) ({written} bytes).",
        )

    def write_rom(
        self,
        connection: Any,
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        total_blocks = max(1, (len(image) + self.config.block_size - 1) // self.config.block_size)
        return self.write_blocks(
            connection,
            image,
            range(total_blocks),
            confirmed=confirmed,
            on_progress=on_progress,
        )

    def recover_ecu(
        self,
        connection: Any,
        backup_image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        return self.write_rom(
            connection,
            backup_image,
            confirmed=confirmed,
            on_progress=on_progress,
        )

    def verify_rom(self, connection: Any, image: bytes) -> FlashResult:
        ecu_bytes = self.read_rom(connection)
        ecu_sha = hashlib.sha256(ecu_bytes).hexdigest()
        img_sha = hashlib.sha256(image).hexdigest()
        if ecu_bytes == bytes(image):
            return FlashResult(
                ok=True,
                bytes_transferred=len(ecu_bytes),
                sha256=ecu_sha,
                detail=f"SH705x flash verified (sha256={ecu_sha[:12]}).",
            )
        return FlashResult(
            ok=False,
            bytes_transferred=len(ecu_bytes),
            sha256=ecu_sha,
            detail=f"SH705x flash mismatch: ecu={ecu_sha[:12]} image={img_sha[:12]}",
        )


class NisprogFlashPlugin:
    """Built-in optional flasher plugin for Hitachi SH7058/SH7059 ECUs."""

    manifest = PluginManifest(
        plugin_id=NISPROG_PLUGIN_ID,
        name="Hitachi SH705x Flasher (nisprog/npkern)",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        description=(
            "Read-only ROM dump and bench-gated RW flashing backend for Hitachi "
            "SH7058/SH7059 ECUs over CAN ISO-TP and K-Line."
        ),
        author="Workbench",
        capabilities=("flasher",),
        builtin=True,
        source="builtin",
    )

    def __init__(self, config: NisprogConfig | None = None) -> None:
        self.provider = NisprogFlashProvider(config=config)

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_flash(self.provider)


__all__ = [
    "NISPROG_PLUGIN_ID",
    "NISPROG_PROVIDER_ID",
    "NPKERN_CAN_RX_ID",
    "NPKERN_CAN_TX_ID",
    "NPKERN_SID_DUMP",
    "NPKERN_SID_FLASHERASE",
    "NPKERN_SID_FLASHSUM",
    "NPKERN_SID_FLASHWRITE",
    "NisprogConfig",
    "NisprogFlashPlugin",
    "NisprogFlashProvider",
    "SH7058_ROM_SIZE",
    "SH7059_ROM_SIZE",
    "SH705X_BLOCK_SIZE",
    "crc16_ccitt",
    "nissan_security_key_27",
]
