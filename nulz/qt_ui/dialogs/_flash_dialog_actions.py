"""UI button flows, settings/target helpers, and signal cleanup for FlashDialog."""

from __future__ import annotations

import contextlib
import datetime as dt
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from nulz_studio_sdk.flashing import FlashWriteConstraints
from nulz_studio_sdk.rom_overlays import RomImageResolution
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

from nulz.flashing import (
    FlashOperation,
    FlashPolicy,
    FlashStateMachine,
    default_readback_filename,
    provider_capabilities,
    sanitize_filename_segment,
)
from nulz.flashing.engine import _format_size
from nulz.qt_ui.dialogs._flash_confirm_dialogs import (
    _UNSET,
    _VBAT_HARD_FLOOR_V,
    _FlashWorkerSignals,
)
from nulz.qt_ui.dialogs._flash_dialog_builder import (
    execute_confirmed_write,
    reconcile_dialog_rom_target,
)
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
from nulz.qt_ui.services import QtDialogService, resolve_dialog_service
from nulz.rom.defs import RomDefinition
from nulz.rom.engine import MAX_ROM_IMAGE_BYTES, RomSession, safe_read_file_bytes

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtWidgets import (
        QComboBox,
        QDialogButtonBox,
        QFrame,
        QLabel,
        QLineEdit,
        QPlainTextEdit,
        QProgressBar,
        QPushButton,
        QWidget,
    )

    from nulz.flashing import (
        FlashEcuIdentity,
        FlashSessionOutcome,
        FlashState,
    )
    from nulz.plugins.api import FlashProvider
    from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
    from nulz.qt_ui.services import DialogService
    from nulz.rom.checksums import ChecksumReport
    from nulz.rom.defs import RomSupersession


class FlashDialogFields:
    """Typed attribute declarations shared across FlashDialog helper modules."""

    _bus_banner: QWidget
    bus_conflict_label: QLabel
    disconnect_bus_btn: QPushButton
    ecu_status_frame: QFrame
    ecu_id_badge: QLabel
    ecu_boot_badge: QLabel
    ecu_vbat_badge: QLabel
    settings_btn: QPushButton
    provider_combo: QComboBox
    kline_baud_label: QLabel
    kline_baud_combo: QComboBox
    connection_summary_label: QLabel
    image_path_edit: QLineEdit
    browse_image_btn: QPushButton
    view_diff_btn: QPushButton
    rom_status_label: QLabel
    check_size_badge: QLabel
    check_checksum_badge: QLabel
    check_id_badge: QLabel
    fix_checksums_btn: QPushButton
    supersession_detail_label: QLabel
    identify_btn: QPushButton
    read_btn: QPushButton
    write_btn: QPushButton
    recover_btn: QPushButton
    read_eeprom_btn: QPushButton
    write_eeprom_btn: QPushButton
    reboot_ecu_btn: QPushButton
    verify_btn: QPushButton
    compare_btn: QPushButton
    open_readback_btn: QPushButton
    abort_btn: QPushButton
    clear_log_btn: QPushButton
    _close_box: QDialogButtonBox
    close_btn: QPushButton
    state_label: QLabel
    progress_bar: QProgressBar
    log_box: QPlainTextEdit
    _detected_supersession: RomSupersession | None
    _supersession_detail: str
    _last_rom_id_mismatch: bool
    _last_ecu_rom_id: str
    _last_target_rom_id: str
    _target_image: bytes
    _reference_image: bytes | None
    _rom_definition: RomDefinition | None
    _target_resolution: RomImageResolution | None
    _rom_definition_by_id: Callable[[str], RomDefinition | None] | None
    _rom_image_resolver: (
        Callable[[bytes], tuple[RomDefinition | None, RomImageResolution | None]] | None
    )
    _target_label: str
    _target_dirty: bool
    _target_mirror_mismatches: int
    _last_read_bytes: bytes | None
    _last_read_path: Path | None
    _ecu_baseline_bytes: bytes | None
    _active_write_image: bytes | None
    _last_identity: FlashEcuIdentity | None
    _last_voltage: float | None
    _op_live_vbat: float | None
    _active_provider_id: str
    _last_outcome: FlashSessionOutcome | None
    _checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None
    _last_checksum_valid: bool
    _last_checksum_source: str
    _last_checksum_text: str
    _last_checksum_blocker: str
    _last_size_ok: bool
    _last_size_blocker: str
    _last_rom_id_warning: str
    _last_rom_id_blocker: str
    _transfer_state: FlashState | None
    _transfer_started_at: float
    _transfer_start_bytes: int
    _closed: bool
    _signals_cleaned: bool
    _defer_signal_delete: bool
    _worker_running: bool
    _signal_lock: threading.Lock
    _last_emitted_state: tuple[FlashState, bool] | None
    _last_progress_emit: tuple[FlashState, float, int | None, float | None] | None
    _last_progress_state: FlashState | None
    _last_progress_block: int | None
    _last_logged_progress_block: int | None
    _last_progress_log_line: str
    _operation_active: bool
    _current_state: FlashState
    _op_seq: int
    _worker_thread: threading.Thread | None
    _cancel_event: threading.Event | None
    _pending_op_seq: int | None
    _pending_result: object
    _pending_done: bool
    _last_start_error: str
    _signals: _FlashWorkerSignals
    _machine: FlashStateMachine


