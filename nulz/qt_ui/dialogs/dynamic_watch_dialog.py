"""Universal Layer 3 Dynamic Watch configuration dialog (CAN and protocol-backed)."""

from __future__ import annotations

import contextlib
import threading
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from nulz.qt_ui.dialogs._dynamic_watch_ui import (
    apply_safety_cell_style,
    build_dynamic_watch_ui,
    format_budget_summary,
    format_watch_binding,
)
from nulz.telemetry.dynamic import (
    DynamicSignalCatalog,
    DynamicSignalDef,
    DynamicWatchCapabilities,
    DynamicWatchPlan,
    DynamicWatchPreset,
    DynamicWatchProfileOption,
    DynamicWatchProvider,
    canonical_watch_key,
    provider_transport_mode,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from PySide6.QtGui import QCloseEvent

    from nulz.controller import DashboardController
    from nulz.diagnostics import DiagnosticTargetSpec


class _DynamicWatchSignals(QObject):
    apply_finished = Signal(int, bool, str)
    clear_finished = Signal(int, bool, str)


class DynamicWatchDialog(QDialog):
    """Select, preview, apply, and clear Dynamic Watch signals for any registered provider."""

    provider_combo: QComboBox
    profile_combo: QComboBox
    banner_frame: QFrame
    banner_label: QLabel
    cta_btn: QPushButton
    search_edit: QLineEdit
    preset_combo: QComboBox
    apply_preset_btn: QPushButton
    divider_label: QLabel
    divider_combo: QComboBox
    clear_selection_btn: QPushButton
    table: QTableWidget
    budget_label: QLabel
    status_label: QLabel
    apply_btn: QPushButton
    clear_watch_btn: QPushButton
    close_btn: QPushButton

    def __init__(
        self,
        controller: DashboardController,
        *,
        on_connect_protocol_target: Callable[[DiagnosticTargetSpec], bool] | None = None,
        on_watch_changed: Callable[[], None] | None = None,
        confirm_fn: Callable[[str, str], bool] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._on_connect_protocol_target = on_connect_protocol_target
        self._on_watch_changed = on_watch_changed
        self._confirm_fn = confirm_fn
        self._signals = _DynamicWatchSignals(self)
        self._signals.apply_finished.connect(self._on_apply_finished)
        self._signals.clear_finished.connect(self._on_clear_finished)

        self._worker_busy = False
        self._worker_op_id = 0
        self._worker_thread: threading.Thread | None = None
        self._close_after_worker = False
        self._closed = False
        self._cursor_active = False
        self._selection_restored = False

        self._catalog: DynamicSignalCatalog | None = None
        self._caps: DynamicWatchCapabilities | None = None
        self._signals_by_key: dict[str, DynamicSignalDef] = {}
        self._all_signals: list[DynamicSignalDef] = []
        self._visible_signals: list[DynamicSignalDef] = []
        self._checked_keys: set[str] = set()
        self._preview_plan: DynamicWatchPlan | None = None
        self._preview_error: str = ""
        self._updating_table = False
        self._cta_target: DiagnosticTargetSpec | None = None
        self._connect_poll_timer = QTimer(self)
        self._connect_poll_timer.setInterval(150)
        self._connect_poll_timer.timeout.connect(self._poll_cta_connect)

        self.setWindowTitle("Dynamic Watch")
        self.setMinimumSize(760, 560)
        build_dynamic_watch_ui(self)
        self._wire_signals()
        self._populate_providers()
        self._on_provider_changed()

    def _wire_signals(self) -> None:
        self.provider_combo.currentIndexChanged.connect(lambda _i=0: self._on_provider_changed())
        self.profile_combo.currentIndexChanged.connect(lambda _i=0: self._on_profile_changed())
        self.search_edit.textChanged.connect(self._rebuild_table)
        self.apply_preset_btn.clicked.connect(self._on_apply_preset)
        self.divider_combo.currentIndexChanged.connect(
            lambda _i=0: self._refresh_budget_and_state()
        )
        self.clear_selection_btn.clicked.connect(self._on_uncheck_all)
        self.table.itemChanged.connect(self._on_table_item_changed)
        self.cta_btn.clicked.connect(self._on_cta_clicked)
        self.apply_btn.clicked.connect(self._on_apply_clicked)
        self.clear_watch_btn.clicked.connect(self._on_clear_clicked)
        self.close_btn.clicked.connect(self.reject)

    def _is_dark_theme(self) -> bool:
        return str(getattr(self.controller.settings, "theme", "dark") or "dark") != "day"

    def current_provider(self) -> DynamicWatchProvider | None:
        data = self.provider_combo.currentData()
        return data if data is not None else None

    def current_manual_identity(self) -> Mapping[str, Any] | None:
        data = self.profile_combo.currentData()
        if isinstance(data, DynamicWatchProfileOption):
            return data.ecu_identity
        return None

    def current_divider(self) -> int:
        raw = self.divider_combo.currentData()
        return int(raw) if isinstance(raw, int) and raw >= 1 else 1

    def selected_signals(self) -> list[DynamicSignalDef]:
        return [sig for sig in self._all_signals if sig.key in self._checked_keys]

    def _pick_default_provider_index(self, providers: tuple[DynamicWatchProvider, ...]) -> int:
        wm = self.controller.watch_manager
        snap = wm.snapshot()
        mode = self.controller.connection_mode()
        checks: tuple[Callable[[DynamicWatchProvider], bool], ...] = (
            lambda p: bool(snap.active and p.provider_id.strip().lower() == snap.provider_id),
            lambda p: (
                mode == "protocol"
                and provider_transport_mode(p) == "protocol"
                and wm.active_protocol_session_for(p) is not None
            ),
            lambda p: mode == "protocol" and provider_transport_mode(p) == "protocol",
            lambda p: mode == "live" and provider_transport_mode(p) == "can",
        )
        for pred in checks:
            for idx, prov in enumerate(providers):
                if pred(prov):
                    return idx
        return 0

    def _populate_providers(self) -> None:
        providers = self.controller.watch_manager.providers()
        with QSignalBlocker(self.provider_combo):
            self.provider_combo.clear()
            for prov in providers:
                label = str(getattr(prov, "display_name", "") or prov.provider_id)
                self.provider_combo.addItem(label, prov)
            if providers:
                self.provider_combo.setCurrentIndex(self._pick_default_provider_index(providers))
            else:
                self.provider_combo.addItem("No Dynamic Watch providers available", None)

    def _populate_profiles(self, prov: DynamicWatchProvider) -> None:
        profiles = self.controller.watch_manager.list_profiles(prov.provider_id)
        auto_ident = self.controller.watch_manager.resolve_ecu_identity()
        auto_hint = (
            auto_ident.get("rom_id") or auto_ident.get("part_number") or auto_ident.get("ecu_id")
        )
        auto_label = f"Auto-detected ({auto_hint})" if auto_hint else "Auto-detected"
        snap = self.controller.watch_manager.snapshot()
        active_ident = (
            dict(snap.ecu_identity)
            if snap.active
            and snap.provider_id == prov.provider_id.strip().lower()
            and snap.ecu_identity is not None
            else None
        )
        selected_idx = 0
        with QSignalBlocker(self.profile_combo):
            self.profile_combo.clear()
            self.profile_combo.addItem(auto_label, None)
            for idx, opt in enumerate(profiles, start=1):
                self.profile_combo.addItem(opt.display_name, opt)
                if (
                    selected_idx == 0
                    and active_ident is not None
                    and opt.ecu_identity
                    and all(active_ident.get(k) == v for k, v in opt.ecu_identity.items())
                ):
                    selected_idx = idx
            if selected_idx > 0:
                self.profile_combo.setCurrentIndex(selected_idx)
            self.profile_combo.setEnabled(bool(profiles))

    def _restore_saved_keys_and_divider(self, pid: str) -> int | None:
        saved_map = getattr(self.controller.settings, "dynamic_watch_selections", {}) or {}
        saved = saved_map.get(pid)
        if not isinstance(saved, dict):
            return None
        by_canon = {canonical_watch_key(k): k for k in self._signals_by_key}
        for rk in saved.get("signal_keys") or ():
            matched = (
                rk if rk in self._signals_by_key else by_canon.get(canonical_watch_key(str(rk)), "")
            )
            if matched:
                self._checked_keys.add(matched)
        raw_div = saved.get("divider")
        return raw_div if isinstance(raw_div, int) and raw_div >= 1 else None

    def _restore_initial_selection(self, prov: DynamicWatchProvider) -> None:
        self._checked_keys.clear()
        if not self._signals_by_key:
            return
        pid = prov.provider_id.strip().lower()
        snap = self.controller.watch_manager.snapshot()
        if snap.active and snap.provider_id == pid and snap.plan is not None:
            self._checked_keys.update(k for k in snap.plan.signal_keys if k in self._signals_by_key)
            desired_divider: int | None = snap.plan.divider
        else:
            desired_divider = self._restore_saved_keys_and_divider(pid)
        if desired_divider is not None:
            idx = self.divider_combo.findData(desired_divider)
            if idx >= 0:
                with QSignalBlocker(self.divider_combo):
                    self.divider_combo.setCurrentIndex(idx)
        self._selection_restored = True

    def _populate_dividers_and_presets(self) -> None:
        caps = self._caps
        allowed_divs = caps.allowed_dividers if caps is not None and caps.allowed_dividers else (1,)
        with QSignalBlocker(self.divider_combo):
            self.divider_combo.clear()
            for div in allowed_divs:
                hz_part = (
                    f" (~{caps.base_rate_hz / div:.1f} Hz)"
                    if caps is not None and caps.base_rate_hz is not None and div > 0
                    else ""
                )
                self.divider_combo.addItem(f"/{div}{hz_part}", int(div))
        show_div = len(allowed_divs) > 1
        self.divider_label.setVisible(show_div)
        self.divider_combo.setVisible(show_div)

        presets: tuple[DynamicWatchPreset, ...] = (
            self._catalog.presets if self._catalog is not None else ()
        )
        with QSignalBlocker(self.preset_combo):
            self.preset_combo.clear()
            for preset in presets:
                self.preset_combo.addItem(preset.name, preset)
            if not presets:
                self.preset_combo.addItem("No presets", None)
        self.preset_combo.setEnabled(bool(presets))
        self.apply_preset_btn.setEnabled(bool(presets))

    def _load_provider_catalog(self, prov: DynamicWatchProvider, *, restore_saved: bool) -> None:
        wm = self.controller.watch_manager
        manual = self.current_manual_identity()
        self._catalog = wm.catalog_for(prov.provider_id, ecu_identity=manual)
        try:
            self._caps = wm.capabilities_for(prov.provider_id, ecu_identity=manual)
        except Exception:  # noqa: BLE001
            self._caps = None
        if self._catalog is not None:
            self._all_signals = sorted(
                self._catalog.signals,
                key=lambda s: (s.channel.group.lower(), s.channel.label.lower(), s.key.lower()),
            )
            self._signals_by_key = {s.key: s for s in self._all_signals}
        else:
            self._all_signals = []
            self._signals_by_key = {}
        self._populate_dividers_and_presets()
        if restore_saved:
            self._restore_initial_selection(prov)
        else:
            self._checked_keys = {k for k in self._checked_keys if k in self._signals_by_key}
        self._rebuild_table()

    def _on_provider_changed(self) -> None:
        self._selection_restored = False
        prov = self.current_provider()
        if prov is None:
            self._catalog = None
            self._caps = None
            self._all_signals = []
            self._signals_by_key = {}
            self._checked_keys.clear()
            self._rebuild_table()
            return
        self._populate_profiles(prov)
        self._load_provider_catalog(prov, restore_saved=True)

    def _on_profile_changed(self) -> None:
        prov = self.current_provider()
        if prov is not None:
            self._load_provider_catalog(prov, restore_saved=not self._selection_restored)

    def _on_apply_preset(self) -> None:
        preset = self.preset_combo.currentData()
        if not isinstance(preset, DynamicWatchPreset):
            return
        self._checked_keys = {k for k in preset.signal_keys if k in self._signals_by_key}
        if preset.default_divider > 0:
            idx = self.divider_combo.findData(int(preset.default_divider))
            if idx >= 0:
                with QSignalBlocker(self.divider_combo):
                    self.divider_combo.setCurrentIndex(idx)
        self._rebuild_table()

    def _on_uncheck_all(self) -> None:
        self._checked_keys.clear()
        self._rebuild_table()

    def _rebuild_table(self) -> None:
        query = self.search_edit.text().strip().lower()
        self._visible_signals = [
            sig
            for sig in self._all_signals
            if not query
            or query in sig.channel.label.lower()
            or query in sig.key.lower()
            or query in sig.channel.group.lower()
            or query in format_watch_binding(sig).lower()
        ]
        is_dark = self._is_dark_theme()
        self._updating_table = True
        try:
            self.table.setRowCount(len(self._visible_signals))
            for row, sig in enumerate(self._visible_signals):
                name_item = QTableWidgetItem(sig.channel.label)
                name_item.setFlags(name_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                name_item.setCheckState(
                    Qt.CheckState.Checked
                    if sig.key in self._checked_keys
                    else Qt.CheckState.Unchecked
                )
                name_item.setData(Qt.ItemDataRole.UserRole, sig.key)
                tip_parts = [f"Key: {canonical_watch_key(sig.key)}", f"Group: {sig.channel.group}"]
                if sig.channel.description:
                    tip_parts.append(sig.channel.description)
                name_item.setToolTip("\n".join(tip_parts))
                self.table.setItem(row, 0, name_item)
                self.table.setItem(row, 1, QTableWidgetItem(sig.channel.unit))
                self.table.setItem(row, 2, QTableWidgetItem(format_watch_binding(sig)))
                width_item = QTableWidgetItem(f"{sig.binding.width} B")
                width_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(row, 3, width_item)
                safety_item = QTableWidgetItem("")
                apply_safety_cell_style(safety_item, sig.read_safety, is_dark=is_dark)
                self.table.setItem(row, 4, safety_item)
        finally:
            self._updating_table = False
        self._refresh_budget_and_state()

    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_table or item.column() != 0:
            return
        key = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not key:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._checked_keys.add(key)
        else:
            self._checked_keys.discard(key)
        self._refresh_budget_and_state()

    def _resolve_transport_banner(
        self,
        prov: DynamicWatchProvider,
    ) -> tuple[str, DiagnosticTargetSpec | None, bool]:
        ctrl = self.controller
        if provider_transport_mode(prov) == "protocol":
            if ctrl.watch_manager.active_protocol_session_for(prov) is not None:
                return ("", None, True)
            if ctrl.is_primary_protocol_connecting():
                return ("Connecting to ECU diagnostic polling session...", None, False)
            tgt = ctrl.watch_manager.matching_live_target_for(prov)
            name = tgt.name if tgt is not None else "diagnostic ECU"
            return (
                f"Start live diagnostic polling on {name} to apply this Dynamic Watch.",
                tgt,
                False,
            )
        if not ctrl.has_live_can_source() or ctrl.source_state != "connected":
            return ("Connect to a live CAN bus before applying CAN Dynamic Watch.", None, False)
        if ctrl.pcan_listen_only or not ctrl.control_active:
            return (
                "Passive CAN (Listen-Only) mode is active; enable Active TX (ACK) to apply.",
                None,
                False,
            )
        return ("", None, True)

    def _resolve_banner_state(
        self,
        prov: DynamicWatchProvider | None,
    ) -> tuple[str, DiagnosticTargetSpec | None, bool]:
        """Return ``(banner_text, cta_target, can_apply_bus)``."""
        ctrl = self.controller
        static_block: str = ""
        if prov is None:
            static_block = "No Dynamic Watch providers are registered by enabled plugins."
        elif ctrl.bus_exclusive_active:
            static_block = "Bus is busy with an exclusive operation."
        elif ctrl.player is not None:
            static_block = "Dynamic Watch cannot be modified while viewing a replay file."
        elif ctrl.demo_source:
            static_block = "Dynamic Watch requires a real vehicle connection (Demo active)."
        if static_block:
            return (static_block, None, False)
        assert prov is not None  # noqa: S101
        banner, cta_tgt, can_bus = self._resolve_transport_banner(prov)
        if not can_bus:
            return (banner, cta_tgt, False)
        if self._catalog is None:
            return ("Unknown ECU layout \u2013 select a profile manually above.", None, False)
        if ctrl.recorder is not None:
            return (
                (
                    "Recording is active \u2013 newly applied watch channels will not be added "
                    "to the current log file until recording is restarted."
                ),
                None,
                True,
            )
        return ("", None, True)

    def _refresh_budget_and_state(self) -> None:
        prov = self.current_provider()
        selected = self.selected_signals()
        self._preview_plan = None
        self._preview_error = ""
        if prov is not None and selected:
            try:
                self._preview_plan = self.controller.watch_manager.preview_plan(
                    prov.provider_id,
                    selected,
                    divider=self.current_divider(),
                    ecu_identity=self.current_manual_identity(),
                )
            except Exception as exc:  # noqa: BLE001
                self._preview_error = str(exc)

        self.budget_label.setText(
            format_budget_summary(
                self._preview_plan,
                self._caps,
                selected_count=len(selected),
                error_text=self._preview_error,
            )
        )
        banner_text, cta_tgt, can_bus = self._resolve_banner_state(prov)
        self._cta_target = cta_tgt
        self.banner_frame.setVisible(bool(banner_text))
        self.banner_label.setText(banner_text)
        if cta_tgt is not None and callable(self._on_connect_protocol_target):
            self.cta_btn.setText(f"Connect {cta_tgt.name}...")
            self.cta_btn.setEnabled(not self._worker_busy)
            self.cta_btn.show()
        else:
            self.cta_btn.hide()

        snap = self.controller.watch_manager.snapshot()
        can_apply = (
            not self._worker_busy
            and can_bus
            and bool(selected)
            and self._preview_plan is not None
            and not self._preview_error
        )
        self.apply_btn.setEnabled(can_apply)
        self.clear_watch_btn.setEnabled(not self._worker_busy and snap.active)
        if not self._worker_busy and not self.status_label.text():
            if snap.active:
                state_txt = "confirmed" if snap.confirmed else "pending ECU confirmation"
                self.status_label.setText(
                    f"Active watch: {snap.signal_count} signal(s) on {snap.provider_name} "
                    f"({state_txt})."
                )
            else:
                self.status_label.setText("No Dynamic Watch currently active.")

    def _on_cta_clicked(self) -> None:
        tgt = self._cta_target
        if tgt is None or not callable(self._on_connect_protocol_target):
            return
        if self._on_connect_protocol_target(tgt):
            self.status_label.setText(f"Connecting to {tgt.name}...")
            self._connect_poll_timer.start()
            self._refresh_budget_and_state()

    def _poll_cta_connect(self) -> None:
        if self._closed:
            self._connect_poll_timer.stop()
            return
        prov = self.current_provider()
        if prov is None:
            self._connect_poll_timer.stop()
            return
        if self.controller.watch_manager.active_protocol_session_for(prov) is not None:
            self._connect_poll_timer.stop()
            self._populate_profiles(prov)
            self._load_provider_catalog(prov, restore_saved=True)
            self.status_label.setText("Diagnostic polling connected; ready to apply watch.")
            return
        if not self.controller.is_primary_protocol_connecting():
            self._connect_poll_timer.stop()
            self._refresh_budget_and_state()

    def _ask_confirmation(self, title: str, message: str) -> bool:
        if self._confirm_fn is not None:
            return bool(self._confirm_fn(title, message))
        ans = QMessageBox.warning(
            self,
            title,
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ans == QMessageBox.StandardButton.Yes

    def _persist_selection(self, provider_id: str, keys: list[str], divider: int) -> None:
        pid = provider_id.strip().lower()
        existing = dict(getattr(self.controller.settings, "dynamic_watch_selections", {}) or {})
        existing[pid] = {"signal_keys": list(keys), "divider": int(divider)}
        self.controller.store_settings(dynamic_watch_selections=existing)

    def _set_busy(self, *, busy: bool) -> None:
        self._worker_busy = busy
        for widget in (
            self.provider_combo,
            self.profile_combo,
            self.preset_combo,
            self.apply_preset_btn,
            self.divider_combo,
            self.clear_selection_btn,
            self.table,
            self.apply_btn,
            self.clear_watch_btn,
            self.cta_btn,
        ):
            widget.setEnabled(not busy)
        if busy:
            if not self._cursor_active and QApplication.instance() is not None:
                QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
                self._cursor_active = True
        else:
            if self._cursor_active:
                self._cursor_active = False
                if QApplication.instance() is not None:
                    QApplication.restoreOverrideCursor()
            self._refresh_budget_and_state()

    def _start_worker(self, fn: Callable[[int], None], *, status: str) -> None:
        if self._worker_busy:
            return
        self._worker_op_id += 1
        op_id = self._worker_op_id
        self.status_label.setText(status)
        self._set_busy(busy=True)
        th = threading.Thread(
            target=fn,
            args=(op_id,),
            name=f"nulz-dynamic-watch-{op_id}",
            daemon=True,
        )
        self._worker_thread = th
        th.start()

    def _emit_worker_result(
        self,
        signal: Any,  # noqa: ANN401
        op_id: int,
        msg: str,
        *,
        ok: bool,
    ) -> None:
        if self._closed:
            return
        with contextlib.suppress(RuntimeError):
            signal.emit(op_id, ok, msg)

    def _on_apply_clicked(self) -> None:
        prov = self.current_provider()
        selected = self.selected_signals()
        if prov is None or not selected or self._worker_busy:
            return
        restricted = [sig for sig in selected if sig.read_safety == "restricted"]
        confirmed_restricted = False
        if restricted:
            names = ", ".join(sig.channel.label for sig in restricted[:5])
            if len(restricted) > 5:
                names = f"{names}, ... (+{len(restricted) - 5} more)"
            ok = self._ask_confirmation(
                "Confirm Restricted Watch Signals",
                f"The selection includes {len(restricted)} restricted signal(s): {names}.\n\n"
                "Restricted memory reads may have hardware or ECU side effects. Apply anyway?",
            )
            if not ok:
                self.status_label.setText("Apply cancelled by operator.")
                return
            confirmed_restricted = True

        pid = prov.provider_id
        divider = self.current_divider()
        manual_ident = dict(self.current_manual_identity() or {}) or None
        sel_keys = [sig.key for sig in selected]
        self._persist_selection(pid, sel_keys, divider)

        def _run(op_id: int) -> None:
            try:
                st = self.controller.watch_manager.apply(
                    pid,
                    selected,
                    divider=divider,
                    ecu_identity=manual_ident,
                    confirmed_restricted=confirmed_restricted,
                    sync_runtime=False,
                )
                if not st.active:
                    err = st.last_error or "Dynamic Watch provider did not activate plan."
                    self._emit_worker_result(
                        self._signals.apply_finished, op_id, f"Apply failed: {err}", ok=False
                    )
                    return
                snap = self.controller.watch_manager.snapshot()
                msg = (
                    f"Dynamic Watch applied ({len(selected)} signal(s))."
                    + (f" {snap.mid_recording_notice}" if snap.mid_recording_notice else "")
                    + (f" ({st.last_error})" if st.last_error else "")
                )
                self._emit_worker_result(self._signals.apply_finished, op_id, msg, ok=True)
            except Exception as exc:  # noqa: BLE001
                self._emit_worker_result(
                    self._signals.apply_finished, op_id, f"Apply failed: {exc}", ok=False
                )

        self._start_worker(_run, status=f"Applying Dynamic Watch ({len(selected)} signal(s))...")

    def _on_clear_clicked(self) -> None:
        if self._worker_busy:
            return

        def _run(op_id: int) -> None:
            try:
                st = self.controller.watch_manager.clear(notify_bus=True, sync_runtime=False)
                msg = (
                    f"Dynamic Watch cleared (warning: {st.last_error})."
                    if st.last_error
                    else "Dynamic Watch cleared."
                )
                self._emit_worker_result(self._signals.clear_finished, op_id, msg, ok=True)
            except Exception as exc:  # noqa: BLE001
                self._emit_worker_result(
                    self._signals.clear_finished, op_id, f"Clear failed: {exc}", ok=False
                )

        self._start_worker(_run, status="Clearing Dynamic Watch...")

    def _finish_worker_op(self, op_id: int) -> bool:
        if self._closed or op_id != self._worker_op_id:
            return False
        try:
            self.controller.sync_workspace_runtime()
            if callable(self._on_watch_changed):
                with contextlib.suppress(Exception):
                    self._on_watch_changed()
        finally:
            self._set_busy(busy=False)
        if self._close_after_worker:
            self._teardown_on_close()
            super().reject()
            return False
        return True

    def _on_apply_finished(self, op_id: int, ok: bool, msg: str) -> None:  # noqa: FBT001
        if not self._finish_worker_op(op_id):
            return
        self.status_label.setText(msg)
        if ok:
            self._refresh_budget_and_state()

    def _on_clear_finished(self, op_id: int, ok: bool, msg: str) -> None:  # noqa: FBT001
        if not self._finish_worker_op(op_id):
            return
        self.status_label.setText(msg)
        if ok:
            self._refresh_budget_and_state()

    def _request_close_or_defer(self) -> bool:
        if not self._worker_busy or self._close_after_worker:
            return True
        self._close_after_worker = True
        self.status_label.setText(
            "Waiting for active Dynamic Watch operation to finish (click Close again to force)..."
        )
        return False

    def _teardown_on_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._connect_poll_timer.stop()
        for sig, slot in (
            (self._signals.apply_finished, self._on_apply_finished),
            (self._signals.clear_finished, self._on_clear_finished),
        ):
            with contextlib.suppress(RuntimeError, TypeError):
                sig.disconnect(slot)
        if self._cursor_active:
            self._cursor_active = False
            if QApplication.instance() is not None:
                QApplication.restoreOverrideCursor()

    def reject(self) -> None:
        if not self._closed and not self._request_close_or_defer():
            return
        self._teardown_on_close()
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._closed and not self._request_close_or_defer():
            event.ignore()
            return
        self._teardown_on_close()
        super().closeEvent(event)


__all__ = ["DynamicWatchDialog"]
