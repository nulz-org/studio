"""Generic SAE J2534 / ISO 14229-1 UDS (0x27/0x34/0x36/0x37) FlashProvider plugin.

Provides a reusable, fail-closed UDS flashing foundation over any
``TransportConnection`` (J2534 PassThru ``ISO15765``/``CAN``, ``gs_usb``,
``sm2``, ``python-can``, or loopback test transports) via ``IsoTpRequestClient``.
"""

from __future__ import annotations

import hashlib
import struct
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz.flashing.types import FlashCapabilities, FlashEcuIdentity
from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    FlashResult,
    PluginManifest,
)
from nulz.protocols.base import IsoTpRequestClient, ProtocolError
from nulz.transport.base import TransportConnection
from nulz.transport.isotp import IsoTpTimeoutError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.plugins.host import PluginContext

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

# Classic ISO 15765-2 single-message payload max (4095) minus 2-byte 0x36 header.
UDS_ISOTP_MAX_TRANSFER_DATA = 4093


def _decode_alfid(alfid: int) -> tuple[int, int]:
    """Decode ISO 14229-1 addressAndLengthFormatIdentifier into ``(addr_len, size_len)``."""
    val = int(alfid) & 0xFF
    addr_len = val & 0x0F
    size_len = (val >> 4) & 0x0F
    if not (1 <= addr_len <= 4) or not (1 <= size_len <= 4):
        raise ProtocolError(
            f"invalid UDS addressAndLengthFormatIdentifier 0x{val:02X} "
            f"(addr_len={addr_len}, size_len={size_len}; each must be 1..4)"
        )
    return addr_len, size_len


def _encode_addr_len(alfid: int, address: int, length: int) -> bytes:
    """Validate and big-endian encode ``(address, length)`` according to ``alfid``."""
    addr_len, size_len = _decode_alfid(alfid)
    addr_i = int(address)
    len_i = int(length)
    max_addr = (1 << (8 * addr_len)) - 1
    max_len = (1 << (8 * size_len)) - 1
    if not (0 <= addr_i <= max_addr):
        raise ProtocolError(
            f"address 0x{addr_i:X} out of range for {addr_len}-byte ALFID 0x{alfid & 0xFF:02X}"
        )
    if not (1 <= len_i <= max_len):
        raise ProtocolError(
            f"length {len_i} out of range for {size_len}-byte ALFID 0x{alfid & 0xFF:02X}"
        )
    return addr_i.to_bytes(addr_len, "big") + len_i.to_bytes(size_len, "big")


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
    erase_include_alfid: bool = False
    erase_ok_status: int = 0x00
    check_memory_routine_id: int | None = None
    check_memory_ok_status: int = 0x00
    reset_after_write: bool = True
    post_reset_delay_s: float = 0.0
    timeout_s: float = 2.0
    keepalive_interval_s: float = 1.5
    hardware_qualified: bool = False

    def __post_init__(self) -> None:
        max_id = 0x1FFFFFFF if self.is_extended_id else 0x7FF
        for name, cid in (("tx_id", self.tx_id), ("rx_id", self.rx_id)):
            if not (0 <= int(cid) <= max_id):
                raise ValueError(
                    f"UdsFlashConfig.{name} out of range "
                    f"(0..0x{max_id:X}, ext={self.is_extended_id}): {cid!r}"
                )
        if int(self.tx_id) == int(self.rx_id):
            raise ValueError(
                f"UdsFlashConfig tx_id and rx_id must differ (both {int(self.tx_id):#x})"
            )


