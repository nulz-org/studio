"""Generic SAE J2534 / ISO 14229-1 UDS (0x27/0x34/0x36/0x37) FlashProvider plugin.

Provides a reusable, fail-closed UDS flashing foundation over any
``TransportConnection`` (J2534 PassThru ``ISO15765``/``CAN``, ``python-can``, or
loopback test transports) via ``IsoTpRequestClient``.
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

UDS_FLASH_PLUGIN_ID = "uds_flash"
UDS_FLASH_PROVIDER_ID = "j2534.uds"

UDS_SID_DIAG_SESSION = 0x10
UDS_SID_ECU_RESET = 0x11
UDS_SID_READ_DID = 0x22
UDS_SID_READ_MEM = 0x23
UDS_SID_SECURITY_ACCESS = 0x27
UDS_SID_ROUTINE_CONTROL = 0x31
UDS_SID_REQUEST_DOWNLOAD = 0x34
UDS_SID_TRANSFER_DATA = 0x36
UDS_SID_TRANSFER_EXIT = 0x37
UDS_SID_TESTER_PRESENT = 0x3E

UDS_DID_VIN = 0xF190
UDS_DID_ECU_SW_VER = 0xF189
UDS_DID_PART_NUM = 0xF187


@dataclass(frozen=True)
class UdsFlashConfig:
    """Protocol parameters for generic ISO 14229-1 UDS read/flash sessions."""

    tx_id: int = 0x7E0
    rx_id: int = 0x7E8
    is_extended_id: bool = False
    base_address: int = 0x00000000
    rom_size: int = 0x100000
    block_size: int = 0x10000
    read_chunk_size: int = 0x80
    transfer_chunk_size: int = 0x400
    data_format_id: int = 0x00
    address_len_format: int = 0x44  # 4-byte addr, 4-byte len
    read_alfid: int = 0x14  # 1-byte len, 4-byte addr
    security_level: int = 0x01
    seed_key_fn: Callable[[bytes], bytes] | None = None
    erase_routine_id: int | None = 0xFF00
    check_memory_routine_id: int | None = None
    reset_after_write: bool = True
    timeout_s: float = 2.0
    keepalive_interval_s: float = 1.5
    hardware_qualified: bool = False


class UdsFlashProvider:
    """Generic ISO 14229-1 UDS (``0x27``/``0x34``/``0x36``/``0x37``) flasher foundation."""

    provider_id = UDS_FLASH_PROVIDER_ID
    display_name = "Generic J2534 / ISO 14229 UDS Flasher"
    supported_ecus = ("ISO14229-UDS", "J2534-ISO15765")

    def __init__(
        self,
        config: UdsFlashConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config if config is not None else UdsFlashConfig()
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
            supported_transports=("j2534", "python_can"),
            expected_rom_sizes=(self.config.rom_size,) if self.config.rom_size > 0 else (),
            block_size=self.config.block_size,
            notes=(
                "Target-qualified UDS 0x27/0x34/0x36/0x37 programming enabled."
                if self.config.hardware_qualified
                else "Generic UDS foundation; target-specific qualification required for live write."
            ),
        )

    def _client(self, connection: Any) -> IsoTpRequestClient:
        if isinstance(connection, IsoTpRequestClient):
            return connection
        if not isinstance(connection, TransportConnection):
            raise ProtocolError(
                f"UDS flasher requires a TransportConnection or IsoTpRequestClient, got {type(connection).__name__}"
            )
        return IsoTpRequestClient(
            connection,
            tx_id=self.config.tx_id,
            rx_id=self.config.rx_id,
            is_extended_id=self.config.is_extended_id,
            clock=self._clock,
        )

    def _maybe_keepalive(self, client: IsoTpRequestClient, last_ka: float) -> float:
        now = self._clock()
        if now - last_ka >= self.config.keepalive_interval_s:
            try:
                client.send_only(bytes((UDS_SID_TESTER_PRESENT, 0x80)))
            except Exception:
                pass
            return now
        return last_ka

    def _security_unlock(self, client: IsoTpRequestClient) -> None:
        if self.config.seed_key_fn is None:
            return
        lvl = self.config.security_level & 0xFF
        resp = client.request(
            bytes((UDS_SID_SECURITY_ACCESS, lvl)),
            timeout_s=self.config.timeout_s,
        )
        if len(resp) < 2 or resp[0] != (UDS_SID_SECURITY_ACCESS + 0x40) or resp[1] != lvl:
            raise ProtocolError(f"UDS 0x27 seed request failed: {resp.hex()}")
        seed = resp[2:]
        if not seed or all(b == 0 for b in seed):
            return
        key = bytes(self.config.seed_key_fn(seed))
        kresp = client.request(
            bytes((UDS_SID_SECURITY_ACCESS, (lvl + 1) & 0xFF)) + key,
            timeout_s=self.config.timeout_s,
        )
        if len(kresp) < 2 or kresp[0] != (UDS_SID_SECURITY_ACCESS + 0x40):
            raise ProtocolError(f"UDS 0x27 key rejected: {kresp.hex()}")

    def _read_did_ascii(self, client: IsoTpRequestClient, did: int) -> str:
        try:
            resp = client.request(
                bytes((UDS_SID_READ_DID, (did >> 8) & 0xFF, did & 0xFF)),
                timeout_s=self.config.timeout_s,
            )
        except Exception:
            return ""
        if len(resp) >= 3 and resp[0] == (UDS_SID_READ_DID + 0x40):
            return resp[3:].decode("ascii", errors="ignore").strip("\x00 ")
        return ""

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
        client = self._client(connection)
        sw = self._read_did_ascii(client, UDS_DID_ECU_SW_VER)
        part = self._read_did_ascii(client, UDS_DID_PART_NUM)
        vin = self._read_did_ascii(client, UDS_DID_VIN)
        vbatt = self.read_battery_voltage(connection)
        extra: dict[str, str] = {}
        if vin:
            extra["vin"] = vin
        if part:
            extra["part_number"] = part
        return FlashEcuIdentity(
            ecu_id=part or sw or "UDS-ECU",
            rom_id=sw or part,
            mcu="UDS",
            rom_size=self.config.rom_size,
            protocol="uds-iso15765",
            battery_voltage=vbatt,
            extra=extra,
        )

    def read_rom(
        self,
        connection: Any,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> bytes:
        """Read ECU memory over UDS ``0x10 0x03`` + optional ``0x27`` + chunked ``0x23``."""
        client = self._client(connection)
        client.request(bytes((UDS_SID_DIAG_SESSION, 0x03)), timeout_s=self.config.timeout_s)
        self._security_unlock(client)

        total = int(self.config.rom_size)
        base = int(self.config.base_address)
        chunk_sz = max(1, min(0xFF, int(self.config.read_chunk_size)))
        out = bytearray()
        last_ka = self._clock()
        for off in range(0, total, chunk_sz):
            nbytes = min(chunk_sz, total - off)
            last_ka = self._maybe_keepalive(client, last_ka)
            req = (
                bytes((UDS_SID_READ_MEM, self.config.read_alfid & 0xFF))
                + struct.pack(">IB", base + off, nbytes)
            )
            resp = client.request(req, timeout_s=self.config.timeout_s)
            if not resp or resp[0] != (UDS_SID_READ_MEM + 0x40):
                raise ProtocolError(
                    f"UDS 0x23 ReadMemoryByAddress failed at 0x{base + off:08X}: {resp.hex()}"
                )
            chunk = resp[1:]
            if len(chunk) != nbytes:
                raise ProtocolError(
                    f"UDS 0x23 short read at 0x{base + off:08X}: expected {nbytes}, got {len(chunk)}"
                )
            out.extend(chunk)
            if on_progress is not None:
                on_progress(len(out), total)
        return bytes(out)

    def _download_region(
        self,
        client: IsoTpRequestClient,
        address: int,
        payload: bytes,
        *,
        progress_offset: int,
        progress_total: int,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> None:
        if self.config.erase_routine_id is not None:
            rid = self.config.erase_routine_id & 0xFFFF
            erase_req = (
                bytes((UDS_SID_ROUTINE_CONTROL, 0x01, (rid >> 8) & 0xFF, rid & 0xFF))
                + struct.pack(">II", address, len(payload))
            )
            erase_resp = client.request(erase_req, timeout_s=self.config.timeout_s)
            if not erase_resp or erase_resp[0] != (UDS_SID_ROUTINE_CONTROL + 0x40):
                raise ProtocolError(f"UDS 0x31 EraseMemory rejected at 0x{address:08X}: {erase_resp.hex()}")

        dl_req = (
            bytes((UDS_SID_REQUEST_DOWNLOAD, self.config.data_format_id & 0xFF, self.config.address_len_format & 0xFF))
            + struct.pack(">II", address, len(payload))
        )
        dl_resp = client.request(dl_req, timeout_s=self.config.timeout_s)
        if len(dl_resp) < 2 or dl_resp[0] != (UDS_SID_REQUEST_DOWNLOAD + 0x40):
            raise ProtocolError(f"UDS 0x34 RequestDownload rejected: {dl_resp.hex()}")

        # Parse maxNumberOfBlockLength from 0x74 response when present (ISO 14229-1).
        max_block = int(self.config.transfer_chunk_size)
        len_fmt = (dl_resp[1] >> 4) & 0x0F
        if len_fmt > 0 and len(dl_resp) >= 2 + len_fmt:
            ecu_max = int.from_bytes(dl_resp[2 : 2 + len_fmt], "big")
            # Subtract 2-byte header (0x36 + BSC)
            if ecu_max > 2:
                max_block = min(max_block, ecu_max - 2)
        max_block = max(1, max_block)

        bsc = 1
        last_ka = self._clock()
        for off in range(0, len(payload), max_block):
            chunk = payload[off : off + max_block]
            last_ka = self._maybe_keepalive(client, last_ka)
            td_resp = client.request(
                bytes((UDS_SID_TRANSFER_DATA, bsc)) + chunk,
                timeout_s=self.config.timeout_s,
            )
            if len(td_resp) < 2 or td_resp[0] != (UDS_SID_TRANSFER_DATA + 0x40) or td_resp[1] != bsc:
                raise ProtocolError(
                    f"UDS 0x36 TransferData rejected at block {bsc}: {td_resp.hex()}"
                )
            bsc = (bsc % 255) + 1
            if on_progress is not None:
                on_progress(min(progress_total, progress_offset + off + len(chunk)), progress_total)

        exit_resp = client.request(bytes((UDS_SID_TRANSFER_EXIT,)), timeout_s=self.config.timeout_s)
        if not exit_resp or exit_resp[0] != (UDS_SID_TRANSFER_EXIT + 0x40):
            raise ProtocolError(f"UDS 0x37 RequestTransferExit rejected: {exit_resp.hex()}")

    def write_blocks(
        self,
        connection: Any,
        image: bytes,
        blocks: Sequence[int],
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        """Program selected blocks via UDS ``0x10 0x02`` -> ``0x27`` -> ``0x34``/``0x36``/``0x37``."""
        if not confirmed:
            return FlashResult(ok=False, detail="UDS write rejected: confirmed=True required")
        if not self.config.hardware_qualified:
            return FlashResult(
                ok=False,
                detail="UDS write blocked: target hardware qualification is not enabled",
            )
        if self.config.rom_size > 0 and len(image) != self.config.rom_size:
            return FlashResult(
                ok=False,
                detail=f"image size {len(image)} != configured ROM size {self.config.rom_size}",
            )

        client = self._client(connection)
        client.request(bytes((UDS_SID_DIAG_SESSION, 0x02)), timeout_s=self.config.timeout_s)
        self._security_unlock(client)

        block_size = max(1, int(self.config.block_size))
        block_list = tuple(sorted({int(b) for b in blocks}))
        total = len(image)
        written = 0
        for blk in block_list:
            start = blk * block_size
            end = min(total, start + block_size)
            if start >= total:
                continue
            self._download_region(
                client,
                self.config.base_address + start,
                image[start:end],
                progress_offset=start,
                progress_total=total,
                on_progress=on_progress,
            )
            written += end - start

        if self.config.check_memory_routine_id is not None:
            rid = self.config.check_memory_routine_id & 0xFFFF
            chk = client.request(
                bytes((UDS_SID_ROUTINE_CONTROL, 0x01, (rid >> 8) & 0xFF, rid & 0xFF)),
                timeout_s=self.config.timeout_s,
            )
            if not chk or chk[0] != (UDS_SID_ROUTINE_CONTROL + 0x40):
                return FlashResult(
                    ok=False,
                    bytes_transferred=written,
                    detail=f"UDS 0x31 CheckMemory failed: {chk.hex()}",
                )

        if self.config.reset_after_write:
            try:
                client.request(bytes((UDS_SID_ECU_RESET, 0x01)), timeout_s=self.config.timeout_s)
            except Exception:
                pass

        return FlashResult(
            ok=True,
            bytes_transferred=written,
            sha256=hashlib.sha256(image).hexdigest(),
            detail=f"UDS programmed {len(block_list)} block(s) ({written} bytes).",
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
                detail=f"UDS flash verified (sha256={ecu_sha[:12]}).",
            )
        return FlashResult(
            ok=False,
            bytes_transferred=len(ecu_bytes),
            sha256=ecu_sha,
            detail=f"UDS flash mismatch: ecu={ecu_sha[:12]} image={img_sha[:12]}",
        )


class UdsFlashPlugin:
    """Built-in optional generic J2534 / ISO 14229-1 UDS flasher plugin."""

    manifest = PluginManifest(
        plugin_id=UDS_FLASH_PLUGIN_ID,
        name="Generic J2534 / UDS Flasher",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        description=(
            "Generic ISO 14229-1 UDS (0x27/0x34/0x36/0x37) flashing foundation "
            "over J2534 PassThru and CAN ISO-TP."
        ),
        author="Workbench",
        capabilities=("flasher",),
        builtin=True,
        source="builtin",
    )

    def __init__(self, config: UdsFlashConfig | None = None) -> None:
        self.provider = UdsFlashProvider(config=config)

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_flash(self.provider)


__all__ = [
    "UDS_FLASH_PLUGIN_ID",
    "UDS_FLASH_PROVIDER_ID",
    "UdsFlashConfig",
    "UdsFlashPlugin",
    "UdsFlashProvider",
]