def _resolve_dialog_rom_target(
    dlg: FlashDialog,
    data: bytes,
    *,
    log_errors: bool = False,
) -> tuple[RomDefinition | None, RomImageResolution | None]:
    if not data:
        return None, None
    if dlg._rom_image_resolver is not None:  # noqa: SLF001
        try:
            defn, res = dlg._rom_image_resolver(data)  # noqa: SLF001
            return (
                defn if isinstance(defn, RomDefinition) else None,
                res if isinstance(res, RomImageResolution) else None,
            )
        except Exception as exc:  # noqa: BLE001
            if log_errors:
                dlg._append_log(f"ROM definition resolver error: {exc}")  # noqa: SLF001
            return None, None
    if dlg._rom_definition_resolver is not None:  # noqa: SLF001
        try:
            defn = dlg._rom_definition_resolver(data)  # noqa: SLF001
            return (defn if isinstance(defn, RomDefinition) else None), None
        except Exception as exc:  # noqa: BLE001
            if log_errors:
                dlg._append_log(f"ROM definition resolver error: {exc}")  # noqa: SLF001
            return None, None
    return None, None


def safe_resolve_dialog_definition(dlg: FlashDialog, data: bytes) -> RomDefinition | None:
    defn, _res = _resolve_dialog_rom_target(dlg, data, log_errors=True)
    return defn


