"""Hitachi SH7058/SH7059 nisprog/npkern FlashProvider plugin (CAN ISO-TP and K-Line).

Grounded in the verified JK08A bootloader specification
(``defs/analysis/runtime/JK08A.bootloader.md``) and ``npkern`` CAN/K-Line kernel
protocol (``iso_cmds.h``, ``cmd_parser_pdu.c``, ``crc.c``):

- Read-only ROM dump works over Nissan NCS CAN ISO-TP (``0x7E0``/``0x7E8`` via
  ``0x10 0xC0`` + ``0x21 0x10`` + ``0x23`` ReadMemoryByAddress) and ISO 14230
  K-Line over ``TransportConnection.write_bytes``/``read_bytes``.
- Kernel write / erase / verify uses the exact ``npkern`` PDU protocol
  (``0x81`` StartComm -> ``0x34`` RequestDownload -> ``0xBC 0x55 0xAA`` unprotect
  -> ``0xBC 0x01 <blk>`` erase -> 128-byte ``0xBC 0x02 <A2 A1 A0> <D0..D127> <cks_add8>``
  write -> ``0xBE 0x03 <CNH CNL> 4*<CRC16-BAAD>`` verify -> ``0x11`` reset).
- Write / erase / recovery stays fail-closed (``write_hardware_qualified=False``
  by default, no hardcoded kernel CAN ID fallback, explicit ``seed_key_fn``
  required for ``0x27`` unlock) until bench hardware qualification closes the
  HCAN/flash-controller verification gap.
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

# Nissan NCS / KWP2000 diagnostic service IDs
SID_DIAG_SESSION = 0x10
SID_ECU_RESET = 0x11
SID_READ_LOCAL_ID = 0x21
SID_READ_MEM_BY_ADDR = 0x23
SID_SECURITY_ACCESS = 0x27
SID_TESTER_PRESENT = 0x3E

# Real npkern PDU SIDs and subcommands (iso_cmds.h / cmd_parser_pdu.c)
NPKERN_SID_STARTCOMM = 0x81
NPKERN_SID_RECUID = 0x1A
NPKERN_SID_FLREQ = 0x34
NPKERN_SID_FLASH = 0xBC
NPKERN_SIDFL_UNPROTECT = 0x55
NPKERN_SIDFL_EB = 0x01
NPKERN_SIDFL_WB = 0x02
NPKERN_SIDFL_WB_DLEN = 128
NPKERN_SID_DUMP = 0xBD
NPKERN_SID_CONF = 0xBE
NPKERN_SID_CONF_CKS1 = 0x03
NPKERN_ROMCRC_NUMCHUNKS = 4
NPKERN_ROMCRC_CHUNKSIZE = 256
NPKERN_SID_RESET = 0x11
NPKERN_SID_TP = 0x3E


def boot_crc16_reflected(data: bytes | bytearray, *, init: int = 0xFFFF) -> int:
    """Compute reflected LSB-first CRC-16 (poly ``0x8408``, init ``0xFFFF``).

    Matches JK08A SH7058 primary bootloader ``FUN_000015cc`` (ROM constant
    ``0x8408`` at ``0x161E``; check value ``b"123456789" -> 0x6F91``).
    """
    crc = init & 0xFFFF
    for byte in data:
        crc ^= byte & 0xFF
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0x8408
            else:
                crc >>= 1
    return crc & 0xFFFF


def npkern_crc16_baad(data: bytes | bytearray, *, init: int = 0x0000) -> int:
    """Compute ``npkern`` ROM CRC-16 (LSB-first Koopman poly ``0xBAAD``, init ``0x0000``).

    Matches ``npkern/crc.c`` used by ``SID_CONF_CKS1`` (``0xBE 0x03``).
    """
    crc = init & 0xFFFF
    for byte in data:
        crc ^= byte & 0xFF
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xBAAD
            else:
                crc >>= 1
    return crc & 0xFFFF


def npkern_cks_add8(data: bytes | bytearray) -> int:
    """Compute ``npkern`` 8-bit one's-complement end-around-carry checksum.

    Matches ``cks_add8()`` in ``npkern/cmd_parser_pdu.c`` used by ``SIDFL_WB``
    over ``<A2 A1 A0 D0..D127>``.
    """
    total = 0
    for byte in data:
        total += byte & 0xFF
        if total & 0x100:
            total += 1
        total &= 0xFF
    return total


def _kline_checksum(frame_no_cs: bytes) -> int:
    return sum(frame_no_cs) & 0xFF


def _build_kline_frame(payload: bytes, *, target: int = 0x10, source: int = 0xFC) -> bytes:
    """Encode one ISO 14230-2 K-Line frame with physical addressing header + 8-bit sum checksum."""
    n = len(payload)
    if n == 0 or n > 255:
        raise ProtocolError(f"ISO 14230 K-Line payload length must be in 1..255, got {n}")
    if n <= 63:
        header = bytes((0x80 | n, target & 0xFF, source & 0xFF))
    else:
        header = bytes((0x80, target & 0xFF, source & 0xFF, n))
    body = header + payload
    return body + bytes((_kline_checksum(body),))


def _read_exact_kline(
    connection: TransportConnection,
    nbytes: int,
    *,
    deadline: float,
    clock: Callable[[], float],
) -> bytes:
    buf = bytearray()
    while len(buf) < nbytes:
        rem = deadline - clock()
        if rem <= 0:
            raise ProtocolError(f"K-Line timeout waiting for {nbytes} byte(s) (got {len(buf)})")
        chunk = connection.read_bytes(nbytes - len(buf), timeout_s=min(0.25, rem))
        if chunk:
            buf.extend(chunk)
    return bytes(buf)


def _recv_kline_frame(
    connection: TransportConnection,
    *,
    timeout_s: float,
    clock: Callable[[], float],
) -> bytes:
    """Receive one ISO 14230-2 K-Line response frame and return its payload."""
    deadline = clock() + max(0.05, float(timeout_s))
    fmt = _read_exact_kline(connection, 1, deadline=deadline, clock=clock)[0]
    has_addr = (fmt & 0xC0) in (0x80, 0xC0)
    header = bytearray((fmt,))
    if has_addr:
        header.extend(_read_exact_kline(connection, 2, deadline=deadline, clock=clock))
    length = fmt & 0x3F
    if length == 0:
        len_byte = _read_exact_kline(connection, 1, deadline=deadline, clock=clock)[0]
        header.append(len_byte)
        length = len_byte
    payload = _read_exact_kline(connection, length, deadline=deadline, clock=clock)
    cs = _read_exact_kline(connection, 1, deadline=deadline, clock=clock)[0]
    expected_cs = _kline_checksum(bytes(header) + payload)
    if cs != expected_cs:
        raise ProtocolError(
            f"K-Line frame checksum mismatch: got 0x{cs:02X}, expected 0x{expected_cs:02X}"
        )
    return payload


@dataclass(frozen=True)
class NisprogConfig:
    """Target configuration for Hitachi SH7058/SH7059 nisprog/npkern flashing."""

    mcu: str = "SH7058"
    rom_size: int = SH7058_ROM_SIZE
    block_size: int = SH705X_BLOCK_SIZE
    transport_mode: str = "can"  # "can" | "kline"
    diag_tx_id: int = NISSAN_DIAG_TX_ID
    diag_rx_id: int = NISSAN_DIAG_RX_ID
    # Never hardcode bench-test kernel IDs (0x700/0x708); callers must supply captured/configured IDs.
    kernel_tx_id: int | None = None
    kernel_rx_id: int | None = None
    kline_target_addr: int = 0x10
    kline_source_addr: int = 0xFC
    read_chunk_size: int = 0x80
    # Nissan NCS CAN 0x23 uses 4B addr + 2B length without ALFID (see protocols/uds.py).
    read_use_alfid: bool = False
    read_alfid: int = 0x14
    security_level: int = 0x01
    seed_key_fn: Callable[[bytes], bytes] | None = None
    kernel_upload_fn: Callable[[Any], None] | None = None
    reset_after_write: bool = True
    post_reset_delay_s: float = 0.0
    timeout_s: float = 2.0
    keepalive_interval_s: float = 1.5
    hardware_qualified: bool = False


class NisprogFlashProvider:
    """``FlashProvider`` implementing Hitachi SH7058/SH7059 read-only dump and gated npkern RW."""

    provider_id = NISPROG_PROVIDER_ID
    display_name = "Hitachi SH7058/SH7059 (nisprog / npkern)"
    supported_ecus = ("SH7058", "SH7059", "VQ25HR", "VQ35HR", "VQ37VHR", "JK08A")

    def __init__(
        self,
        config: NisprogConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config if config is not None else NisprogConfig()
        self._clock = clock
        self._sleep = sleep

    def capabilities(self) -> FlashCapabilities:
        return FlashCapabilities(
            supports_read=True,
            supports_verify=True,
            supports_write=True,
            supports_block_write=True,
            supports_recovery=True,
            write_hardware_qualified=bool(self.config.hardware_qualified),
            read_only_default=True,
            supported_transports=("j2534", "python-can", "serial-kline"),
            expected_rom_sizes=(self.config.rom_size,) if self.config.rom_size > 0 else (),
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
        want_tx = self.config.diag_tx_id if tx_id is None else int(tx_id)
        want_rx = self.config.diag_rx_id if rx_id is None else int(rx_id)
        if isinstance(connection, IsoTpRequestClient):
            cur_tx = getattr(connection, "tx_id", None)
            cur_rx = getattr(connection, "rx_id", None)
            if cur_tx == want_tx and cur_rx == want_rx:
                return connection
            inner = getattr(connection, "connection", None) or getattr(connection, "_connection", None)
            if isinstance(inner, TransportConnection):
                return IsoTpRequestClient(
                    inner,
                    tx_id=want_tx,
                    rx_id=want_rx,
                    clock=self._clock,
                )
            raise ProtocolError(
                f"IsoTpRequestClient is bound to 0x{cur_tx or 0:X}/0x{cur_rx or 0:X}, "
                f"cannot route to 0x{want_tx:X}/0x{want_rx:X}"
            )
        if not isinstance(connection, TransportConnection):
            raise ProtocolError(
                f"nisprog requires a TransportConnection or IsoTpRequestClient, got {type(connection).__name__}"
            )
        return IsoTpRequestClient(
            connection,
            tx_id=want_tx,
            rx_id=want_rx,
            clock=self._clock,
        )

    def _kline_exchange(self, connection: Any, payload: bytes) -> bytes:
        if not isinstance(connection, TransportConnection):
            raise ProtocolError(
                f"K-Line mode requires a TransportConnection, got {type(connection).__name__}"
            )
        frame = _build_kline_frame(
            payload,
            target=self.config.kline_target_addr,
            source=self.config.kline_source_addr,
        )
        connection.write_bytes(frame)
        req_sid = payload[0]
        # Handle ISO 14230 NRC 0x78 (ResponsePending) loops.
        for _ in range(16):
            resp = _recv_kline_frame(connection, timeout_s=self.config.timeout_s, clock=self._clock)
            if len(resp) >= 3 and resp[0] == 0x7F and resp[1] == req_sid and resp[2] == 0x78:
                continue
            return resp
        raise ProtocolError(f"K-Line exceeded NRC 0x78 ResponsePending limit for SID 0x{req_sid:02X}")

    def _exchange(
        self,
        connection: Any,
        payload: bytes,
        *,
        client: IsoTpRequestClient | None = None,
    ) -> bytes:
        if self.config.transport_mode == "kline":
            return self._kline_exchange(connection, payload)
        eff_client = client if client is not None else self._client(connection)
        return eff_client.request(payload, timeout_s=self.config.timeout_s)

    def _enter_session(
        self,
        connection: Any,
        session: int,
        *,
        client: IsoTpRequestClient | None = None,
    ) -> None:
        resp = self._exchange(connection, bytes((SID_DIAG_SESSION, session & 0xFF)), client=client)
        if len(resp) < 2 or resp[0] != (SID_DIAG_SESSION + 0x40) or resp[1] != (session & 0xFF):
            raise ProtocolError(
                f"0x10 DiagnosticSessionControl (0x{session:02X}) rejected: {resp.hex()}"
            )

    def _maybe_keepalive(
        self,
        connection: Any,
        last_ka: float,
        *,
        client: IsoTpRequestClient | None = None,
        kernel_mode: bool = False,
    ) -> float:
        now = self._clock()
        if now - last_ka >= self.config.keepalive_interval_s:
            try:
                # Nissan NCS uses 0x3E 0x01; npkern uses 1-byte 0x3E.
                pdu = bytes((NPKERN_SID_TP,)) if kernel_mode else bytes((SID_TESTER_PRESENT, 0x01))
                self._exchange(connection, pdu, client=client)
            except Exception:
                pass
            return now
        return last_ka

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
        if self.config.seed_key_fn is None:
            raise ProtocolError(
                "0x27 SecurityAccess requires a verified target seed_key_fn in NisprogConfig (fail-closed)"
            )
        key = bytes(self.config.seed_key_fn(seed))
        expected_sub = (lvl + 1) & 0xFF
        key_resp = self._exchange(
            connection,
            bytes((SID_SECURITY_ACCESS, expected_sub)) + key,
            client=client,
        )
        if (
            len(key_resp) < 2
            or key_resp[0] != (SID_SECURITY_ACCESS + 0x40)
            or key_resp[1] != expected_sub
        ):
            raise ProtocolError(f"0x27 SecurityAccess key rejected: {key_resp.hex()}")

    def read_battery_voltage(self, connection: Any) -> float | None:
        fn = getattr(connection, "read_battery_voltage", None)
        if callable(fn):
            val = fn()
            return None if val is None else float(val)
        return None

    def identify_ecu(self, connection: Any) -> FlashEcuIdentity:
        client = self._client(connection) if self.config.transport_mode == "can" else None
        self._enter_session(connection, 0xC0, client=client)
        resp = self._exchange(connection, bytes((SID_READ_LOCAL_ID, 0x10)), client=client)
        if len(resp) < 3 or resp[0] != (SID_READ_LOCAL_ID + 0x40) or resp[1] != 0x10:
            raise ProtocolError(f"0x21 0x10 ECU identification failed: {resp.hex()}")
        ecu_id = resp[2:].decode("ascii", errors="ignore").strip("\x00 ")
        if not ecu_id:
            raise ProtocolError("0x21 0x10 returned empty ECU identifier")
        vbatt: float | None = None
        try:
            vbatt = self.read_battery_voltage(connection)
        except Exception:
            vbatt = None
        return FlashEcuIdentity(
            ecu_id=ecu_id,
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
        self._enter_session(connection, 0xC0, client=client)
        total = int(self.config.rom_size)
        if total <= 0:
            raise ProtocolError(f"configured rom_size must be positive, got {total}")
        max_chunk = 0xFF if self.config.read_use_alfid else 0xFFFF
        chunk_sz = max(1, min(max_chunk, int(self.config.read_chunk_size)))
        out = bytearray()
        last_ka = self._clock()
        for addr in range(0, total, chunk_sz):
            nbytes = min(chunk_sz, total - addr)
            last_ka = self._maybe_keepalive(connection, last_ka, client=client)
            if self.config.read_use_alfid:
                req = (
                    bytes((SID_READ_MEM_BY_ADDR, self.config.read_alfid & 0xFF))
                    + struct.pack(">IB", addr, nbytes)
                )
            else:
                # Nissan NCS CAN 6-byte 0x23 format: <0x23> <addr:4B> <len:2B>
                req = bytes((SID_READ_MEM_BY_ADDR,)) + struct.pack(">IH", addr, nbytes)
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

    def _npkern_verify_block(
        self,
        connection: Any,
        image: bytes,
        start: int,
        end: int,
        *,
        client: IsoTpRequestClient | None,
    ) -> bool:
        """Verify ``image[start:end]`` via ``npkern`` ``SID_CONF_CKS1`` (4 x 256 B chunks)."""
        group_bytes = NPKERN_ROMCRC_NUMCHUNKS * NPKERN_ROMCRC_CHUNKSIZE  # 1024 B
        if (start % group_bytes) != 0 or ((end - start) % group_bytes) != 0:
            raise ProtocolError(
                f"npkern SID_CONF_CKS1 requires 1024-byte aligned block range, got 0x{start:X}..0x{end:X}"
            )
        for off in range(start, end, group_bytes):
            chunk_no = off // NPKERN_ROMCRC_CHUNKSIZE
            crcs = [
                npkern_crc16_baad(
                    image[
                        off + i * NPKERN_ROMCRC_CHUNKSIZE : off + (i + 1) * NPKERN_ROMCRC_CHUNKSIZE
                    ]
                )
                for i in range(NPKERN_ROMCRC_NUMCHUNKS)
            ]
            req = bytes((NPKERN_SID_CONF, NPKERN_SID_CONF_CKS1)) + struct.pack(
                ">HHHHH", chunk_no & 0xFFFF, crcs[0], crcs[1], crcs[2], crcs[3]
            )
            resp = self._exchange(connection, req, client=client)
            if not resp or resp[0] != (NPKERN_SID_CONF + 0x40):
                return False
        return True

    def write_blocks(
        self,
        connection: Any,
        image: bytes,
        blocks: Sequence[int],
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        """Program selected SH705x erase blocks via bench-gated real ``npkern`` PDU protocol."""
        if not confirmed:
            return FlashResult(ok=False, detail="nisprog write rejected: confirmed=True required")
        if not self.config.hardware_qualified:
            return FlashResult(
                ok=False,
                detail="nisprog write blocked: bench hardware qualification is not enabled",
            )
        if int(self.config.block_size) <= 0:
            return FlashResult(
                ok=False,
                detail=f"nisprog write rejected: invalid block_size={self.config.block_size}",
            )
        if len(image) != self.config.rom_size:
            return FlashResult(
                ok=False,
                detail=f"image size {len(image)} != configured ROM size {self.config.rom_size}",
            )
        block_list = tuple(sorted({int(b) for b in blocks}))
        if not block_list:
            return FlashResult(ok=False, detail="nisprog write rejected: block list is empty")
        if any(b < 0 for b in block_list):
            return FlashResult(
                ok=False,
                detail=f"nisprog write rejected: negative block index in {block_list!r}",
            )
        if self.config.transport_mode == "can":
            if self.config.kernel_tx_id is None or self.config.kernel_rx_id is None:
                return FlashResult(
                    ok=False,
                    detail=(
                        "nisprog CAN kernel write requires explicit kernel_tx_id and kernel_rx_id "
                        "in NisprogConfig (no hardcoded 0x700/0x708 fallback)"
                    ),
                )

        diag_client = self._client(connection) if self.config.transport_mode == "can" else None
        # 1. Enter programming session + 0x27 SecurityAccess + optional custom kernel upload
        self._enter_session(connection, 0x85, client=diag_client)
        self._security_unlock(connection, client=diag_client)
        if self.config.kernel_upload_fn is not None:
            self.config.kernel_upload_fn(connection)

        kern_client = (
            self._client(
                connection,
                tx_id=self.config.kernel_tx_id,
                rx_id=self.config.kernel_rx_id,
            )
            if self.config.transport_mode == "can"
            else None
        )

        # 2. npkern initialization sequence: SID_STARTCOMM -> SID_FLREQ -> SIDFL_UNPROTECT
        sc_resp = self._exchange(connection, bytes((NPKERN_SID_STARTCOMM,)), client=kern_client)
        if not sc_resp or sc_resp[0] != (NPKERN_SID_STARTCOMM + 0x40):
            return FlashResult(ok=False, detail=f"npkern SID_STARTCOMM rejected: {sc_resp.hex()}")
        flreq_resp = self._exchange(connection, bytes((NPKERN_SID_FLREQ,)), client=kern_client)
        if not flreq_resp or flreq_resp[0] != (NPKERN_SID_FLREQ + 0x40):
            return FlashResult(ok=False, detail=f"npkern SID_FLREQ (0x34) rejected: {flreq_resp.hex()}")
        unp_resp = self._exchange(
            connection,
            bytes((NPKERN_SID_FLASH, NPKERN_SIDFL_UNPROTECT, (~NPKERN_SIDFL_UNPROTECT) & 0xFF)),
            client=kern_client,
        )
        if not unp_resp or unp_resp[0] != (NPKERN_SID_FLASH + 0x40):
            return FlashResult(ok=False, detail=f"npkern SIDFL_UNPROTECT rejected: {unp_resp.hex()}")

        block_size = int(self.config.block_size)
        total = len(image)
        written = 0
        for blk in block_list:
            start = blk * block_size
            end = min(total, start + block_size)
            if start >= total:
                continue
            if (end - start) % NPKERN_SIDFL_WB_DLEN != 0:
                return FlashResult(
                    ok=False,
                    bytes_transferred=written,
                    detail=f"block {blk} length {end - start} is not a multiple of {NPKERN_SIDFL_WB_DLEN} bytes",
                )
            # Erase block: <0xBC> <SIDFL_EB=0x01> <blockno>
            erase_resp = self._exchange(
                connection,
                bytes((NPKERN_SID_FLASH, NPKERN_SIDFL_EB, blk & 0xFF)),
                client=kern_client,
            )
            if not erase_resp or erase_resp[0] != (NPKERN_SID_FLASH + 0x40):
                return FlashResult(
                    ok=False,
                    bytes_transferred=written,
                    detail=f"block {blk} erase failed: {erase_resp.hex()}",
                )
            # Program block in strict 128-byte npkern SIDFL_WB frames:
            # <0xBC> <0x02> <A2 A1 A0> <D0..D127> <cks_add8(A2..D127)>
            for off in range(start, end, NPKERN_SIDFL_WB_DLEN):
                chunk = image[off : off + NPKERN_SIDFL_WB_DLEN]
                addr3 = bytes(((off >> 16) & 0xFF, (off >> 8) & 0xFF, off & 0xFF))
                body = addr3 + chunk
                cks = npkern_cks_add8(body)
                wreq = bytes((NPKERN_SID_FLASH, NPKERN_SIDFL_WB)) + body + bytes((cks,))
                wresp = self._exchange(connection, wreq, client=kern_client)
                if not wresp or wresp[0] != (NPKERN_SID_FLASH + 0x40):
                    return FlashResult(
                        ok=False,
                        bytes_transferred=written,
                        detail=f"block {blk} write failed at 0x{off:06X}: {wresp.hex()}",
                    )
                written += len(chunk)
                if on_progress is not None:
                    on_progress(min(total, off + len(chunk)), total)

            # Verify programmed block via npkern SID_CONF_CKS1 (CRC-16/BAAD over 4x256B chunks)
            if not self._npkern_verify_block(connection, image, start, end, client=kern_client):
                return FlashResult(
                    ok=False,
                    bytes_transferred=written,
                    detail=f"block {blk} npkern SID_CONF_CKS1 CRC-16/BAAD verification failed",
                )

        if self.config.reset_after_write:
            rst_resp = self._exchange(connection, bytes((NPKERN_SID_RESET,)), client=kern_client)
            if not rst_resp or rst_resp[0] != (NPKERN_SID_RESET + 0x40):
                return FlashResult(
                    ok=False,
                    bytes_transferred=written,
                    detail=f"npkern SID_RESET (0x11) rejected: {rst_resp.hex()}",
                )
            if self.config.post_reset_delay_s > 0:
                self._sleep(self.config.post_reset_delay_s)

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
        if int(self.config.block_size) <= 0:
            return FlashResult(
                ok=False,
                detail=f"nisprog write rejected: invalid block_size={self.config.block_size}",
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

    def verify_rom(
        self,
        connection: Any,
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
    "NPKERN_ROMCRC_CHUNKSIZE",
    "NPKERN_ROMCRC_NUMCHUNKS",
    "NPKERN_SIDFL_EB",
    "NPKERN_SIDFL_UNPROTECT",
    "NPKERN_SIDFL_WB",
    "NPKERN_SIDFL_WB_DLEN",
    "NPKERN_SID_CONF",
    "NPKERN_SID_CONF_CKS1",
    "NPKERN_SID_DUMP",
    "NPKERN_SID_FLASH",
    "NPKERN_SID_FLREQ",
    "NPKERN_SID_RECUID",
    "NPKERN_SID_RESET",
    "NPKERN_SID_STARTCOMM",
    "NPKERN_SID_TP",
    "NisprogConfig",
    "NisprogFlashPlugin",
    "NisprogFlashProvider",
    "SH7058_ROM_SIZE",
    "SH7059_ROM_SIZE",
    "SH705X_BLOCK_SIZE",
    "boot_crc16_reflected",
    "npkern_cks_add8",
    "npkern_crc16_baad",
]
