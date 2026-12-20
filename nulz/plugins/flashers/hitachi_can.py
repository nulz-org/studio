"""Hitachi SH7058/SH7059 Native CAN FlashProvider plugin for the workbench.

Thin adapter wrapping the standalone ``tools.hitachi_flasher`` suite
(``10 FB -> 0x23`` read, ``10 85 -> 34 81/82`` write & low-ROM recovery) into
the workbench ``FlashProvider`` and ``PluginHost`` contracts.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from pathlib import Path
import time
from typing import Any, Callable, Iterable, Iterator
import weakref

from tools.can_dashboard.flashing.types import FlashCapabilities, FlashEcuIdentity
from tools.can_dashboard.plugins.api import (
    PLUGIN_API_VERSION,
    FlashResult,
    PluginManifest,
)
from tools.can_dashboard.plugins.flashers.sh705x_geometry import (
    SH7058_ERASE_BLOCKS,
    SH7058_ROM_SIZE,
    SH7059_ERASE_BLOCKS,
    SH7059_ROM_SIZE,
    SH705X_BLOCK_SIZE,
)
from tools.can_dashboard.rom.checksums import ChecksumDomainStatus, ChecksumReport
from tools.can_dashboard.plugins.host import PluginContext
from tools.can_dashboard.protocols.base import (
    IsoTpRequestClient,
    NegativeResponseError,
    ProtocolError,
)
from tools.can_dashboard.transport.base import (
    TransportConnection,
    TransportError as DashboardTransportError,
)
from tools.can_dashboard.transport.isotp import IsoTpError, IsoTpTimeoutError
from tools.hitachi_flasher import (
    CAL_START,
    CODE_START,
    CandleLightIsoTpTransport,
    DEFAULT_RX_ID,
    DEFAULT_TX_ID,
    EEP_TOTAL_SIZE,
    EepKernelError,
    FlashCancelledError,
    FlashProtocolError,
    FlashSafetyViolationError,
    FlashWriteInterruptedError,
    HitachiCanFlasher,
    HitachiFlasherConfig,
    IsoTpTransport,
    PduTransport,
    RawCanBus,
    TransportDisconnectedError,
    TransportError as HitachiTransportError,
    TransportTimeoutError as HitachiTimeoutError,
    extract_gs_usb_device_from_python_can,
    probe_candlelight_isotp,
    recalc_dual_sum16,
    reboot_eeprom_kernel,
    run_eeprom_kernel_read,
    run_eeprom_kernel_write,
    verify_dual_sum16,
)

HITACHI_CAN_PLUGIN_ID = "hitachi_can_flash"
HITACHI_CAN_PROVIDER_ID = "hitachi.can_native"

# Auto mode uses 4 KiB blocks (0x1000) so:
# - blocks 0..7   == 0x00000..0x07FFF (protected low-ROM EB0..EB7 on both SH7058 and SH7059)
# - blocks 8..31  == 0x08000..0x1FFFF (calibrations EB8 -> fast 34 81 write)
# - blocks >= 32  == 0x20000..ROM_END (main code -> full 34 82 write)
# Explicit SH7058/SH7059 mode uses the exact non-uniform hardware erase blocks
# where blocks 0..7 are still EB0..EB7 and block 8 is EB8.
_AUTO_BLOCK_SIZE = 0x1000
_LOW_ROM_BLOCK_INDICES = frozenset(range(0, 8))
_EXPLICIT_CAL_BLOCK_INDICES = frozenset({8})
_AUTO_CAL_BLOCK_INDICES = frozenset(range(8, 32))


class _DashboardIsoTpAdapter:
    """Adapt dashboard ``IsoTpRequestClient`` to ``tools.hitachi_flasher.PduTransport``."""

    def __init__(self, client: IsoTpRequestClient) -> None:
        self._client = client

    def request(self, pdu: bytes, *, timeout_s: float = 2.0) -> bytes:
        try:
            return self._client.request(pdu, timeout_s=timeout_s)
        except IsoTpTimeoutError as exc:
            raise HitachiTimeoutError(str(exc)) from exc
        except NegativeResponseError as exc:
            # IsoTpRequestClient only raises NegativeResponseError when NRC 0x78 max_pending is exceeded.
            raise HitachiTimeoutError(str(exc)) from exc
        except ProtocolError as exc:
            cause = exc.__cause__
            if isinstance(cause, IsoTpTimeoutError) or "timeout" in str(exc).lower():
                raise HitachiTimeoutError(str(exc)) from exc
            if isinstance(cause, DashboardTransportError):
                raise TransportDisconnectedError(str(exc)) from exc
            raise HitachiTransportError(str(exc)) from exc
        except IsoTpError as exc:
            raise HitachiTransportError(str(exc)) from exc

    def flush(self) -> None:
        conn = getattr(self._client, "connection", None)
        flush_fn = getattr(conn, "flush", None)
        if callable(flush_fn):
            try:
                flush_fn()
            except Exception:
                pass


@dataclass(frozen=True)
class HitachiCanPluginConfig:
    """Configuration for ``HitachiCanFlashProvider``."""

    tx_id: int = DEFAULT_TX_ID
    rx_id: int = DEFAULT_RX_ID
    mcu: str = "auto"  # "auto" (SH7058 + SH7059), "SH7058" (1 MiB), or "SH7059" (1.5 MiB)
    hardware_qualified: bool = True  # bench-qualified on 23710-1ME3B (SH7059): read/EEPROM/34 81/34 82/recovery
    flasher: HitachiFlasherConfig = HitachiFlasherConfig()


class HitachiCanFlashProvider:
    """``FlashProvider`` exposing ``tools.hitachi_flasher`` inside ``FlashStateMachine``."""

    provider_id = HITACHI_CAN_PROVIDER_ID
    display_name = "Hitachi SH7058/SH7059 Native CAN Flasher"
    supported_ecus = (
        "Hitachi SH7058 CAN (1 MB)",
        "Hitachi SH7059 CAN (1.5 MB)",
    )

    def __init__(
        self,
        config: HitachiCanPluginConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config if config is not None else HitachiCanPluginConfig()
        self._clock = clock
        self._sleep = sleep
        self._last_read: tuple[weakref.ReferenceType[Any], bytes] | None = None

    def _mcu_mode(self) -> str:
        val = self.config.mcu.strip().upper()
        if val in ("SH7058", "SH7059"):
            return val
        return "AUTO"

    def capabilities(self) -> FlashCapabilities:
        mode = self._mcu_mode()
        if mode == "SH7058":
            erase_blocks = SH7058_ERASE_BLOCKS
            expected_sizes: tuple[int, ...] = (SH7058_ROM_SIZE,)
            block_size = SH705X_BLOCK_SIZE
        elif mode == "SH7059":
            erase_blocks = SH7059_ERASE_BLOCKS
            expected_sizes = (SH7059_ROM_SIZE,)
            block_size = SH705X_BLOCK_SIZE
        else:
            erase_blocks = ()
            expected_sizes = (SH7058_ROM_SIZE, SH7059_ROM_SIZE)
            block_size = _AUTO_BLOCK_SIZE
        return FlashCapabilities(
            supports_read=True,
            supports_verify=True,
            supports_write=True,
            supports_block_write=True,
            supports_recovery=True,
            write_hardware_qualified=bool(self.config.hardware_qualified),
            read_only_default=False,
            supported_transports=("python-can", "j2534"),
            expected_rom_sizes=expected_sizes,
            block_size=block_size,
            erase_blocks=erase_blocks,
            protected_prefix_bytes=CAL_START,
            self_verifying_write=True,
            notes=(
                "Native Hitachi CAN protocol (10 FB / 0x23 read, 10 85 / 34 81-82 write & low-ROM recovery)."
                if self.config.hardware_qualified
                else "Native Hitachi CAN protocol (read-only by default; bench hardware qualification required for live write)."
            ),
        )

    def _build_flasher(self, connection: Any) -> HitachiCanFlasher:
        if isinstance(connection, HitachiCanFlasher):
            return connection
        voltage_reader: Callable[[], float | None] | None = None
        if isinstance(connection, PduTransport):
            transport: PduTransport = connection
        elif isinstance(connection, IsoTpRequestClient):
            transport = _DashboardIsoTpAdapter(connection)
            read_vbatt = getattr(getattr(connection, "connection", None), "read_battery_voltage", None)
            if callable(read_vbatt):
                voltage_reader = read_vbatt
        elif isinstance(connection, TransportConnection):
            client = IsoTpRequestClient(
                connection,
                tx_id=int(self.config.tx_id),
                rx_id=int(self.config.rx_id),
                clock=self._clock,
                sleep=self._sleep,
            )
            transport = _DashboardIsoTpAdapter(client)
            read_vbatt = getattr(connection, "read_battery_voltage", None)
            if callable(read_vbatt):
                voltage_reader = read_vbatt
        elif isinstance(connection, RawCanBus):
            transport = IsoTpTransport(
                connection,
                tx_id=int(self.config.tx_id),
                rx_id=int(self.config.rx_id),
                clock=self._clock,
                sleep=self._sleep,
            )
        else:
            raise ProtocolError(
                f"Hitachi CAN flasher requires TransportConnection, IsoTpRequestClient, "
                f"PduTransport, or RawCanBus, got {type(connection).__name__}"
            )
        return HitachiCanFlasher(
            transport,
            config=self.config.flasher,
            clock=self._clock,
            sleep=self._sleep,
            voltage_reader=voltage_reader,
        )

    def _try_borrow_candlelight_isotp(
        self,
        connection: Any,
    ) -> tuple[CandleLightIsoTpTransport, Callable[[], float | None] | None] | None:
        """Borrow an exclusive open ``gs_usb`` USB handle for hardware ISO-TP.

        Caller must guarantee no concurrent CAN RX thread is polling ``connection``
        (enforced by ``FlashDialog`` via live-bus disconnect before flashing).
        """
        base_conn = getattr(connection, "connection", connection)
        # Never bypass software listen-only protection on gs_usb.
        if getattr(getattr(base_conn, "config", None), "listen_only", False):
            return None
        bus = getattr(base_conn, "bus", None)
        if bus is None:
            return None
        usb_dev = extract_gs_usb_device_from_python_can(bus)
        if usb_dev is None:
            return None
        raw_ch = getattr(bus, "channel", 0)
        bus_ch = raw_ch if isinstance(raw_ch, int) and raw_ch >= 0 else 0
        info = probe_candlelight_isotp(usb_dev, channel=bus_ch)
        if info is None:
            return None
        tx_id = int(getattr(connection, "tx_id", self.config.tx_id))
        rx_id = int(getattr(connection, "rx_id", self.config.rx_id))
        is_ext = bool(getattr(connection, "is_extended_id", False))
        hw_transport = CandleLightIsoTpTransport(
            usb_dev,
            info=info,
            channel=bus_ch,
            tx_id=tx_id,
            rx_id=rx_id,
            is_extended_id=is_ext,
            manage_bus=False,
            clock=self._clock,
        )
        voltage_reader: Callable[[], float | None] | None = None
        read_vbatt = getattr(base_conn, "read_battery_voltage", None)
        if callable(read_vbatt):
            voltage_reader = read_vbatt
        return hw_transport, voltage_reader

    @contextmanager
    def _open_flasher(self, connection: Any) -> Iterator[HitachiCanFlasher]:
        borrowed = self._try_borrow_candlelight_isotp(connection)
        if borrowed is not None:
            hw_transport, voltage_reader = borrowed
            try:
                yield HitachiCanFlasher(
                    hw_transport,
                    config=self.config.flasher,
                    clock=self._clock,
                    sleep=self._sleep,
                    voltage_reader=voltage_reader,
                )
            finally:
                hw_transport.close()
            return
        yield self._build_flasher(connection)

    def _wrap_progress(
        self,
        on_progress: Callable[[int, int], None] | None,
        *,
        skip_erase_polls: bool = False,
    ) -> Callable[[int, int, str], None] | None:
        if on_progress is None:
            return None

        def _cb(done: int, total: int, _msg: str) -> None:
            # FlashStateMachine already sets state="erasing" before calling write_rom/write_blocks/recover_ecu;
            # forwarding synthetic (0, 1) erase-poll progress would prematurely flip the UI into "writing (0/1 bytes)".
            if skip_erase_polls and done == 0 and total <= 1:
                return
            on_progress(done, total)

        return _cb

    def identify_ecu(self, connection: Any) -> FlashEcuIdentity:
        with self._open_flasher(connection) as flasher:
            ident = flasher.identify()
        extra: dict[str, str] = {}
        if ident.cal_id:
            extra["cal_id"] = ident.cal_id
        if ident.hw_id:
            extra["hw_id"] = ident.hw_id
        if ident.key32_5fe0 is not None:
            extra["key32_5fe0"] = f"0x{ident.key32_5fe0:08X}"
        if ident.sec27_c_ners is not None:
            extra["sec27_c_ners"] = f"0x{ident.sec27_c_ners:04X}"
        mode = self._mcu_mode()
        fallback_mcu = "" if mode == "AUTO" else mode
        return FlashEcuIdentity(
            ecu_id=ident.part_number or ident.rom_id,
            rom_id=ident.rom_id,
            mcu=ident.mcu or fallback_mcu,
            rom_size=ident.rom_size,
            protocol="hitachi-can-native",
            battery_voltage=ident.battery_voltage_v,
            in_bootloader=ident.in_bootloader,
            extra=extra,
        )

    def read_rom(
        self,
        connection: Any,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> bytes:
        with self._open_flasher(connection) as flasher:
            data = flasher.read_rom(on_progress=self._wrap_progress(on_progress))
        try:
            self._last_read = (weakref.ref(connection), data)
        except TypeError:
            self._last_read = None
        return data

    def _matching_reference(self, connection: Any, image_len: int) -> bytes | None:
        if self._last_read is None:
            return None
        conn_ref, data = self._last_read
        if conn_ref() is connection and len(data) == image_len:
            return data
        return None

    def prime_reference(self, connection: Any, reference_image: bytes | bytearray) -> None:
        """Bind a caller-supplied baseline ROM image for fast cal-only diff writes."""
        try:
            self._last_read = (weakref.ref(connection), bytes(reference_image))
        except TypeError:
            self._last_read = None

    @staticmethod
    def _compose_progress_cb(
        on_progress: Callable[[int, int], None] | None,
        on_status: Callable[[int, int, str], None] | None,
    ) -> Callable[[int, int, str], None] | None:
        if on_progress is None and on_status is None:
            return None

        def _cb(done: int, total: int, msg: str) -> None:
            if on_status is not None:
                on_status(done, total, msg)
            if on_progress is not None:
                on_progress(done, total)

        return _cb

    def read_eeprom(
        self,
        connection: Any,
        *,
        on_progress: Callable[[int, int], None] | None = None,
        on_status: Callable[[int, int, str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        use_ram_kernel: bool = True,
        auto_reboot: bool = True,
    ) -> bytes:
        cb = self._compose_progress_cb(on_progress, on_status)
        with self._open_flasher(connection) as flasher:
            if use_ram_kernel:
                rep = run_eeprom_kernel_read(
                    flasher,
                    on_progress=cb,
                    cancel_check=cancel_check,
                    clock=self._clock,
                    sleep=self._sleep,
                    auto_reboot=auto_reboot,
                )
                return rep.data
            return flasher.read_eeprom(on_progress=cb, cancel_check=cancel_check)

    def write_eeprom(
        self,
        connection: Any,
        image: bytes | bytearray,
        *,
        confirmed: bool = False,
        backup_path: Path | str | None = None,
        only_changed_pages: bool = True,
        auto_reboot: bool = False,
        on_status: Callable[[int, int, str], None] | None = None,
        on_stage: Callable[[str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> FlashResult:
        if not confirmed:
            return FlashResult(
                ok=False,
                detail="Hitachi CAN EEPROM write rejected: confirmed=True required.",
                ecu_modified=False,
            )
        target = bytes(image)
        if len(target) != EEP_TOTAL_SIZE:
            return FlashResult(
                ok=False,
                detail=f"Hitachi CAN EEPROM write rejected: image must be {EEP_TOTAL_SIZE} bytes, got {len(target)}.",
                ecu_modified=False,
            )
        if backup_path is not None:
            bkp = Path(backup_path)
            if bkp.exists() or bkp.is_symlink():
                return FlashResult(
                    ok=False,
                    detail=f"Hitachi CAN EEPROM write rejected: backup path already exists ({bkp}).",
                    ecu_modified=False,
                )

        try:
            with self._open_flasher(connection) as flasher:
                wrep, cur_rep, saved_bkp = run_eeprom_kernel_write(
                    flasher,
                    target,
                    backup_path=backup_path,
                    only_changed_pages=only_changed_pages,
                    on_progress=on_status,
                    on_stage=on_stage,
                    cancel_check=cancel_check,
                    clock=self._clock,
                    sleep=self._sleep,
                    auto_reboot=auto_reboot,
                )
            bkp_note = (
                f"; pre-write backup saved to {saved_bkp} (SHA-256: {cur_rep.sha256[:12]})"
                if saved_bkp is not None
                else f"; pre-write EEPROM SHA-256: {cur_rep.sha256[:12]}"
            )
            reboot_note = (
                "; ECU rebooted via WDT"
                if auto_reboot
                else "; RAM-kernel kept active (use Reboot ECU when finished)"
            )
            return FlashResult(
                ok=True,
                bytes_transferred=wrep.bytes_written,
                sha256=wrep.sha256,
                detail=(
                    f"Hitachi CAN EEPROM write complete ({wrep.pages_written} page(s) written, "
                    f"{wrep.pages_skipped} skipped, CRC-16: 0x{wrep.crc16_ecu:04X}, "
                    f"SHA-256: {wrep.sha256[:12]}, {wrep.elapsed_s:.2f}s{bkp_note}{reboot_note})."
                ),
                ecu_modified=wrep.pages_written > 0,
            )
        except (
            EepKernelError,
            FlashSafetyViolationError,
            FlashWriteInterruptedError,
            FlashCancelledError,
            FlashProtocolError,
            HitachiTransportError,
            ProtocolError,
            FileExistsError,
            ValueError,
            OSError,
        ) as exc:
            return FlashResult(ok=False, detail=str(exc))

    def reboot_ecu(
        self,
        connection: Any,
        *,
        on_progress: Callable[[int, int, str], None] | None = None,
    ) -> FlashResult:
        """Explicitly reboot the ECU out of RAM-kernel / bootloader back to application."""
        try:
            with self._open_flasher(connection) as flasher:
                method, ident = reboot_eeprom_kernel(
                    flasher,
                    on_progress=on_progress,
                    clock=self._clock,
                    sleep=self._sleep,
                )
            method_label = "WDT 0xA7" if method == "ram_kernel_wdt" else "session 10 81"
            if ident is not None:
                parts = []
                if ident.rom_id:
                    parts.append(f"ROM ID: {ident.rom_id}")
                if ident.part_number:
                    parts.append(f"Part: {ident.part_number}")
                if ident.battery_voltage_v is not None:
                    parts.append(f"{ident.battery_voltage_v:.2f} V")
                info = f" ({', '.join(parts)})" if parts else ""
                mode = "bootloader" if ident.in_bootloader else "application"
                return FlashResult(
                    ok=True,
                    detail=f"ECU rebooted into {mode} via {method_label}{info}.",
                    ecu_modified=False,
                )
            return FlashResult(
                ok=True,
                detail=f"ECU reboot command sent via {method_label} (re-identify to confirm application mode).",
                ecu_modified=False,
            )
        except (
            EepKernelError,
            FlashProtocolError,
            HitachiTransportError,
            ProtocolError,
        ) as exc:
            return FlashResult(ok=False, detail=str(exc), ecu_modified=False)

    def verify_image_checksums(self, image: bytes | bytearray) -> ChecksumReport | None:
        """Verify Hitachi bootloader dual-SUM16 checksums (0x8200 / 0x20000) without a RomDefinition."""
        raw = bytes(image)
        if len(raw) <= CODE_START + 2 or len(raw) % 2 != 0:
            return None
        rep = verify_dual_sum16(raw)
        return ChecksumReport(
            layout_key="hitachi_dual_sum16",
            domains=(
                ChecksumDomainStatus(
                    key="sum16_a",
                    kind="sum16",
                    field=CAL_START,
                    stored=rep.cal_stored,
                    calculated=rep.cal_calculated,
                ),
                ChecksumDomainStatus(
                    key="sum16_b",
                    kind="sum16",
                    field=CODE_START,
                    stored=rep.code_stored,
                    calculated=rep.code_calculated,
                ),
            ),
        )

    def recalculate_image_checksums(self, image: bytes | bytearray) -> bytes:
        """Recalculate Hitachi bootloader dual-SUM16 checksums (0x8200 / 0x20000) in memory."""
        ba = bytearray(image)
        recalc_dual_sum16(ba)
        return bytes(ba)

    def verify_rom(
        self,
        connection: Any,
        image: bytes,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        if not image:
            return FlashResult(
                ok=False,
                detail="Hitachi CAN ROM verify rejected: image is empty.",
            )
        img = bytes(image)
        ecu_bytes = self.read_rom(connection, on_progress=on_progress)
        ecu_sha = hashlib.sha256(ecu_bytes).hexdigest()
        img_sha = hashlib.sha256(img).hexdigest()
        if ecu_bytes == img:
            return FlashResult(
                ok=True,
                bytes_transferred=len(ecu_bytes),
                sha256=ecu_sha,
                detail=f"Hitachi CAN ROM verified (SHA-256: {ecu_sha[:12]}).",
            )
        if (
            len(ecu_bytes) == len(img)
            and len(img) > CAL_START
            and ecu_bytes[CAL_START:] == img[CAL_START:]
        ):
            writable_sha = hashlib.sha256(ecu_bytes[CAL_START:]).hexdigest()
            return FlashResult(
                ok=True,
                bytes_transferred=len(ecu_bytes),
                sha256=ecu_sha,
                detail=(
                    f"Hitachi CAN writable flash [0x{CAL_START:X}..end] verified "
                    f"(SHA-256: {writable_sha[:12]}; immutable low-ROM < 0x{CAL_START:X} differs)."
                ),
            )
        return FlashResult(
            ok=False,
            bytes_transferred=len(ecu_bytes),
            sha256=ecu_sha,
            detail=f"Hitachi CAN ROM mismatch: ecu={ecu_sha[:12]} image={img_sha[:12]}",
        )

    def write_rom(
        self,
        connection: Any,
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        if not confirmed:
            return FlashResult(
                ok=False,
                detail="Hitachi CAN write rejected: confirmed=True required.",
                ecu_modified=False,
            )
        ref = self._matching_reference(connection, len(image))
        wrote_ok = False
        try:
            with self._open_flasher(connection) as flasher:
                rep = flasher.write_rom(
                    image,
                    reference_image=ref,
                    on_progress=self._wrap_progress(on_progress, skip_erase_polls=True),
                )
            wrote_ok = bool(rep.ok)
            return FlashResult(
                ok=rep.ok,
                bytes_transferred=rep.bytes_written,
                sha256=rep.sha256,
                detail=rep.detail,
                ecu_modified=True if rep.bytes_written > 0 else False,
            )
        except (FlashSafetyViolationError, FlashCancelledError) as exc:
            return FlashResult(ok=False, detail=str(exc), ecu_modified=False)
        except FlashWriteInterruptedError as exc:
            return FlashResult(
                ok=False,
                bytes_transferred=exc.bytes_written,
                detail=str(exc),
                ecu_modified=True,
            )
        except (
            FlashProtocolError,
            HitachiTransportError,
            ProtocolError,
        ) as exc:
            return FlashResult(ok=False, detail=str(exc), ecu_modified=False)
        finally:
            if wrote_ok:
                self.prime_reference(connection, image)
            else:
                self._last_read = None

    def write_blocks(
        self,
        connection: Any,
        image: bytes,
        blocks: Iterable[int],
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        if not confirmed:
            return FlashResult(
                ok=False,
                detail="Hitachi CAN block write rejected: confirmed=True required.",
                ecu_modified=False,
            )
        if not image:
            return FlashResult(
                ok=False,
                detail="Hitachi CAN block write rejected: image is empty.",
                ecu_modified=False,
            )
        block_set = {int(b) for b in blocks}
        if not block_set:
            return FlashResult(
                ok=True,
                bytes_transferred=0,
                sha256=hashlib.sha256(image).hexdigest(),
                detail="No differing erase blocks to write.",
                ecu_modified=False,
            )
        caps = self.capabilities()
        total_blocks = len(caps.erase_blocks) if caps.erase_blocks else (len(image) // _AUTO_BLOCK_SIZE)
        if total_blocks <= 0:
            return FlashResult(
                ok=False,
                detail=(
                    f"Hitachi CAN block write rejected: image size 0x{len(image):X} "
                    "is too small for block addressing."
                ),
                ecu_modified=False,
            )
        invalid_blocks = sorted(b for b in block_set if b < 0 or b >= total_blocks)
        if invalid_blocks:
            return FlashResult(
                ok=False,
                detail=(
                    f"Hitachi CAN block write rejected: out-of-range block indices "
                    f"{invalid_blocks} (valid range 0..{total_blocks - 1})."
                ),
                ecu_modified=False,
            )
        if block_set & _LOW_ROM_BLOCK_INDICES:
            return FlashResult(
                ok=False,
                detail=(
                    f"Hitachi CAN block write rejected: blocks {sorted(block_set & _LOW_ROM_BLOCK_INDICES)} "
                    "overlap protected low-ROM [0x0000..0x7FFF]."
                ),
                ecu_modified=False,
            )

        ref = self._matching_reference(connection, len(image))
        cal_blocks = (
            _AUTO_CAL_BLOCK_INDICES
            if self._mcu_mode() == "AUTO"
            else _EXPLICIT_CAL_BLOCK_INDICES
        )
        wrote_ok = False
        try:
            with self._open_flasher(connection) as flasher:
                if block_set <= cal_blocks and ref is not None:
                    rep = flasher.write_calibrations(
                        image,
                        reference_image=ref,
                        on_progress=self._wrap_progress(on_progress, skip_erase_polls=True),
                    )
                else:
                    rep = flasher.write_rom(
                        image,
                        reference_image=ref,
                        on_progress=self._wrap_progress(on_progress, skip_erase_polls=True),
                    )
            wrote_ok = bool(rep.ok)
            return FlashResult(
                ok=rep.ok,
                bytes_transferred=rep.bytes_written,
                sha256=rep.sha256,
                detail=rep.detail,
                ecu_modified=True if rep.bytes_written > 0 else False,
            )
        except (FlashSafetyViolationError, FlashCancelledError) as exc:
            return FlashResult(ok=False, detail=str(exc), ecu_modified=False)
        except FlashWriteInterruptedError as exc:
            return FlashResult(
                ok=False,
                bytes_transferred=exc.bytes_written,
                detail=str(exc),
                ecu_modified=True,
            )
        except (
            FlashProtocolError,
            HitachiTransportError,
            ProtocolError,
        ) as exc:
            return FlashResult(ok=False, detail=str(exc), ecu_modified=False)
        finally:
            if wrote_ok:
                self.prime_reference(connection, image)
            else:
                self._last_read = None

    def recover_ecu(
        self,
        connection: Any,
        backup_image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        if not confirmed:
            return FlashResult(
                ok=False,
                detail="Hitachi CAN recovery rejected: confirmed=True required.",
                ecu_modified=False,
            )
        wrote_ok = False
        try:
            with self._open_flasher(connection) as flasher:
                rep = flasher.recover_ecu(
                    backup_image,
                    on_progress=self._wrap_progress(on_progress, skip_erase_polls=True),
                )
            wrote_ok = bool(rep.ok)
            return FlashResult(
                ok=rep.ok,
                bytes_transferred=rep.bytes_written,
                sha256=rep.sha256,
                detail=rep.detail,
                ecu_modified=True if rep.bytes_written > 0 else False,
            )
        except (FlashSafetyViolationError, FlashCancelledError) as exc:
            return FlashResult(ok=False, detail=str(exc), ecu_modified=False)
        except FlashWriteInterruptedError as exc:
            return FlashResult(
                ok=False,
                bytes_transferred=exc.bytes_written,
                detail=str(exc),
                ecu_modified=True,
            )
        except (
            FlashProtocolError,
            HitachiTransportError,
            ProtocolError,
        ) as exc:
            return FlashResult(ok=False, detail=str(exc), ecu_modified=False)
        finally:
            if wrote_ok:
                self.prime_reference(connection, backup_image)
            else:
                self._last_read = None


class HitachiCanFlashPlugin:
    """Built-in Hitachi SH7058/SH7059 Native CAN flasher plugin."""

    manifest = PluginManifest(
        plugin_id=HITACHI_CAN_PLUGIN_ID,
        name="Hitachi SH7058/SH7059 Native CAN Flasher",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        description=(
            "Native Hitachi SH7058/SH7059 CAN flasher (10 FB / 0x23 ROM read, "
            "10 FA RAM-kernel Serial EEPROM read & write, 10 85 / 34 81-82 full & "
            "calibration-only write, low-ROM recovery)."
        ),
        author="Workbench",
        capabilities=("flasher",),
        builtin=True,
        source="builtin",
    )

    def __init__(self, config: HitachiCanPluginConfig | None = None) -> None:
        self.provider = HitachiCanFlashProvider(config=config)

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_flash(self.provider)


__all__ = [
    "HITACHI_CAN_PLUGIN_ID",
    "HITACHI_CAN_PROVIDER_ID",
    "HitachiCanFlashPlugin",
    "HitachiCanFlashProvider",
    "HitachiCanPluginConfig",
]