def init_flash_rom_state(  # noqa: PLR0913
    dlg: FlashDialog,
    *,
    active_rom_bytes: bytes | None,
    active_rom_original_bytes: bytes | None,
    active_rom_definition: RomDefinition | None,
    active_rom_resolution: RomImageResolution | None = None,
    active_rom_write_constraints: FlashWriteConstraints | None = None,
    active_rom_path: Path | None = None,
    active_rom_session: RomSession | None,
    active_rom_label: str,
    active_rom_dirty: bool,
    active_rom_mirror_mismatches: int,
) -> None:
    dlg._detected_supersession = None  # noqa: SLF001
    dlg._supersession_detail = ""  # noqa: SLF001
    dlg._last_rom_id_mismatch = False  # noqa: SLF001
    dlg._last_ecu_rom_id = ""  # noqa: SLF001
    dlg._last_target_rom_id = ""  # noqa: SLF001
    dlg._target_write_constraints = active_rom_write_constraints  # noqa: SLF001
    dlg._builder_write_constraints = active_rom_write_constraints  # noqa: SLF001
    dlg._effective_requires_full_write = bool(  # noqa: SLF001
        active_rom_write_constraints is not None
        and active_rom_write_constraints.requires_full_write
    )
    dlg._effective_full_write_reason = (  # noqa: SLF001
        active_rom_write_constraints.full_write_reason
        if active_rom_write_constraints is not None
        else ""
    )
    dlg._last_write_constraints_error = ""  # noqa: SLF001
    dlg._target_path = active_rom_path  # noqa: SLF001
    dlg._prefer_readback_for_builder = False  # noqa: SLF001
    dlg._pending_open_in_editor = None  # noqa: SLF001
    if active_rom_bytes is None and active_rom_session is not None:
        active_rom_bytes = bytes(active_rom_session.working)
    if active_rom_original_bytes is None and active_rom_session is not None:
        active_rom_original_bytes = bytes(active_rom_session.stock_bytes)
    if active_rom_definition is None and active_rom_session is not None:
        active_rom_definition = active_rom_session.definition
    if active_rom_resolution is None and active_rom_session is not None:
        active_rom_resolution = active_rom_session.resolution
    dlg._target_image = bytes(active_rom_bytes) if active_rom_bytes is not None else b""  # noqa: SLF001
    dlg._reference_image = (  # noqa: SLF001
        bytes(active_rom_original_bytes)
        if active_rom_original_bytes is not None and active_rom_original_bytes
        else None
    )
    dlg._rom_definition = active_rom_definition  # noqa: SLF001
    dlg._target_resolution = active_rom_resolution  # noqa: SLF001
    dlg._target_label = active_rom_label  # noqa: SLF001
    dlg._target_dirty = bool(active_rom_dirty)  # noqa: SLF001
    dlg._target_mirror_mismatches = int(active_rom_mirror_mismatches)  # noqa: SLF001
    if dlg._target_image and dlg._rom_definition is None:  # noqa: SLF001
        resolved_def, resolved_res = _resolve_dialog_rom_target(dlg, dlg._target_image)  # noqa: SLF001
        dlg._rom_definition, dlg._target_resolution = reconcile_dialog_rom_target(  # noqa: SLF001
            resolved_def,
            resolved_res,
            dlg._target_resolution,  # noqa: SLF001
            definition_lookup=dlg._rom_definition_by_id,  # noqa: SLF001
        )

    dlg._last_read_bytes = None  # noqa: SLF001
    dlg._last_read_path = None  # noqa: SLF001
    dlg._ecu_baseline_bytes = None  # noqa: SLF001
    dlg._active_write_image = None  # noqa: SLF001
    dlg._last_identity = None  # noqa: SLF001
    dlg._last_voltage = None  # noqa: SLF001
    dlg._op_live_vbat = None  # noqa: SLF001
    dlg._active_provider_id = ""  # noqa: SLF001
    dlg._last_outcome = None  # noqa: SLF001
    dlg._checksum_verifier = None  # noqa: SLF001
    dlg._last_checksum_valid = True  # noqa: SLF001
    dlg._last_checksum_source = ""  # noqa: SLF001
    dlg._last_checksum_text = "Checksums: --"  # noqa: SLF001
    dlg._last_checksum_blocker = ""  # noqa: SLF001
    dlg._last_size_ok = True  # noqa: SLF001
    dlg._last_size_blocker = ""  # noqa: SLF001
    dlg._last_rom_id_warning = ""  # noqa: SLF001
    dlg._last_rom_id_blocker = ""  # noqa: SLF001


