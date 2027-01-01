"""Compact ECU Flasher dialog integrating ``FlashStateMachine`` and ``FlashProvider`` plugins."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Protocol

from PySide6.QtWidgets import QDialog, QFileDialog, QWidget

from nulz import logfile as dashboard_log
from nulz.flashing import (
    FlashCompareReport,
    FlashEcuIdentity,
    FlashOperation,
    FlashPolicy,
    FlashProgress,
    FlashSessionOutcome,
    FlashState,
    FlashStateMachine,
    FlashWriteMode,
    is_point_of_no_return_state,
)
from nulz.plugins.api import FlashProvider, FlashRegistry, FlashResult, TransportRegistry
from nulz.qt_ui.dialogs._flash_confirm_dialogs import (
    _UNSET,
    EepromWriteConfirmDialog,
    FlashConfirmDialog,
    build_confirm_dialog,
    build_eeprom_write_confirm_dialog,
    coerce_flash_state,
)
from nulz.qt_ui.dialogs._flash_dialog_actions import (
    FlashDialogFields,
    build_current_policy,
    bus_conflict_reason,
    cleanup_flash_signals,
    init_flash_rom_state,
    init_flash_worker_state,
    on_browse_image,
    on_diff_session_changed,
    on_open_readback_clicked,
    on_read_clicked,
    on_read_eeprom_clicked,
    on_recover_clicked,
    on_write_clicked,
    on_write_eeprom_clicked,
    open_flash_settings_dialog,
    refresh_bus_conflict_banner,
    refresh_dialog_providers,
    safe_resolve_dialog_definition,
    set_dialog_target_image,
)
from nulz.qt_ui.dialogs._flash_dialog_audit import (
    best_matching_provider_id,
    can_recalculate_checksums,
    close_flash_connection,
    open_flash_connection,
    recalculate_target_checksums,
    run_local_image_audit,
    transport_compatibility_error,
)
from nulz.qt_ui.dialogs._flash_dialog_eeprom import (
    handle_eeprom_finished,
    handle_eeprom_write_finished,
    handle_identify_finished,
    handle_reboot_finished,
    start_identify_op,
    start_read_eeprom_op,
    start_reboot_ecu_op,
    start_write_eeprom_op,
)
from nulz.qt_ui.dialogs._flash_dialog_ops import (
    await_flash_outcome,
    begin_worker_op,
    finish_worker_common,
    handle_op_finished,
    on_progress_threadsafe,
    preflight_guard_check,
    start_compare_op,
    start_read_op,
    start_recovery_op,
    start_verify_op,
    start_write_op,
    wait_for_operation_loop,
)
from nulz.qt_ui.dialogs._flash_dialog_ui import (
    build_flash_dialog_ui,
    canonical_transport_options,
    handle_progress,
    log_compare_report,
    refresh_connection_summary,
    refresh_ecu_status_badges,
    refresh_kline_baud_controls,
    refresh_target_display,
    reset_ecu_session_state,
    set_badge,
    sync_flash_controls,
    update_vbat_badge,
)
from nulz.qt_ui.rom.dialogs import RomDiffSummaryDialog

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QLabel

    from nulz.qt_ui.services import DialogService
    from nulz.rom.checksums import ChecksumRegistry, ChecksumReport
    from nulz.rom.defs import RomDefinition, RomImageResolution, RomSupersession
    from nulz.rom.engine import RomSession

__all__ = ["EepromWriteConfirmDialog", "FlashConfirmDialog", "FlashDialog"]


class _SignalEmitter(Protocol):
    def emit(self, *args: object) -> object: ...


class FlashDialog(FlashDialogFields, QDialog):
    """Compact PCMflash-style Read / Verify / Compare / Write / Recovery dialog."""

    def __init__(  # noqa: PLR0913
        self,
        flash_registry: FlashRegistry,
        *,
        checksum_registry: ChecksumRegistry | None = None,
        transport_registry: TransportRegistry | None = None,
        connection_factory: Callable[[FlashProvider], object] | None = None,
        default_transport_provider: str = "",
        default_channel: str = "",
        default_channel_label: str = "",
        default_interface: str = "",
        default_bitrate: int = 500_000,
        default_transport_options: Mapping[str, object] | None = None,
        default_reset_channel: bool = False,
        active_rom_bytes: bytes | None = None,
        active_rom_original_bytes: bytes | None = None,
        active_rom_definition: RomDefinition | None = None,
        active_rom_resolution: RomImageResolution | None = None,
        active_rom_session: RomSession | None = None,
        active_rom_label: str = "",
        active_rom_dirty: bool = False,
        active_rom_mirror_mismatches: int = 0,
        on_active_rom_changed: Callable[[], None] | None = None,
        rom_definition_resolver: Callable[[bytes], RomDefinition | None] | None = None,
        rom_image_resolver: (
            Callable[[bytes], tuple[RomDefinition | None, RomImageResolution | None]] | None
        ) = None,
        supersessions: Mapping[str, RomSupersession] | None = None,
        live_bus_conflict_provider: Callable[[], str] | None = None,
        on_disconnect_live_bus: Callable[[], None] | None = None,
        on_open_connection_settings: Callable[[], None] | None = None,
        on_flashing_active_changed: Callable[[bool], None] | None = None,
        on_rom_read: Callable[[bytes, Path | None], None] | None = None,
        on_notify: Callable[[str, str, str], None] | None = None,
        get_dir: Callable[[str], str] | None = None,
        remember_dir: Callable[[str, str | Path], None] | None = None,
        dialogs: DialogService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dialogs = dialogs
        self._registry = flash_registry
        self._checksum_registry = checksum_registry
        self._transport_registry = transport_registry
        self._connection_factory = connection_factory
        self._transport_provider: str = default_transport_provider.strip()
        self._channel: str = default_channel.strip()
        self._transport_interface: str = default_interface.strip()
        self._bitrate: int = int(default_bitrate) if default_bitrate else 500_000
        self._transport_options: dict[str, object] = dict(default_transport_options or {})
        self._reset_channel: bool = bool(default_reset_channel)
        self._channel_label: str = default_channel_label.strip() if self._channel else ""
        self._rom_definition_resolver = rom_definition_resolver
        self._rom_image_resolver = rom_image_resolver
        self._supersessions: dict[str, RomSupersession] = (
            dict(supersessions) if supersessions is not None else {}
        )
        self._active_rom_session: RomSession | None = active_rom_session
        self._on_active_rom_changed = on_active_rom_changed
        self._live_bus_conflict_provider = live_bus_conflict_provider
        self._on_disconnect_live_bus = on_disconnect_live_bus
        self._on_open_connection_settings = on_open_connection_settings
        self._on_flashing_active_changed = on_flashing_active_changed
        self._on_rom_read = on_rom_read
        self._on_notify = on_notify
        self._get_dir = get_dir
        self._remember_dir = remember_dir

        init_flash_rom_state(
            self,
            active_rom_bytes=active_rom_bytes,
            active_rom_original_bytes=active_rom_original_bytes,
            active_rom_definition=active_rom_definition,
            active_rom_resolution=active_rom_resolution,
            active_rom_session=active_rom_session,
            active_rom_label=active_rom_label,
            active_rom_dirty=active_rom_dirty,
            active_rom_mirror_mismatches=active_rom_mirror_mismatches,
        )
        init_flash_worker_state(self)

        self.setWindowTitle("ECU Flasher")
        self.resize(840, 560)
        self.setMinimumSize(760, 500)
        build_flash_dialog_ui(self)

        self._refresh_target_display()
        self.refresh_providers()
        self._refresh_bus_conflict_banner()
        self._run_local_image_audit()
        self._sync_controls()

    @property
    def state_machine(self) -> FlashStateMachine:
        return self._machine

    @property
    def has_deferred_worker_cleanup(self) -> bool:
        with self._signal_lock:
            return self._defer_signal_delete

    @property
    def is_operation_active(self) -> bool:
        return self._operation_active or self._machine.is_active

    @property
    def last_read_bytes(self) -> bytes | None:
        return self._last_read_bytes

    @property
    def last_read_path(self) -> Path | None:
        return self._last_read_path

    def set_checksum_verifier(
        self, verifier: Callable[[bytes], ChecksumReport | bool] | None
    ) -> None:
        self._checksum_verifier = verifier
        self._run_local_image_audit()

    def sync_connection_settings(  # noqa: PLR0913
        self,
        *,
        provider_id: str,
        interface: str,
        channel: str,
        bitrate: int | None = None,
        channel_label: str = "",
        transport_options: Mapping[str, object] | None = None,
    ) -> None:
        """Apply updated adapter settings from the unified Settings -> Connection dialog."""
        prev_conn = (
            self._transport_provider.lower(),
            self._transport_interface.lower(),
            self._channel,
            canonical_transport_options(self._transport_options),
        )
        self._transport_provider = provider_id.strip()
        self._transport_interface = interface.strip()
        self._channel = channel.strip()
        if bitrate is not None and int(bitrate) > 0:
            self._bitrate = int(bitrate)
        self._channel_label = channel_label.strip() if self._channel else ""
        if transport_options is not None:
            self._transport_options = dict(transport_options)
        new_conn = (
            self._transport_provider.lower(),
            self._transport_interface.lower(),
            self._channel,
            canonical_transport_options(self._transport_options),
        )
        if new_conn != prev_conn:
            reset_ecu_session_state(self)
        self._refresh_bus_conflict_banner()
        self._refresh_connection_summary()
        self._run_local_image_audit()
        self._sync_controls()

    def open_settings_dialog(self) -> None:
        open_flash_settings_dialog(self)

    def _transport_compatibility_error(self, prov: FlashProvider | None = None) -> str:
        return transport_compatibility_error(self, prov)

    def _refresh_kline_baud_controls(self, prov: FlashProvider | None) -> None:
        refresh_kline_baud_controls(self, prov)

    def _on_kline_baud_changed(self, *_args: object) -> None:
        prov = self.selected_provider()
        set_fn = getattr(prov, "set_read_baudrate", None) if prov is not None else None
        val = self.kline_baud_combo.currentData()
        if callable(set_fn) and val is not None:
            try:
                set_fn(int(val))
            except Exception as exc:  # noqa: BLE001
                self._append_log(f"Failed to set K-Line read baud: {exc}")
        self._refresh_connection_summary()

    def _refresh_connection_summary(self) -> None:
        refresh_connection_summary(self)

    def _update_vbat_badge(self, eff_v: float | None) -> None:
        update_vbat_badge(self, eff_v)

    def _refresh_ecu_status_badges(
        self, ident: FlashEcuIdentity | None, voltage: float | None = None
    ) -> None:
        refresh_ecu_status_badges(self, ident, voltage)

    def _refresh_target_display(self) -> None:
        refresh_target_display(self)

    def _set_badge(
        self, label: QLabel, text: str, level: str = "normal", tooltip: str = ""
    ) -> None:
        set_badge(label, text, level, tooltip)

    def _can_recalculate_checksums(self) -> bool:
        return can_recalculate_checksums(self)

    def recalculate_target_checksums(self) -> tuple[bool, str, str]:
        return recalculate_target_checksums(self)

    def _on_recalculate_checksums_clicked(self) -> None:
        self.recalculate_target_checksums()

    def _run_local_image_audit(self) -> None:
        run_local_image_audit(self)

    def _bus_conflict_reason(self, prov: FlashProvider | None = None) -> str:
        return bus_conflict_reason(self, prov)

    def _refresh_bus_conflict_banner(self, *, reason: str | None = None) -> None:
        refresh_bus_conflict_banner(self, reason=reason)

    def _on_disconnect_bus_clicked(self) -> None:
        if self._on_disconnect_live_bus is not None:
            try:
                self._on_disconnect_live_bus()
            except Exception as exc:  # noqa: BLE001
                self._append_log(f"Failed to disconnect live telemetry: {exc}")
        self._refresh_bus_conflict_banner()
        self._sync_controls()

    def _best_matching_provider_id(self) -> str:
        return best_matching_provider_id(self)

    def refresh_providers(self) -> None:
        refresh_dialog_providers(self)

    def select_provider(self, provider_id: str) -> bool:
        target = provider_id.strip().lower()
        for idx in range(self.provider_combo.count()):
            if str(self.provider_combo.itemData(idx) or "").strip().lower() == target:
                prev_idx = self.provider_combo.currentIndex()
                self.provider_combo.setCurrentIndex(idx)
                if prev_idx == idx or self.provider_combo.signalsBlocked():
                    self._on_provider_changed()
                return True
        return False

    def selected_provider(self) -> FlashProvider | None:
        pid = self.provider_combo.currentData()
        return self._registry.get(str(pid)) if pid else None

    def _on_provider_changed(self) -> None:
        prov = self.selected_provider()
        new_pid = prov.provider_id.strip().lower() if prov is not None else ""
        if new_pid != self._active_provider_id and (
            self._active_provider_id
            or self._last_identity is not None
            or self._last_voltage is not None
        ):
            reset_ecu_session_state(self)
        self._active_provider_id = new_pid
        self._refresh_kline_baud_controls(prov)
        self._refresh_bus_conflict_banner()
        self._refresh_connection_summary()
        self._run_local_image_audit()
        self._sync_controls()

    def set_target_image(  # noqa: PLR0913
        self,
        image: bytes | bytearray,
        *,
        rom_definition: object = _UNSET,
        rom_resolution: object = _UNSET,
        reference_image: object = _UNSET,
        active_rom_session: object = _UNSET,
        label: str = "",
        dirty: bool = False,
        mirror_mismatches: int = 0,
    ) -> None:
        set_dialog_target_image(
            self,
            image,
            rom_definition=rom_definition,
            rom_resolution=rom_resolution,
            reference_image=reference_image,
            active_rom_session=active_rom_session,
            label=label,
            dirty=dirty,
            mirror_mismatches=mirror_mismatches,
        )

    def _can_view_diff(self) -> bool:
        sess = self._active_rom_session
        return sess is not None and bool(
            sess.has_compare or sess.total_modified_cells() > 0 or sess.modified_byte_count() > 0
        )

    def _on_diff_session_changed(self) -> None:
        on_diff_session_changed(self)

    def _on_view_diff_clicked(self) -> None:
        sess = self._active_rom_session
        if sess is not None:
            RomDiffSummaryDialog(sess, on_changed=self._on_diff_session_changed, parent=self).exec()

    def current_policy(
        self,
        *,
        dry_run: bool = False,
        operation: FlashOperation = "write",
        allow_rom_id_mismatch: bool = False,
        expected_ecu_rom_id: str = "",
    ) -> FlashPolicy:
        return build_current_policy(
            self,
            dry_run=dry_run,
            operation=operation,
            allow_rom_id_mismatch=allow_rom_id_mismatch,
            expected_ecu_rom_id=expected_ecu_rom_id,
        )

    def _safe_resolve_definition(self, data: bytes) -> RomDefinition | None:
        return safe_resolve_dialog_definition(self, data)

    def _sync_controls(self) -> None:
        sync_flash_controls(self)

    def _append_log(self, text: str) -> None:
        dashboard_log.flasher_logger().info("%s", text)
        if not self._closed:
            self.log_box.appendPlainText(text)

    def _emit_safe(self, sig: _SignalEmitter, *args: object) -> None:
        with self._signal_lock:
            if self._closed or self._signals_cleaned:
                return
            with contextlib.suppress(RuntimeError):
                sig.emit(*args)

    def _on_machine_state_change_threadsafe(
        self,
        state: FlashState,
        active: bool,  # noqa: FBT001
    ) -> None:
        pair = (state, bool(active))
        with self._signal_lock:
            if self._last_emitted_state == pair:
                return
            self._last_emitted_state = pair
        self._emit_safe(self._signals.state_changed, state, bool(active))

    def _on_progress_threadsafe(self, prog: FlashProgress) -> None:
        on_progress_threadsafe(self, prog)

    def _handle_state_changed(self, state: str, _active: bool) -> None:  # noqa: FBT001
        if self._closed:
            return
        self._current_state = coerce_flash_state(state)
        self.state_label.setText(f"State: {state.upper()}")
        self._sync_controls()

    def _handle_progress(self, prog: FlashProgress) -> None:
        handle_progress(self, prog)

    def _snapshot_transport_selection(self) -> tuple[str, str]:
        return self._transport_provider.strip(), self._channel.strip()

    def _open_connection(
        self, prov: FlashProvider, *, transport_id: str | None = None, channel: str | None = None
    ) -> tuple[object, bool]:
        return open_flash_connection(self, prov, transport_id=transport_id, channel=channel)

    def _close_connection(self, conn: object, owns_conn: bool) -> None:  # noqa: FBT001
        close_flash_connection(conn, owns_conn=owns_conn)

    def _log_compare_report(self, report: FlashCompareReport, *, log_summary: bool = True) -> None:
        log_compare_report(self, report, log_summary=log_summary)

    def _begin_worker(self, *, operation: FlashOperation, target_fn: Callable[[], object]) -> int:
        return begin_worker_op(self, operation=operation, target_fn=target_fn)

    def _finish_worker_common(self, seq: int, result: object) -> None:
        finish_worker_common(self, seq, result)

    def _handle_op_finished(self, seq: int, outcome: FlashSessionOutcome) -> None:
        handle_op_finished(self, seq, outcome)

    def wait_for_operation(self, timeout_s: float = 30.0) -> object:
        """Pump Qt events until the current background flash operation completes."""
        return wait_for_operation_loop(self, timeout_s=timeout_s)

    def _preflight_guard_check(self, operation: FlashOperation) -> tuple[FlashProvider | None, str]:
        return preflight_guard_check(self, operation)

    def _best_reference_for_target(self) -> bytes | None:
        if not self._target_image:
            return None
        for cand in (self._ecu_baseline_bytes, self._reference_image):
            if cand is not None and len(cand) == len(self._target_image):
                return cand
        return None

    def build_confirm_dialog(
        self, operation: FlashOperation, *, image: bytes | None = None, label: str = ""
    ) -> FlashConfirmDialog:
        return build_confirm_dialog(self, operation, image=image, label=label)

    def build_eeprom_write_confirm_dialog(
        self,
        image: bytes | bytearray,
        *,
        label: str = "",
        default_backup_path: Path | None = None,
    ) -> EepromWriteConfirmDialog:
        return build_eeprom_write_confirm_dialog(
            self, image, label=label, default_backup_path=default_backup_path
        )

    def _await_outcome(self, operation: FlashOperation, started: bool) -> FlashSessionOutcome:  # noqa: FBT001
        return await_flash_outcome(self, operation, started)

    def start_read(self, output_path: Path | str | None = None) -> bool:
        return start_read_op(self, output_path=output_path)

    def run_read(self, output_path: Path | str | None = None) -> FlashSessionOutcome:
        return self._await_outcome("read", self.start_read(output_path=output_path))

    def start_verify(self) -> bool:
        return start_verify_op(self)

    def run_verify(self) -> FlashSessionOutcome:
        return self._await_outcome("verify", self.start_verify())

    def start_compare(self) -> bool:
        return start_compare_op(self)

    def run_compare(self) -> FlashSessionOutcome:
        return self._await_outcome("compare", self.start_compare())

    def start_write(  # noqa: PLR0913
        self,
        *,
        confirmed: bool = True,
        mode: FlashWriteMode = "block",
        reference_image: bytes | None = None,
        policy: FlashPolicy | None = None,
        allow_rom_id_mismatch: bool = False,
        expected_ecu_rom_id: str = "",
    ) -> bool:
        return start_write_op(
            self,
            confirmed=confirmed,
            mode=mode,
            reference_image=reference_image,
            policy=policy,
            allow_rom_id_mismatch=allow_rom_id_mismatch,
            expected_ecu_rom_id=expected_ecu_rom_id,
        )

    def run_write(  # noqa: PLR0913
        self,
        *,
        confirmed: bool = True,
        mode: FlashWriteMode = "block",
        reference_image: bytes | None = None,
        policy: FlashPolicy | None = None,
        allow_rom_id_mismatch: bool = False,
        expected_ecu_rom_id: str = "",
    ) -> FlashSessionOutcome:
        return self._await_outcome(
            "write",
            self.start_write(
                confirmed=confirmed,
                mode=mode,
                reference_image=reference_image,
                policy=policy,
                allow_rom_id_mismatch=allow_rom_id_mismatch,
                expected_ecu_rom_id=expected_ecu_rom_id,
            ),
        )

    def start_recovery(
        self,
        backup_image: bytes | None = None,
        *,
        rom_definition: object = _UNSET,
        confirmed: bool = True,
        policy: FlashPolicy | None = None,
    ) -> bool:
        return start_recovery_op(
            self,
            backup_image=backup_image,
            rom_definition=rom_definition,
            confirmed=confirmed,
            policy=policy,
        )

    def run_recovery(
        self,
        backup_image: bytes | None = None,
        *,
        rom_definition: object = _UNSET,
        confirmed: bool = True,
        policy: FlashPolicy | None = None,
    ) -> FlashSessionOutcome:
        return self._await_outcome(
            "recovery",
            self.start_recovery(
                backup_image=backup_image,
                rom_definition=rom_definition,
                confirmed=confirmed,
                policy=policy,
            ),
        )

    def request_abort(self) -> None:
        if self._machine.is_point_of_no_return or is_point_of_no_return_state(self._current_state):
            self._append_log(
                "Abort ignored: active flash erase/write has passed point of no return."
            )
            return
        self._machine.abort()
        if self._cancel_event is not None:
            self._cancel_event.set()
        self._append_log("Abort requested by operator...")

    def _handle_identify_finished(self, seq: int, ident: FlashEcuIdentity | None, err: str) -> None:
        handle_identify_finished(self, seq, ident, err)

    def _handle_eeprom_finished(
        self, seq: int, data: bytes | None, out_path_str: str, err: str
    ) -> None:
        handle_eeprom_finished(self, seq, data, out_path_str, err)

    def _handle_eeprom_write_finished(self, seq: int, result: FlashResult | None, err: str) -> None:
        handle_eeprom_write_finished(self, seq, result, err)

    def _handle_reboot_finished(self, seq: int, result: FlashResult | None, err: str) -> None:
        handle_reboot_finished(self, seq, result, err)

    def _notify_result(self, title: str, body: str, *, cue: str) -> None:
        cb = self._on_notify
        if callable(cb):
            with contextlib.suppress(Exception):
                cb(title, body, cue)

    def start_identify(self) -> bool:
        return start_identify_op(self)

    def start_read_eeprom(self, output_path: Path | str) -> bool:
        return start_read_eeprom_op(self, output_path)

    def run_read_eeprom(self, output_path: Path | str) -> bytes | None:
        if not self.start_read_eeprom(output_path):
            return None
        res = self.wait_for_operation()
        return res if isinstance(res, bytes) else None

    def start_write_eeprom(
        self,
        image: bytes | bytearray,
        *,
        backup_path: Path | str,
        only_changed_pages: bool = True,
        auto_reboot: bool = False,
        confirmed: bool = True,
    ) -> bool:
        return start_write_eeprom_op(
            self,
            image,
            backup_path=backup_path,
            only_changed_pages=only_changed_pages,
            auto_reboot=auto_reboot,
            confirmed=confirmed,
        )

    def run_write_eeprom(
        self,
        image: bytes | bytearray,
        *,
        backup_path: Path | str,
        only_changed_pages: bool = True,
        auto_reboot: bool = False,
        confirmed: bool = True,
    ) -> FlashResult:
        if not self.start_write_eeprom(
            image,
            backup_path=backup_path,
            only_changed_pages=only_changed_pages,
            auto_reboot=auto_reboot,
            confirmed=confirmed,
        ):
            return FlashResult(
                ok=False, detail=self._last_start_error or "EEPROM write could not be started"
            )
        res = self.wait_for_operation()
        return (
            res
            if isinstance(res, FlashResult)
            else FlashResult(ok=False, detail="EEPROM write timed out")
        )

    def start_reboot_ecu(self) -> bool:
        return start_reboot_ecu_op(self)

    def run_reboot_ecu(self) -> FlashResult:
        if not self.start_reboot_ecu():
            return FlashResult(
                ok=False, detail=self._last_start_error or "ECU reboot could not be started"
            )
        res = self.wait_for_operation()
        return (
            res
            if isinstance(res, FlashResult)
            else FlashResult(ok=False, detail="ECU reboot timed out")
        )

    def _on_identify_clicked(self) -> None:
        self.start_identify()

    def _on_read_clicked(self) -> None:
        on_read_clicked(self, file_dialog_cls=QFileDialog)

    def _on_read_eeprom_clicked(self) -> None:
        on_read_eeprom_clicked(self, file_dialog_cls=QFileDialog)

    def _on_write_eeprom_clicked(self) -> None:
        on_write_eeprom_clicked(self, file_dialog_cls=QFileDialog)

    def _on_reboot_ecu_clicked(self) -> None:
        self.start_reboot_ecu()

    def _on_verify_clicked(self) -> None:
        self.start_verify()

    def _on_compare_clicked(self) -> None:
        self.start_compare()

    def _on_write_clicked(self) -> None:
        on_write_clicked(self)

    def _on_recover_clicked(self) -> None:
        on_recover_clicked(self)

    def _on_open_readback_clicked(self) -> None:
        on_open_readback_clicked(self)

    def _on_browse_image(self) -> None:
        on_browse_image(self, file_dialog_cls=QFileDialog)

    def cleanup_signals(self) -> None:
        cleanup_flash_signals(self)

    def _guard_close(self) -> bool:
        if self.is_operation_active:
            self._append_log("Cannot close Flasher dialog while an operation is active.")
            return False
        return True

    def accept(self) -> None:
        if not self._guard_close():
            return
        self.cleanup_signals()
        super().accept()

    def reject(self) -> None:
        if not self._guard_close():
            return
        self.cleanup_signals()
        super().reject()

    def done(self, result: int) -> None:
        if not self._guard_close():
            return
        self.cleanup_signals()
        super().done(result)

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._guard_close():
            event.ignore()
            return
        self.cleanup_signals()
        super().closeEvent(event)