class UdsFlashProvider:
    """Generic ISO 14229-1 UDS (``0x27``/``0x34``/``0x36``/``0x37``) flasher foundation."""

    provider_id: str = UDS_FLASH_PROVIDER_ID
    display_name: str = "Generic J2534 / ISO 14229 UDS Flasher"
    supported_ecus: tuple[str, ...] = ("ISO14229-UDS", "J2534-ISO15765")

    def __init__(
        self,
        config: UdsFlashConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config if config is not None else UdsFlashConfig()
        self._clock = clock
        self._sleep = sleep
        self.last_ecu_identity: FlashEcuIdentity | None = None

    def capabilities(self) -> FlashCapabilities:
        return FlashCapabilities(
            supports_read=True,
            supports_verify=True,
            supports_write=True,
            supports_block_write=True,
            supports_recovery=True,
            write_hardware_qualified=bool(self.config.hardware_qualified),
            read_only_default=True,
            supported_transports=("j2534", "sm2", "gs_usb", "python-can"),
            expected_rom_sizes=(self.config.rom_size,) if self.config.rom_size > 0 else (),
            block_size=self.config.block_size,
            notes=(
                "Target-qualified UDS 0x27/0x34/0x36/0x37 programming enabled."
                if self.config.hardware_qualified
                else (
                    "Generic UDS foundation; target-specific qualification required for live write."
                )
            ),
        )

    def _client(
        self,
        connection: Any,  # noqa: ANN401
    ) -> IsoTpRequestClient:
        want_tx = int(self.config.tx_id)
        want_rx = int(self.config.rx_id)
        want_ext = bool(self.config.is_extended_id)
        if isinstance(connection, IsoTpRequestClient):
            cur_tx = getattr(connection, "tx_id", None)
            cur_rx = getattr(connection, "rx_id", None)
            cur_ext = bool(getattr(connection, "is_extended_id", False))
            if cur_tx == want_tx and cur_rx == want_rx and cur_ext == want_ext:
                return connection
            inner = getattr(connection, "connection", None) or getattr(
                connection, "_connection", None
            )
            if isinstance(inner, TransportConnection):
                return IsoTpRequestClient(
                    inner,
                    tx_id=want_tx,
                    rx_id=want_rx,
                    is_extended_id=want_ext,
                    clock=self._clock,
                    sleep=self._sleep,
                )
            raise ProtocolError(
                f"IsoTpRequestClient is bound to 0x{cur_tx or 0:X}/0x{cur_rx or 0:X} "
                f"(ext={cur_ext}), cannot route to 0x{want_tx:X}/0x{want_rx:X} (ext={want_ext})"
            )
        if not isinstance(connection, TransportConnection):
            raise ProtocolError(
                "UDS flasher requires a TransportConnection or IsoTpRequestClient, "
                f"got {type(connection).__name__}"
            )
        return IsoTpRequestClient(
            connection,
            tx_id=want_tx,
            rx_id=want_rx,
            is_extended_id=want_ext,
            clock=self._clock,
            sleep=self._sleep,
        )

    def _enter_session(self, client: IsoTpRequestClient, session: int) -> None:
        resp = client.request(
            bytes((UDS_SID_DIAG_SESSION, session & 0xFF)),
            timeout_s=self.config.timeout_s,
        )
        if len(resp) < 2 or resp[0] != (UDS_SID_DIAG_SESSION + 0x40) or resp[1] != (session & 0xFF):
            raise ProtocolError(
                f"UDS 0x10 DiagnosticSessionControl (0x{session:02X}) rejected: {resp.hex()}"
            )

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
        if not seed:
            raise ProtocolError(f"UDS 0x27 seed response contains empty seed: {resp.hex()}")
        if all(b == 0 for b in seed):
            return
        key = bytes(self.config.seed_key_fn(seed))
        expected_sub = (lvl + 1) & 0xFF
        kresp = client.request(
            bytes((UDS_SID_SECURITY_ACCESS, expected_sub)) + key,
            timeout_s=self.config.timeout_s,
        )
        if (
            len(kresp) < 2
            or kresp[0] != (UDS_SID_SECURITY_ACCESS + 0x40)
            or kresp[1] != expected_sub
        ):
            raise ProtocolError(f"UDS 0x27 key rejected: {kresp.hex()}")

    def _read_did_ascii(self, client: IsoTpRequestClient, did: int) -> tuple[str, str]:
        did_bytes = struct.pack(">H", did & 0xFFFF)
        try:
            resp = client.request(
                bytes((UDS_SID_READ_DID,)) + did_bytes,
                timeout_s=self.config.timeout_s,
            )
        except Exception as exc:  # noqa: BLE001
            return "", str(exc)
        if len(resp) >= 3 and resp[0] == (UDS_SID_READ_DID + 0x40) and resp[1:3] == did_bytes:
            return resp[3:].decode("ascii", errors="ignore").strip("\x00 "), ""
        return "", f"unexpected 0x22 response for DID 0x{did:04X}: {resp.hex()}"

    def read_battery_voltage(
        self,
        connection: Any,  # noqa: ANN401
    ) -> float | None:
        targets: list[Any] = [connection]
        for attr in ("connection", "_connection"):
            inner = getattr(connection, attr, None)
            if inner is not None and all(inner is not t for t in targets):
                targets.append(inner)
        for obj in targets:
            fn = getattr(obj, "read_battery_voltage", None)
            if callable(fn):
                val = fn()
                if val is None:
                    return None
                if isinstance(val, bool):
                    raise TypeError(f"invalid boolean battery voltage reading: {val!r}")
                return float(val)
        return None

    def identify_ecu(
        self,
        connection: Any,  # noqa: ANN401
    ) -> FlashEcuIdentity:
        client = self._client(connection)
        sw, sw_err = self._read_did_ascii(client, UDS_DID_ECU_SW_VER)
        part, part_err = self._read_did_ascii(client, UDS_DID_PART_NUM)
        vin, vin_err = self._read_did_ascii(client, UDS_DID_VIN)
        if not (sw or part or vin):
            errors = "; ".join(e for e in (sw_err, part_err, vin_err) if e)
            raise ProtocolError(f"UDS ECU identification failed (no DID responded): {errors}")
        vbatt: float | None = None
        try:
            vbatt = self.read_battery_voltage(connection)
        except Exception:  # noqa: BLE001
            vbatt = None
        extra: dict[str, str] = {}
        if vin:
            extra["vin"] = vin
        if part:
            extra["part_number"] = part
        ident = FlashEcuIdentity(
            ecu_id=part or sw or vin,
            rom_id=sw or part,
            mcu="UDS",
            rom_size=self.config.rom_size,
            protocol="uds-iso15765",
            battery_voltage=vbatt,
            extra=extra,
        )
        self.last_ecu_identity = ident
        return ident

    def read_rom(
        self,
        connection: Any,  # noqa: ANN401
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> bytes:
        """Read ECU memory over UDS ``0x10 0x03`` + optional ``0x27`` + chunked ``0x23``."""
        total = int(self.config.rom_size)
        if total <= 0:
            raise ProtocolError(f"configured rom_size must be positive, got {total}")
        if int(self.config.read_chunk_size) <= 0:
            raise ProtocolError(
                f"configured read_chunk_size must be positive, got {self.config.read_chunk_size}"
            )
        base = int(self.config.base_address)
        _addr_len, size_len = _decode_alfid(self.config.read_alfid)
        max_len_for_alfid = min(UDS_ISOTP_MAX_TRANSFER_DATA, (1 << (8 * size_len)) - 1)
        chunk_sz = max(1, min(max_len_for_alfid, int(self.config.read_chunk_size)))
        # Pre-validate ALFID address/length bounds before entering session or 0x27 unlock.
        _encode_addr_len(self.config.read_alfid, base, min(chunk_sz, total))
        _encode_addr_len(self.config.read_alfid, base + total - 1, 1)

        client = self._client(connection)
        hw_max = client.hardware_isotp_max_pdu_size
        if hw_max is not None:
            chunk_sz = max(1, min(chunk_sz, hw_max - 1))
        self._enter_session(client, 0x03)
        self._security_unlock(client)

        out = bytearray()
        for off in range(0, total, chunk_sz):
            nbytes = min(chunk_sz, total - off)
            req = bytes((UDS_SID_READ_MEM, self.config.read_alfid & 0xFF)) + _encode_addr_len(
                self.config.read_alfid, base + off, nbytes
            )
            resp = client.request(req, timeout_s=self.config.timeout_s)
            if not resp or resp[0] != (UDS_SID_READ_MEM + 0x40):
                raise ProtocolError(
                    f"UDS 0x23 ReadMemoryByAddress failed at 0x{base + off:08X}: {resp.hex()}"
                )
            chunk = resp[1:]
            if len(chunk) != nbytes:
                raise ProtocolError(
                    f"UDS 0x23 short read at 0x{base + off:08X}: "
                    f"expected {nbytes}, got {len(chunk)}"
                )
            out.extend(chunk)
            if on_progress is not None:
                on_progress(len(out), total)
        return bytes(out)

    def _erase_region(
        self,
        client: IsoTpRequestClient,
        address: int,
        encoded_addr_len: bytes,
    ) -> None:
        if self.config.erase_routine_id is None:
            return
        rid = self.config.erase_routine_id & 0xFFFF
        rid_bytes = struct.pack(">H", rid)
        alfid_prefix = (
            bytes((self.config.address_len_format & 0xFF,))
            if self.config.erase_include_alfid
            else b""
        )
        erase_req = (
            bytes((UDS_SID_ROUTINE_CONTROL, 0x01)) + rid_bytes + alfid_prefix + encoded_addr_len
        )
        erase_resp = client.request(erase_req, timeout_s=self.config.timeout_s)
        if (
            len(erase_resp) < 4
            or erase_resp[0] != (UDS_SID_ROUTINE_CONTROL + 0x40)
            or erase_resp[1] != 0x01
            or erase_resp[2:4] != rid_bytes
            or (len(erase_resp) >= 5 and erase_resp[4] != (self.config.erase_ok_status & 0xFF))
        ):
            raise ProtocolError(
                f"UDS 0x31 EraseMemory rejected at 0x{address:08X}: {erase_resp.hex()}"
            )

    def _request_download_max_block(
        self,
        client: IsoTpRequestClient,
        encoded_addr_len: bytes,
    ) -> int:
        dl_req = (
            bytes(
                (
                    UDS_SID_REQUEST_DOWNLOAD,
                    self.config.data_format_id & 0xFF,
                    self.config.address_len_format & 0xFF,
                )
            )
            + encoded_addr_len
        )
        dl_resp = client.request(dl_req, timeout_s=self.config.timeout_s)
        if len(dl_resp) < 3 or dl_resp[0] != (UDS_SID_REQUEST_DOWNLOAD + 0x40):
            raise ProtocolError(f"UDS 0x34 RequestDownload rejected: {dl_resp.hex()}")

        # Strictly parse maxNumberOfBlockLength from 0x74 response (ISO 14229-1).
        len_fmt = (dl_resp[1] >> 4) & 0x0F
        if len_fmt == 0 or len(dl_resp) < 2 + len_fmt:
            raise ProtocolError(
                "UDS 0x74 RequestDownload response has invalid "
                f"lengthFormatIdentifier: {dl_resp.hex()}"
            )
        ecu_max = int.from_bytes(dl_resp[2 : 2 + len_fmt], "big")
        if ecu_max <= 2:
            raise ProtocolError(
                f"UDS 0x74 RequestDownload reported invalid maxNumberOfBlockLength={ecu_max}"
            )
        hw_max = client.hardware_isotp_max_pdu_size
        max_isotp_data = (
            min(UDS_ISOTP_MAX_TRANSFER_DATA, hw_max - 2)
            if hw_max is not None
            else UDS_ISOTP_MAX_TRANSFER_DATA
        )
        max_block = min(
            int(self.config.transfer_chunk_size),
            ecu_max - 2,
            max_isotp_data,
        )
        if max_block <= 0:
            raise ProtocolError(
                "invalid transfer chunk size "
                f"(config={self.config.transfer_chunk_size}, ecu_max={ecu_max})"
            )
        return max_block

    def _download_region(
        self,
        client: IsoTpRequestClient,
        address: int,
        payload: bytes,
        progress_range: tuple[int, int],
        on_progress: Callable[[int, int], None] | None = None,
    ) -> None:
        progress_offset, progress_total = progress_range
        encoded_addr_len = _encode_addr_len(self.config.address_len_format, address, len(payload))
        self._erase_region(client, address, encoded_addr_len)
        max_block = self._request_download_max_block(client, encoded_addr_len)

        # ISO 14229-1 Table 404: BSC starts at 0x01 and wraps 0xFF -> 0x00 -> 0x01.
        # Active 0x36 traffic refreshes S3Server; never inject 0x3E 0x80 mid-transfer.
        bsc = 1
        for off in range(0, len(payload), max_block):
            chunk = payload[off : off + max_block]
            td_resp = client.request(
                bytes((UDS_SID_TRANSFER_DATA, bsc)) + chunk,
                timeout_s=self.config.timeout_s,
            )
            if (
                len(td_resp) < 2
                or td_resp[0] != (UDS_SID_TRANSFER_DATA + 0x40)
                or td_resp[1] != bsc
            ):
                raise ProtocolError(
                    f"UDS 0x36 TransferData rejected at block {bsc}: {td_resp.hex()}"
                )
            bsc = (bsc + 1) & 0xFF
            if on_progress is not None:
                on_progress(min(progress_total, progress_offset + off + len(chunk)), progress_total)

        exit_resp = client.request(bytes((UDS_SID_TRANSFER_EXIT,)), timeout_s=self.config.timeout_s)
        if not exit_resp or exit_resp[0] != (UDS_SID_TRANSFER_EXIT + 0x40):
            raise ProtocolError(f"UDS 0x37 RequestTransferExit rejected: {exit_resp.hex()}")

    def _validate_write_inputs(
        self,
        image: bytes,
        blocks: Sequence[int],
        *,
        confirmed: bool,
    ) -> tuple[tuple[int, ...] | None, FlashResult | None]:
        error_detail: str | None = None
        if not confirmed:
            error_detail = "UDS write rejected: confirmed=True required"
        elif not self.config.hardware_qualified:
            error_detail = "UDS write blocked: target hardware qualification is not enabled"
        elif not image:
            error_detail = "UDS write rejected: image is empty"
        elif int(self.config.block_size) <= 0:
            error_detail = f"UDS write rejected: invalid block_size={self.config.block_size}"
        elif int(self.config.transfer_chunk_size) <= 0:
            error_detail = (
                f"UDS write rejected: invalid transfer_chunk_size={self.config.transfer_chunk_size}"
            )
        elif self.config.rom_size > 0 and len(image) != self.config.rom_size:
            error_detail = f"image size {len(image)} != configured ROM size {self.config.rom_size}"
        if error_detail is not None:
            return None, FlashResult(ok=False, detail=error_detail)
        return self._validate_write_blocks(len(image), blocks)

    def _validate_write_blocks(
        self,
        total: int,
        blocks: Sequence[int],
    ) -> tuple[tuple[int, ...] | None, FlashResult | None]:
        block_size = int(self.config.block_size)
        block_list = tuple(sorted({int(b) for b in blocks}))
        if not block_list:
            return None, FlashResult(ok=False, detail="UDS write rejected: block list is empty")
        if any(b < 0 or (b * block_size) >= total for b in block_list):
            return None, FlashResult(
                ok=False,
                detail=f"UDS write rejected: out-of-range block index in {block_list!r}",
            )
        for blk in block_list:
            start = blk * block_size
            end = min(total, start + block_size)
            try:
                _encode_addr_len(
                    self.config.address_len_format,
                    self.config.base_address + start,
                    end - start,
                )
            except ProtocolError as exc:
                return None, FlashResult(
                    ok=False,
                    detail=f"UDS write rejected before erase (block {blk}): {exc}",
                )
        return block_list, None

    def _run_post_write_checks(
        self,
        client: IsoTpRequestClient,
        written: int,
    ) -> FlashResult | None:
        if self.config.check_memory_routine_id is not None:
            rid = self.config.check_memory_routine_id & 0xFFFF
            rid_bytes = struct.pack(">H", rid)
            chk = client.request(
                bytes((UDS_SID_ROUTINE_CONTROL, 0x01)) + rid_bytes,
                timeout_s=self.config.timeout_s,
            )
            if (
                len(chk) < 4
                or chk[0] != (UDS_SID_ROUTINE_CONTROL + 0x40)
                or chk[1] != 0x01
                or chk[2:4] != rid_bytes
                or (len(chk) >= 5 and chk[4] != (self.config.check_memory_ok_status & 0xFF))
            ):
                return FlashResult(
                    ok=False,
                    bytes_transferred=written,
                    detail=f"UDS 0x31 CheckMemory failed: {chk.hex()}",
                )

        if self.config.reset_after_write:
            return self._run_post_write_reset(client, written)
        return None

    def _run_post_write_reset(
        self,
        client: IsoTpRequestClient,
        written: int,
    ) -> FlashResult | None:
        try:
            rst_resp: bytes | None = client.request(
                bytes((UDS_SID_ECU_RESET, 0x01)), timeout_s=self.config.timeout_s
            )
        except (IsoTpTimeoutError, TimeoutError):
            # Some UDS bootloaders reset immediately without sending 0x51 0x01.
            rst_resp = None
        except ProtocolError as exc:
            # IsoTpRequestClient wraps IsoTpTimeoutError inside ProtocolError.__cause__.
            if isinstance(exc.__cause__, (IsoTpTimeoutError, TimeoutError)):
                rst_resp = None
            else:
                raise
        if rst_resp is not None and (
            len(rst_resp) < 2 or rst_resp[0] != (UDS_SID_ECU_RESET + 0x40) or rst_resp[1] != 0x01
        ):
            return FlashResult(
                ok=False,
                bytes_transferred=written,
                detail=f"UDS 0x11 HardReset rejected: {rst_resp.hex()}",
            )
        if self.config.post_reset_delay_s > 0:
            self._sleep(self.config.post_reset_delay_s)
        return None

    def write_blocks(
        self,
        connection: Any,  # noqa: ANN401
        image: bytes,
        blocks: Sequence[int],
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        """Program selected blocks via UDS 0x10 0x02 -> 0x27 -> 0x34/0x36/0x37."""
        block_list, err = self._validate_write_inputs(image, blocks, confirmed=confirmed)
        if err is not None or block_list is None:
            return err if err is not None else FlashResult(ok=False, detail="UDS write rejected")

        block_size = int(self.config.block_size)
        total = len(image)
        client = self._client(connection)
        self._enter_session(client, 0x02)
        self._security_unlock(client)

        written = 0
        for blk in block_list:
            start = blk * block_size
            end = min(total, start + block_size)
            self._download_region(
                client,
                self.config.base_address + start,
                image[start:end],
                (start, total),
                on_progress=on_progress,
            )
            written += end - start

        post_err = self._run_post_write_checks(client, written)
        if post_err is not None:
            return post_err

        return FlashResult(
            ok=True,
            bytes_transferred=written,
            sha256=hashlib.sha256(image).hexdigest(),
            detail=f"UDS programmed {len(block_list)} block(s) ({written} bytes).",
        )

    def write_rom(
        self,
        connection: Any,  # noqa: ANN401
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        if int(self.config.block_size) <= 0:
            return FlashResult(
                ok=False,
                detail=f"UDS write rejected: invalid block_size={self.config.block_size}",
            )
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
        connection: Any,  # noqa: ANN401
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

    def verify_rom(
        self,
        connection: Any,  # noqa: ANN401
        image: bytes,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        ecu_bytes = self.read_rom(connection, on_progress=on_progress)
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
    "UDS_ISOTP_MAX_TRANSFER_DATA",
    "UdsFlashConfig",
    "UdsFlashPlugin",
    "UdsFlashProvider",
]