def init_flash_worker_state(dlg: FlashDialog) -> None:
    dlg._transfer_state = None  # noqa: SLF001
    dlg._transfer_started_at = 0.0  # noqa: SLF001
    dlg._transfer_start_bytes = 0  # noqa: SLF001
    dlg._closed = False  # noqa: SLF001
    dlg._signals_cleaned = False  # noqa: SLF001
    dlg._defer_signal_delete = False  # noqa: SLF001
    dlg._worker_running = False  # noqa: SLF001
    dlg._signal_lock = threading.Lock()  # noqa: SLF001
    dlg._last_emitted_state = None  # noqa: SLF001
    dlg._last_progress_emit = None  # noqa: SLF001
    dlg._last_progress_state = None  # noqa: SLF001
    dlg._last_progress_block = None  # noqa: SLF001
    dlg._last_logged_progress_block = None  # noqa: SLF001
    dlg._last_progress_log_line = ""  # noqa: SLF001
    dlg._operation_active = False  # noqa: SLF001
    dlg._current_state = "idle"  # noqa: SLF001
    dlg._op_seq = 0  # noqa: SLF001
    dlg._worker_thread = None  # noqa: SLF001
    dlg._cancel_event = None  # noqa: SLF001
    dlg._pending_op_seq = None  # noqa: SLF001
    dlg._pending_result = None  # noqa: SLF001
    dlg._pending_done = False  # noqa: SLF001
    dlg._last_start_error = ""  # noqa: SLF001

    sigs = _FlashWorkerSignals()
    dlg._signals = sigs  # noqa: SLF001
    sigs.state_changed.connect(dlg._handle_state_changed, Qt.ConnectionType.QueuedConnection)  # noqa: SLF001
    sigs.progress.connect(dlg._handle_progress, Qt.ConnectionType.QueuedConnection)  # noqa: SLF001
    sigs.op_finished.connect(dlg._handle_op_finished, Qt.ConnectionType.QueuedConnection)  # noqa: SLF001
    sigs.identify_finished.connect(
        dlg._handle_identify_finished,  # noqa: SLF001
        Qt.ConnectionType.QueuedConnection,
    )
    sigs.eeprom_finished.connect(dlg._handle_eeprom_finished, Qt.ConnectionType.QueuedConnection)  # noqa: SLF001
    sigs.eeprom_write_finished.connect(
        dlg._handle_eeprom_write_finished,  # noqa: SLF001
        Qt.ConnectionType.QueuedConnection,
    )
    sigs.reboot_finished.connect(dlg._handle_reboot_finished, Qt.ConnectionType.QueuedConnection)  # noqa: SLF001

    dlg._machine = FlashStateMachine(  # noqa: SLF001
        checksum_registry=dlg._checksum_registry,  # noqa: SLF001
        on_state_change=dlg._on_machine_state_change_threadsafe,  # noqa: SLF001
    )


def bus_conflict_reason(dlg: FlashDialog, prov: FlashProvider | None = None) -> str:
    if dlg._live_bus_conflict_provider is None:  # noqa: SLF001
        return ""
    eff_prov = prov if prov is not None else dlg.selected_provider()
    if eff_prov is not None and provider_capabilities(eff_prov).supported_transports == (
        "simulated",
    ):
        return ""
    try:
        return str(dlg._live_bus_conflict_provider() or "").strip()  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        return f"unable to verify live bus state ({exc})"


def refresh_bus_conflict_banner(dlg: FlashDialog, *, reason: str | None = None) -> None:
    eff_reason = bus_conflict_reason(dlg) if reason is None else reason
    has_conflict = bool(eff_reason)
    dlg._bus_banner.setVisible(has_conflict)  # noqa: SLF001
    if has_conflict:
        dlg.bus_conflict_label.setText(
            f"Live CAN bus conflict: {eff_reason}. Disconnect live telemetry before flashing."
        )
        dlg.disconnect_bus_btn.setVisible(dlg._on_disconnect_live_bus is not None)  # noqa: SLF001
    else:
        dlg.bus_conflict_label.clear()


def refresh_dialog_providers(dlg: FlashDialog) -> None:
    current = dlg.selected_provider()
    prev_id = current.provider_id if current is not None else ""
    with QSignalBlocker(dlg.provider_combo):
        dlg.provider_combo.clear()
        for prov in dlg._registry.providers():  # noqa: SLF001
            dlg.provider_combo.addItem(prov.display_name, prov.provider_id)
        if prev_id:
            dlg.select_provider(prev_id)
        else:
            best_id = dlg._best_matching_provider_id()  # noqa: SLF001
            if best_id:
                dlg.select_provider(best_id)
    dlg._on_provider_changed()  # noqa: SLF001


def open_flash_settings_dialog(dlg: FlashDialog) -> None:
    """Open the application's single Settings -> Connection dialog."""
    if dlg._on_open_connection_settings is not None:  # noqa: SLF001
        dlg._on_open_connection_settings()  # noqa: SLF001
        return

    sdlg = SettingsDialog(
        theme="dark",
        channel=dlg._channel,  # noqa: SLF001
        channel_label=dlg._channel_label,  # noqa: SLF001
        ack=True,
        demo=False,
        record_trc=False,
        provider_id=dlg._transport_provider or "python-can",  # noqa: SLF001
        interface=dlg._transport_interface or "pcan",  # noqa: SLF001
        bitrate=dlg._bitrate,  # noqa: SLF001
        transport_options=dict(dlg._transport_options),  # noqa: SLF001
        transport_registry=dlg._transport_registry,  # noqa: SLF001
        initial_section="connection",
        dialogs=getattr(dlg, "_dialogs", None),
        parent=dlg,
    )
    if sdlg.exec() == sdlg.DialogCode.Accepted and sdlg.result_value is not None:
        res = sdlg.result_value
        dlg.sync_connection_settings(
            provider_id=res.provider_id,
            interface=res.interface,
            channel=res.channel,
            bitrate=res.bitrate,
            channel_label=res.channel_label,
            transport_options=res.transport_options,
        )


def _apply_target_constraints_and_path(
    dlg: FlashDialog,
    *,
    write_constraints: object,
    target_path: object,
) -> None:
    wc = write_constraints if isinstance(write_constraints, FlashWriteConstraints) else None
    dlg._builder_write_constraints = wc  # noqa: SLF001
    dlg._target_write_constraints = wc  # noqa: SLF001
    dlg._target_path = target_path if isinstance(target_path, Path) else None  # noqa: SLF001


def set_dialog_target_image(  # noqa: PLR0913
    dlg: FlashDialog,
    image: bytes | bytearray,
    *,
    rom_definition: object = _UNSET,
    rom_resolution: object = _UNSET,
    write_constraints: object = _UNSET,
    target_path: object = _UNSET,
    reference_image: object = _UNSET,
    active_rom_session: object = _UNSET,
    label: str = "",
    dirty: bool = False,
    mirror_mismatches: int = 0,
) -> None:
    dlg._target_image = bytes(image)  # noqa: SLF001
    dlg._prefer_readback_for_builder = False  # noqa: SLF001
    if reference_image is not _UNSET:
        dlg._reference_image = (  # noqa: SLF001
            bytes(reference_image) if isinstance(reference_image, (bytes, bytearray)) else None
        )
    if active_rom_session is not _UNSET:
        dlg._active_rom_session = (  # noqa: SLF001
            active_rom_session if isinstance(active_rom_session, RomSession) else None
        )
    _apply_target_constraints_and_path(
        dlg, write_constraints=write_constraints, target_path=target_path
    )
    explicit_res = rom_resolution if isinstance(rom_resolution, RomImageResolution) else None
    if rom_definition is _UNSET or rom_definition is None:
        resolved_def, resolved_res = _resolve_dialog_rom_target(dlg, dlg._target_image)  # noqa: SLF001
        dlg._rom_definition, dlg._target_resolution = reconcile_dialog_rom_target(  # noqa: SLF001
            resolved_def,
            resolved_res,
            explicit_res,
            definition_lookup=dlg._rom_definition_by_id,  # noqa: SLF001
        )
    elif isinstance(rom_definition, RomDefinition):
        dlg._rom_definition = rom_definition  # noqa: SLF001
        if rom_resolution is _UNSET:
            sess = dlg._active_rom_session  # noqa: SLF001
            dlg._target_resolution = (  # noqa: SLF001
                sess.resolution if sess is not None and sess.definition == rom_definition else None
            )
        else:
            dlg._target_resolution = explicit_res  # noqa: SLF001
    dlg._target_label = label or f"ROM ({_format_size(len(dlg._target_image))})"  # noqa: SLF001
    dlg._target_dirty = bool(dirty)  # noqa: SLF001
    dlg._target_mirror_mismatches = int(mirror_mismatches)  # noqa: SLF001
    dlg._refresh_target_display()  # noqa: SLF001
    dlg._run_local_image_audit()  # noqa: SLF001
    dlg._sync_controls()  # noqa: SLF001


def on_diff_session_changed(dlg: FlashDialog) -> None:
    sess = dlg._active_rom_session  # noqa: SLF001
    if sess is not None:
        dlg._target_image = bytes(sess.working)  # noqa: SLF001
        dlg._reference_image = bytes(sess.stock_bytes)  # noqa: SLF001
        dlg._rom_definition = sess.definition  # noqa: SLF001
        dlg._target_resolution = sess.resolution  # noqa: SLF001
        dlg._target_dirty = bool(sess.is_dirty)  # noqa: SLF001
        dlg._target_mirror_mismatches = len(sess.check_mirror_parity(source="current"))  # noqa: SLF001
        dlg._target_label = f"{sess.definition.rom_id.xmlid} \u00b7 In-memory ROM Editor"  # noqa: SLF001
        dlg._refresh_target_display()  # noqa: SLF001
        dlg._run_local_image_audit()  # noqa: SLF001
        dlg._sync_controls()  # noqa: SLF001
    if dlg._on_active_rom_changed is not None:  # noqa: SLF001
        with contextlib.suppress(Exception):
            dlg._on_active_rom_changed()  # noqa: SLF001


def build_current_policy(
    dlg: FlashDialog,
    *,
    dry_run: bool = False,
    operation: FlashOperation = "write",
    allow_rom_id_mismatch: bool = False,
    expected_ecu_rom_id: str = "",
) -> FlashPolicy:
    prov = dlg.selected_provider()
    caps = provider_capabilities(prov) if prov is not None else None
    if operation == "recovery":
        return FlashPolicy(
            read_only=False,
            dry_run=bool(dry_run),
            allow_unqualified_write=False,
            allow_rom_id_mismatch=False,
            require_checksum=True,
            require_rom_id_match=False,
            require_size_match=True,
            require_readback_backup=False,
            verify_after_write=not bool(caps and caps.self_verifying_write),
            require_confirmation_token=False,
            min_battery_voltage=_VBAT_HARD_FLOOR_V,
            backup_dir=None,
        )
    require_id = dlg._rom_definition is not None  # noqa: SLF001
    return FlashPolicy(
        read_only=False,
        dry_run=bool(dry_run),
        allow_unqualified_write=False,
        allow_rom_id_mismatch=bool(allow_rom_id_mismatch),
        expected_ecu_rom_id=expected_ecu_rom_id.strip(),
        require_checksum=True,
        require_rom_id_match=require_id,
        require_size_match=True,
        require_readback_backup=False,
        verify_after_write=not bool(caps and caps.self_verifying_write),
        require_confirmation_token=False,
        min_battery_voltage=_VBAT_HARD_FLOOR_V,
        backup_dir=None,
    )


def _flash_dialogs(dlg: FlashDialog, file_dialog_cls: type[QFileDialog]) -> DialogService:
    if file_dialog_cls is not QFileDialog:
        return QtDialogService(file_dialog_cls=file_dialog_cls)
    return resolve_dialog_service(dlg, getattr(dlg, "_dialogs", None))


def on_read_clicked(dlg: FlashDialog, file_dialog_cls: type[QFileDialog] = QFileDialog) -> None:
    prov = dlg.selected_provider()
    if prov is None:
        dlg._append_log("Read aborted: no flasher provider selected.")  # noqa: SLF001
        return
    start_dir = dlg._get_dir("rom") if dlg._get_dir is not None else ""  # noqa: SLF001
    ident = dlg._last_identity  # noqa: SLF001
    caps = provider_capabilities(prov)
    fallback_size = caps.expected_rom_sizes[0] if len(caps.expected_rom_sizes) == 1 else 0
    default_name = default_readback_filename(
        ident,
        kind="rom",
        provider_id=prov.provider_id,
        provider_name=prov.display_name,
        image_size=fallback_size,
    )
    initial = str(Path(start_dir) / default_name) if start_dir else default_name
    chosen, _ = _flash_dialogs(dlg, file_dialog_cls).save_file(
        dlg,
        "Save ECU ROM Readback",
        initial,
        "ROM Images (*.bin);;All files (*)",
    )
    if not chosen:
        dlg._append_log("ROM read cancelled (no output file selected).")  # noqa: SLF001
        return
    out_path = Path(chosen)
    if dlg._remember_dir is not None:  # noqa: SLF001
        dlg._remember_dir("rom", out_path)  # noqa: SLF001
    dlg.start_read(output_path=out_path)


def on_read_eeprom_clicked(
    dlg: FlashDialog,
    file_dialog_cls: type[QFileDialog] = QFileDialog,
) -> None:
    prov = dlg.selected_provider()
    if prov is None:
        dlg._append_log("EEPROM read aborted: no flasher provider selected.")  # noqa: SLF001
        return
    eep_size = max(0, int(provider_capabilities(prov).eeprom_size))
    title = (
        f"Save {_format_size(eep_size)} Serial EEPROM Dump"
        if eep_size > 0
        else "Save Serial EEPROM Dump"
    )
    start_dir = dlg._get_dir("rom") if dlg._get_dir is not None else ""  # noqa: SLF001
    ident = dlg._last_identity  # noqa: SLF001
    default_name = default_readback_filename(
        ident,
        kind="eeprom",
        provider_id=prov.provider_id,
        provider_name=prov.display_name,
        image_size=eep_size,
    )
    initial = str(Path(start_dir) / default_name) if start_dir else default_name
    chosen, _ = _flash_dialogs(dlg, file_dialog_cls).save_file(
        dlg,
        title,
        initial,
        "EEPROM Images (*.bin);;All files (*)",
    )
    if not chosen:
        dlg._append_log("EEPROM read cancelled (no output file selected).")  # noqa: SLF001
        return
    out_path = Path(chosen)
    if dlg._remember_dir is not None:  # noqa: SLF001
        dlg._remember_dir("rom", out_path)  # noqa: SLF001
    dlg.start_read_eeprom(out_path)


def on_write_eeprom_clicked(
    dlg: FlashDialog,
    file_dialog_cls: type[QFileDialog] = QFileDialog,
) -> None:
    prov = dlg.selected_provider()
    if prov is None:
        dlg._append_log("EEPROM write aborted: no flasher provider selected.")  # noqa: SLF001
        return
    eep_size = max(0, int(provider_capabilities(prov).eeprom_size))
    title = (
        f"Select {_format_size(eep_size)} Serial EEPROM Image to Write"
        if eep_size > 0
        else "Select Serial EEPROM Image to Write"
    )
    start_dir = dlg._get_dir("rom") if dlg._get_dir is not None else ""  # noqa: SLF001
    chosen, _ = _flash_dialogs(dlg, file_dialog_cls).open_file(
        dlg,
        title,
        start_dir,
        "EEPROM Images (*.bin);;All files (*)",
    )
    if not chosen:
        dlg._append_log("EEPROM write cancelled (no input file selected).")  # noqa: SLF001
        return
    in_path = Path(chosen)
    if dlg._remember_dir is not None:  # noqa: SLF001
        dlg._remember_dir("rom", in_path)  # noqa: SLF001
    try:
        data = safe_read_file_bytes(in_path, max_bytes=MAX_ROM_IMAGE_BYTES)
    except (OSError, ValueError) as exc:
        QMessageBox.warning(dlg, "EEPROM Read Error", f"Failed to read {in_path}:\n{exc}")
        return
    if not data or (eep_size > 0 and len(data) != eep_size):
        detail = (
            f"Serial EEPROM image must be exactly {eep_size} bytes ({_format_size(eep_size)}), "
            f"got {len(data)} bytes:\n{in_path}"
            if eep_size > 0
            else f"Serial EEPROM image is empty:\n{in_path}"
        )
        QMessageBox.warning(dlg, "Invalid EEPROM Image", detail)
        return
    ident = dlg._last_identity  # noqa: SLF001
    raw_prefix = ident.display_id if ident is not None and ident.display_id else in_path.stem
    prefix = sanitize_filename_segment(raw_prefix) or "ecu"
    stamp = dt.datetime.now(tz=dt.UTC).astimezone().strftime("%Y%m%d-%H%M%S")
    default_bkp = in_path.parent / f"{prefix}_eeprom_backup_{stamp}.bin"
    confirm_dlg = dlg.build_eeprom_write_confirm_dialog(
        data, label=str(in_path), default_backup_path=default_bkp
    )
    if confirm_dlg.exec() != QDialog.DialogCode.Accepted:
        return
    bkp = confirm_dlg.selected_backup_path()
    if bkp is None:
        return
    dlg.start_write_eeprom(
        data,
        backup_path=bkp,
        only_changed_pages=confirm_dlg.selected_only_changed_pages(),
        auto_reboot=confirm_dlg.selected_auto_reboot(),
        confirmed=True,
    )


def on_write_clicked(dlg: FlashDialog) -> None:
    if not dlg._target_image:  # noqa: SLF001
        return
    confirm_dlg = dlg.build_confirm_dialog("write")
    if confirm_dlg.exec() != QDialog.DialogCode.Accepted:
        return
    execute_confirmed_write(dlg, confirm_dlg)


def on_recover_clicked(dlg: FlashDialog) -> None:
    if not dlg._target_image:  # noqa: SLF001
        dlg._on_browse_image()  # noqa: SLF001
        if not dlg._target_image:  # noqa: SLF001
            return
    confirm_dlg = dlg.build_confirm_dialog("recovery")
    if confirm_dlg.exec() != QDialog.DialogCode.Accepted:
        return
    dlg.start_recovery(backup_image=dlg._target_image, confirmed=True)  # noqa: SLF001


def on_open_readback_clicked(dlg: FlashDialog) -> None:
    if dlg._on_rom_read is not None and dlg._last_read_bytes is not None:  # noqa: SLF001
        try:
            dlg._on_rom_read(dlg._last_read_bytes, dlg._last_read_path)  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            dlg._append_log(f"Failed to open readback in editor: {exc}")  # noqa: SLF001
        else:
            label = (
                dlg._last_read_path.name  # noqa: SLF001
                if dlg._last_read_path is not None  # noqa: SLF001
                else "readback buffer"
            )
            dlg._append_log(f"Opened readback in ROM Editor: {label}")  # noqa: SLF001


def on_browse_image(dlg: FlashDialog, file_dialog_cls: type[QFileDialog] = QFileDialog) -> None:
    start_dir = dlg._get_dir("rom") if dlg._get_dir is not None else ""  # noqa: SLF001
    chosen, _ = _flash_dialogs(dlg, file_dialog_cls).open_file(
        dlg,
        "Select Target ROM Image",
        start_dir,
        "ROM Images (*.bin);;All files (*)",
    )
    if not chosen:
        return
    if dlg._remember_dir is not None:  # noqa: SLF001
        dlg._remember_dir("rom", chosen)  # noqa: SLF001
    path = Path(chosen)
    try:
        data = safe_read_file_bytes(path, max_bytes=MAX_ROM_IMAGE_BYTES)
    except (OSError, ValueError) as exc:
        QMessageBox.warning(dlg, "ROM Read Error", f"Failed to read {path}:\n{exc}")
        return
    dlg.set_target_image(
        data,
        rom_definition=None,
        reference_image=None,
        target_path=path,
        active_rom_session=None,
        label=str(path),
    )


def cleanup_flash_signals(dlg: FlashDialog) -> None:
    """Idempotently disconnect and safely schedule deletion of the worker signal bridge."""
    with dlg._signal_lock:  # noqa: SLF001
        dlg._closed = True  # noqa: SLF001
        if dlg._signals_cleaned:  # noqa: SLF001
            return
        dlg._signals_cleaned = True  # noqa: SLF001
        worker_alive = dlg._worker_running  # noqa: SLF001
        sigs = dlg._signals  # noqa: SLF001
        for sig in (
            sigs.state_changed,
            sigs.progress,
            sigs.op_finished,
            sigs.identify_finished,
            sigs.eeprom_finished,
            sigs.eeprom_write_finished,
            sigs.reboot_finished,
        ):
            with contextlib.suppress(RuntimeError, TypeError):
                sig.disconnect()
        if worker_alive:
            dlg._defer_signal_delete = True  # noqa: SLF001
            on_active = dlg._on_flashing_active_changed  # noqa: SLF001
            signal_lock = dlg._signal_lock  # noqa: SLF001

            def _on_deferred_worker_exit() -> None:
                with signal_lock:
                    with contextlib.suppress(RuntimeError, TypeError):
                        sigs.worker_exited.disconnect()
                    with contextlib.suppress(RuntimeError):
                        sigs.deleteLater()
                if on_active is not None:
                    with contextlib.suppress(Exception):
                        on_active(False)  # noqa: FBT003

            sigs.worker_exited.connect(_on_deferred_worker_exit, Qt.ConnectionType.QueuedConnection)
        else:
            with contextlib.suppress(RuntimeError):
                sigs.deleteLater()
