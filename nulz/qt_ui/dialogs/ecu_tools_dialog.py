"""EcuToolsDialog: 3-tab ECU Info & Capabilities, LTV grid, and confirmed ECU Reset."""

from __future__ import annotations

import contextlib
import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nulz import analytics as dashboard_analytics
from nulz.diagnostics import (
    DiagnosticTargetSpec,
    EcuToolsProvider,
    LearningTableSnapshot,
    SsmLtvProfile,
    format_target_tooltip,
)
from nulz.protocols.base import EcuInfo, ProtocolSession
from nulz.qt_ui.dialogs._dtc_dialog_transport import (
    available_targets,
    target_bus_mismatch_tag,
    target_compatibility_reason,
)
from nulz.qt_ui.dialogs._dtc_dialog_ui import _AdapterSnapshot
from nulz.qt_ui.dialogs._ecu_tools_ops import (
    _EcuToolsWorkerSignals,
    _sync_exec_info,
    _sync_exec_ltv,
    _sync_exec_probe,
    _sync_exec_reset,
    emit_ecu_reset_lifecycle,
    format_ecu_info_clipboard,
    start_probe_capabilities_worker,
    start_read_info_worker,
    start_refresh_ltv_worker,
    start_reset_worker,
)
from nulz.qt_ui.dialogs._ecu_tools_ui import (
    build_ecu_tools_id_tab,
    build_ecu_tools_ltv_tab,
    build_ecu_tools_reset_tab,
    populate_ecu_tools_extra_table,
    populate_ltv_knock_grid,
    populate_ltv_trims_table,
    update_ecu_tools_adapter_label,
)
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from nulz_studio_sdk.api_providers import DiagnosticsRegistry
    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QTableWidget

    from nulz.protocols.base import ProtocolRegistry
    from nulz.transport.base import TransportConnection, TransportRegistry


class EcuToolsDialog(QDialog):
    """ECU Identification & Capabilities, LTV viewer, and confirmed ECU Reset dialog."""

    info_btn: QPushButton
    probe_btn: QPushButton
    copy_info_btn: QPushButton
    vin_label: QLabel
    cal_label: QLabel
    ecu_id_label: QLabel
    part_label: QLabel
    extra_table: QTableWidget
    ltv_btn: QPushButton
    trims_table: QTableWidget
    grid_table: QTableWidget
    reset_mode_combo: QComboBox
    reset_btn: QPushButton

    def __init__(  # noqa: PLR0913
        self,
        controller: object,
        *,
        session: ProtocolSession | None = None,
        ssm_profile: SsmLtvProfile | None = None,
        transport_registry: TransportRegistry | None = None,
        protocol_registry: ProtocolRegistry | None = None,
        diagnostics_registry: DiagnosticsRegistry | None = None,
        default_transport_provider: str = "",
        default_interface: str = "",
        default_channel: str = "",
        default_channel_label: str = "",
        default_bitrate: int = 500_000,
        default_transport_options: Mapping[str, object] | None = None,
        default_reset_channel: bool = False,
        connection_factory: Callable[[DiagnosticTargetSpec], TransportConnection] | None = None,
        live_bus_conflict_provider: Callable[[], str] | None = None,
        on_disconnect_live_bus: Callable[[], None] | None = None,
        on_open_connection_settings: Callable[[], bool] | None = None,
        confirm_fn: Callable[[str, str], bool] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._explicit_session = session
        self._ssm_profile = ssm_profile
        plugin_host = getattr(controller, "plugin_host", None)
        self._transport_registry: TransportRegistry | None = transport_registry
        self._protocol_registry: ProtocolRegistry | None = (
            protocol_registry
            if protocol_registry is not None
            else getattr(plugin_host, "protocols", None)
        )
        self._diagnostics_registry: DiagnosticsRegistry | None = (
            diagnostics_registry
            if diagnostics_registry is not None
            else getattr(plugin_host, "diagnostics", None)
        )
        self._transport_provider: str = (default_transport_provider or "").strip().lower()
        self._transport_interface: str = (default_interface or "").strip().lower()
        self._channel: str = (default_channel or "").strip()
        self._channel_label: str = (default_channel_label or "").strip()
        self._bitrate: int = int(default_bitrate or 500_000)
        self._transport_options: dict[str, object] = dict(default_transport_options or {})
        self._reset_channel: bool = bool(default_reset_channel)
        self._connection_factory = connection_factory
        self._live_bus_conflict_provider = live_bus_conflict_provider
        self._on_disconnect_live_bus = on_disconnect_live_bus
        self._on_open_connection_settings = on_open_connection_settings
        self._confirm_fn = confirm_fn
        self._last_ltv: LearningTableSnapshot | None = None
        self._extra_rows: dict[str, str] = {}
        self._closed = False
        self._close_after_worker = False
        self._worker_busy = False
        self._worker_op_id = 0
        self._worker_thread: threading.Thread | None = None
        self._cursor_active = False

        self._signals = _EcuToolsWorkerSignals()
        self._signals.info_finished.connect(self._on_worker_info_finished)
        self._signals.probe_finished.connect(self._on_worker_probe_finished)
        self._signals.ltv_finished.connect(self._on_worker_ltv_finished)
        self._signals.reset_finished.connect(self._on_worker_reset_finished)

        self._build_dialog_layout()
        self._update_adapter_label()
        self._populate_sessions()
        self.session_combo.currentIndexChanged.connect(self._on_session_changed)
        self._sync_controls()

    def _build_dialog_layout(self) -> None:
        self.setWindowTitle("ECU Tools & Learning Table View (LTV)")
        self.setMinimumSize(740, 520)

        root = QVBoxLayout(self)
        root.setSpacing(8)
        root.addLayout(self._build_adapter_bar())
        root.addLayout(self._build_session_bar())

        self.tabs = QTabWidget(self)
        self.tabs.addTab(build_ecu_tools_id_tab(self), "Identification && Capabilities")
        self.tabs.addTab(build_ecu_tools_ltv_tab(self), "Learning Table Values")
        self.tabs.addTab(build_ecu_tools_reset_tab(self), "Reset")
        root.addWidget(self.tabs, 1)

        self.status_label = QLabel("Ready.", self)
        root.addWidget(self.status_label)

        close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        close_box.rejected.connect(self.reject)
        root.addWidget(close_box)
        set_ui_ids(
            [
                (self, "dialog.ecu_tools"),
                (self.session_combo, "dialog.ecu_tools.session"),
                (self.tabs, "dialog.ecu_tools.tabs"),
                (self.info_btn, "dialog.ecu_tools.info_btn"),
                (self.probe_btn, "dialog.ecu_tools.probe_btn"),
                (self.copy_info_btn, "dialog.ecu_tools.copy_info_btn"),
                (self.extra_table, "dialog.ecu_tools.extra_table"),
                (self.ltv_btn, "dialog.ecu_tools.ltv_btn"),
                (self.trims_table, "dialog.ecu_tools.trims_table"),
                (self.grid_table, "dialog.ecu_tools.grid_table"),
                (self.reset_mode_combo, "dialog.ecu_tools.reset_mode"),
                (self.reset_btn, "dialog.ecu_tools.reset_btn"),
                (self.status_label, "dialog.ecu_tools.status"),
            ]
        )

    def _build_adapter_bar(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.adapter_label = QLabel("", self)
        row.addWidget(self.adapter_label, 1)
        self.connection_btn = QPushButton("Connection...", self)
        self.connection_btn.clicked.connect(self._open_connection_settings)
        self.connection_btn.setVisible(callable(self._on_open_connection_settings))
        row.addWidget(self.connection_btn)
        return row

    def _build_session_bar(self) -> QHBoxLayout:
        top = QHBoxLayout()
        top.addWidget(QLabel("Target / Session:"))
        self.session_combo = QComboBox(self)
        top.addWidget(self.session_combo, 1)
        return top

    def _update_adapter_label(self) -> None:
        update_ecu_tools_adapter_label(self)

    def _adapter_snapshot(self) -> _AdapterSnapshot:
        return _AdapterSnapshot(
            provider_id=self._transport_provider,
            interface=self._transport_interface,
            channel=self._channel,
            bitrate=self._bitrate,
            reset_channel=self._reset_channel,
            transport_options=dict(self._transport_options),
        )

    def _current_selection_key(self) -> tuple[str, object]:
        if self.session_combo.currentIndex() < 0:
            return ("none", None)
        data = self.session_combo.currentData()
        if isinstance(data, DiagnosticTargetSpec):
            return ("target", data.target_id.strip().lower())
        if isinstance(data, ProtocolSession):
            return ("session", data)
        return ("model", None)

    def _restore_selection_key(self, key: tuple[str, object]) -> None:
        kind, val = key
        if kind == "none":
            return
        for idx in range(self.session_combo.count()):
            data = self.session_combo.itemData(idx)
            if kind == "model" and data is None:
                self.session_combo.setCurrentIndex(idx)
                return
            if (
                kind == "target"
                and isinstance(data, DiagnosticTargetSpec)
                and data.target_id.strip().lower() == val
            ):
                self.session_combo.setCurrentIndex(idx)
                return
            if kind == "session" and data is val:
                self.session_combo.setCurrentIndex(idx)
                return

    def sync_connection_settings(  # noqa: PLR0913
        self,
        *,
        provider_id: str,
        interface: str,
        channel: str,
        bitrate: int,
        channel_label: str = "",
        transport_options: Mapping[str, object] | None = None,
    ) -> None:
        """Refresh adapter settings after the user edits Settings -> Connection."""
        prev_key = self._current_selection_key()
        self._transport_provider = (provider_id or "").strip().lower()
        self._transport_interface = (interface or "").strip().lower()
        self._channel = (channel or "").strip()
        self._channel_label = (channel_label or "").strip()
        self._bitrate = int(bitrate or 500_000)
        if transport_options is not None:
            self._transport_options = dict(transport_options)
        self._update_adapter_label()
        with QSignalBlocker(self.session_combo):
            self._populate_sessions()
            self._restore_selection_key(prev_key)
        self._sync_controls()

    def _open_connection_settings(self) -> None:
        if not self._worker_busy and callable(self._on_open_connection_settings):
            self._on_open_connection_settings()

    def _populate_sessions(self) -> None:
        self.session_combo.clear()
        if self._explicit_session is not None:
            self.session_combo.addItem(
                f"{self._explicit_session.protocol_id} (active)",
                self._explicit_session,
            )
        sessions = getattr(self.controller, "_protocol_sessions", {})
        meta_fn = getattr(self.controller, "protocol_session_meta", None)
        for sid, entry in sessions.items():
            sess = entry[0]
            if sess is self._explicit_session:
                continue
            meta = meta_fn(sid) if callable(meta_fn) else None
            label = (
                f"{meta.display_name} (active)"
                if meta is not None and meta.display_name
                else f"{sid} ({sess.protocol_id})"
            )
            self.session_combo.addItem(label, sess)
        if self._transport_registry is not None or self._connection_factory is not None:
            for tgt in available_targets(self):
                mismatch = target_bus_mismatch_tag(self, tgt)
                lbl = f"{tgt.name} [requires {mismatch}]" if mismatch else tgt.name
                self.session_combo.addItem(lbl, tgt)
                tip = format_target_tooltip(tgt)
                if tip:
                    self.session_combo.setItemData(
                        self.session_combo.count() - 1,
                        tip,
                        Qt.ItemDataRole.ToolTipRole,
                    )
        has_model = getattr(self.controller, "model", None) is not None
        if has_model or self.session_combo.count() == 0:
            self.session_combo.addItem("Live / Replay Telemetry Model (read-only LTV)", None)
            is_replay = getattr(self.controller, "player", None) is not None
            if is_replay and self._explicit_session is None and not sessions:
                self.session_combo.setCurrentIndex(self.session_combo.count() - 1)

    def current_session(self) -> ProtocolSession | None:
        data = self.session_combo.currentData()
        return data if isinstance(data, ProtocolSession) else None

    def current_target(self) -> DiagnosticTargetSpec | None:
        data = self.session_combo.currentData()
        return data if isinstance(data, DiagnosticTargetSpec) else None

    def _provider(self) -> EcuToolsProvider:
        return EcuToolsProvider(self.current_session())

    def _set_status(self, text: str, tooltip: str = "") -> None:
        self.status_label.setText(text)
        self.status_label.setToolTip(tooltip)

    def _set_busy_ui(self, *, busy: bool) -> None:
        self._worker_busy = bool(busy)
        if busy:
            self.info_btn.setEnabled(False)
            self.probe_btn.setEnabled(False)
            self.ltv_btn.setEnabled(False)
            self.reset_btn.setEnabled(False)
            self.reset_mode_combo.setEnabled(False)
            self.session_combo.setEnabled(False)
            self.connection_btn.setEnabled(False)
            if not self._cursor_active and QApplication.instance() is not None:
                QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
                self._cursor_active = True
        else:
            if self._cursor_active:
                self._cursor_active = False
                if QApplication.instance() is not None:
                    QApplication.restoreOverrideCursor()
            self.session_combo.setEnabled(True)
            self.connection_btn.setEnabled(True)
            self._sync_controls()

    @contextmanager
    def _busy(self) -> Generator[None, None, None]:
        self._set_busy_ui(busy=True)
        try:
            yield
        finally:
            self._set_busy_ui(busy=False)

    def _request_close_or_defer(self) -> bool:
        if not self._worker_busy or self._close_after_worker:
            return True
        self._close_after_worker = True
        self._set_status(
            "Waiting for active ECU operation to finish before closing "
            "(click Close again to force)..."
        )
        return False

    def _teardown_on_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for sig, slot in (
            (self._signals.info_finished, self._on_worker_info_finished),
            (self._signals.probe_finished, self._on_worker_probe_finished),
            (self._signals.ltv_finished, self._on_worker_ltv_finished),
            (self._signals.reset_finished, self._on_worker_reset_finished),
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

    def _ensure_bus_available(self) -> bool:
        reason = (
            (self._live_bus_conflict_provider() or "").strip()
            if callable(self._live_bus_conflict_provider)
            else ""
        )
        if not reason:
            return True
        if not callable(self._on_disconnect_live_bus):
            self._set_status(f"Adapter is busy ({reason}). Stop live capture first.")
            return False
        ok = self._ask_confirmation(
            "Disconnect Live Stream",
            f"The adapter is currently in use ({reason}).\n\n"
            "Disconnect the live telemetry stream so ECU Tools can query the vehicle?",
        )
        if not ok:
            self._set_status("Operation cancelled while live telemetry stream is active.")
            return False
        prev_key = self._current_selection_key()
        try:
            self._on_disconnect_live_bus()
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"Could not disconnect live stream: {exc}")
            return False
        with QSignalBlocker(self.session_combo):
            self._populate_sessions()
            self._restore_selection_key(prev_key)
        self._sync_controls()
        remaining = (
            (self._live_bus_conflict_provider() or "").strip()
            if callable(self._live_bus_conflict_provider)
            else ""
        )
        if remaining:
            self._set_status(f"Adapter is still busy ({remaining}).")
            return False
        return True

    def _on_session_changed(self) -> None:
        self.vin_label.setText("--")
        self.cal_label.setText("--")
        self.ecu_id_label.setText("--")
        self.part_label.setText("--")
        self._extra_rows.clear()
        self.extra_table.setRowCount(0)
        self._last_ltv = None
        self.trims_table.setRowCount(0)
        self.grid_table.setRowCount(0)
        self.grid_table.setColumnCount(0)
        self._sync_controls()

    def _desired_reset_modes(
        self,
        sess: ProtocolSession | None,
        tgt: DiagnosticTargetSpec | None,
    ) -> list[tuple[str, str]]:
        if sess is not None:
            return [(lbl, key) for key, lbl in EcuToolsProvider(sess).supported_reset_modes()]
        if tgt is not None and self._protocol_registry is not None:
            with contextlib.suppress(KeyError):
                prov = self._protocol_registry.get(tgt.protocol_id)
                modes_fn = getattr(prov, "supported_reset_modes", None)
                if callable(modes_fn):
                    parsed = [
                        (str(lbl).strip(), str(m).strip().lower())
                        for m, lbl in modes_fn()
                        if str(m).strip()
                    ]
                    if parsed:
                        return parsed
        return [("Reset Learned Values / Clear DTCs", "learned")]

    def _sync_reset_mode_combo(self, desired_modes: list[tuple[str, str]]) -> None:
        prev_mode = str(self.reset_mode_combo.currentData() or "learned")
        existing = [
            (self.reset_mode_combo.itemText(i), str(self.reset_mode_combo.itemData(i) or ""))
            for i in range(self.reset_mode_combo.count())
        ]
        if existing != desired_modes:
            with QSignalBlocker(self.reset_mode_combo):
                self.reset_mode_combo.clear()
                for lbl, key in desired_modes:
                    self.reset_mode_combo.addItem(lbl, key)
                idx = self.reset_mode_combo.findData(prev_mode)
                self.reset_mode_combo.setCurrentIndex(max(idx, 0))

    def _sync_controls(self) -> None:
        sess = self.current_session()
        tgt = self.current_target()
        has_model = getattr(self.controller, "model", None) is not None
        self._sync_reset_mode_combo(self._desired_reset_modes(sess, tgt))

        if sess is not None:
            conn = getattr(sess, "connection", None)
            cfg = getattr(conn, "config", None) if conn is not None else None
            listen_only = bool(getattr(cfg, "listen_only", True))
            is_open = bool(getattr(sess, "is_open", False) and getattr(conn, "is_open", False))
            can_tx = is_open and not listen_only
            self.info_btn.setEnabled(can_tx)
            self.probe_btn.setEnabled(can_tx)
            self.reset_btn.setEnabled(can_tx)
            self.reset_mode_combo.setEnabled(can_tx)
            self.ltv_btn.setEnabled(can_tx)
            if not is_open:
                self._set_status(
                    "Selected diagnostic session is closed; active ECU Info / Reset disabled."
                )
            elif listen_only:
                self._set_status(
                    "Session is in listen-only mode; active ECU Info / Reset disabled."
                )
            else:
                self._set_status(f"Ready ({sess.protocol_id}).")
            return

        if tgt is not None:
            incompat = target_compatibility_reason(self, tgt)
            can_run = not incompat
            self.info_btn.setEnabled(can_run)
            self.probe_btn.setEnabled(can_run)
            self.ltv_btn.setEnabled(can_run)
            self.reset_btn.setEnabled(can_run and tgt.supports_clear)
            self.reset_mode_combo.setEnabled(can_run and tgt.supports_clear)
            self._set_status(incompat or f"Ready ({tgt.name}).")
            return

        self.info_btn.setEnabled(False)
        self.probe_btn.setEnabled(False)
        self.reset_btn.setEnabled(False)
        self.reset_mode_combo.setEnabled(False)
        self.ltv_btn.setEnabled(has_model)
        self._set_status("Ready (telemetry model read-only LTV).")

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

    def _confirm_reset_prompt(self, mode_label: str, scope: str) -> bool:
        ok = self._ask_confirmation(
            "Confirm ECU Reset",
            f"Execute '{mode_label}' on {scope}?\n\n"
            "WARNING: Ensure ignition is ON with engine OFF. Learned fuel trims, IAM, "
            "and diagnostic readiness monitors may be erased.",
        )
        if not ok:
            self._set_status("ECU Reset cancelled by operator.")
        return ok

    def _render_extra_table(self) -> None:
        populate_ecu_tools_extra_table(self.extra_table, self._extra_rows)

    def _apply_ecu_info(self, info: EcuInfo, status: str) -> None:
        self.vin_label.setText(info.vin or "--")
        cal_txt = info.cal_id or "--"
        if info.cvn:
            cal_txt = f"{cal_txt}  (CVN: {info.cvn})"
        self.cal_label.setText(cal_txt)
        self.ecu_id_label.setText(info.ecu_id or "--")
        self.part_label.setText(info.part_number or "--")
        if info.extra:
            for k, v in info.extra.items():
                self._extra_rows[str(k)] = str(v)
            self._render_extra_table()
        self._set_status(status)

    def _apply_probe_caps(self, caps: Mapping[str, str], status: str) -> None:
        for k, v in caps.items():
            self._extra_rows[str(k)] = str(v)
        self._render_extra_table()
        self._set_status(status)

    def _apply_ltv_snapshot(self, snap: LearningTableSnapshot, status: str) -> None:
        self._last_ltv = snap
        self._populate_trims_table(snap)
        self._populate_knock_grid(snap)
        self._set_status(status)

    def _start_worker(
        self,
        fn: Callable[[int], None],
        *,
        initial_status: str = "",
    ) -> None:
        if self._worker_busy:
            return
        self._worker_op_id += 1
        op_id = self._worker_op_id
        self._set_busy_ui(busy=True)
        if initial_status:
            self._set_status(initial_status)
        th = threading.Thread(
            target=fn,
            args=(op_id,),
            name=f"nulz-ecu-tools-{op_id}",
            daemon=True,
        )
        self._worker_thread = th
        th.start()

    def _finish_worker_op(self, op_id: int) -> bool:
        if self._closed or op_id != self._worker_op_id:
            return False
        self._set_busy_ui(busy=False)
        if self._close_after_worker:
            self._teardown_on_close()
            super().reject()
            return False
        return True

    def _on_worker_info_finished(
        self, op_id: int, info: object, msg: str, err: str, tech: str
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err or not isinstance(info, EcuInfo):
            dashboard_analytics.track(
                "ecu_tools_action", {"action": "read_id", "outcome": "failed"}
            )
            self._set_status(err or "Read ECU Info failed.", tech)
            return
        dashboard_analytics.track("ecu_tools_action", {"action": "read_id", "outcome": "ok"})
        self._apply_ecu_info(info, msg)

    def _on_worker_probe_finished(
        self, op_id: int, caps: object, msg: str, err: str, tech: str
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err or not isinstance(caps, dict):
            dashboard_analytics.track("ecu_tools_action", {"action": "probe", "outcome": "failed"})
            self._set_status(err or "Probe Capabilities failed.", tech)
            return
        dashboard_analytics.track("ecu_tools_action", {"action": "probe", "outcome": "ok"})
        self._apply_probe_caps(caps, msg)

    def _on_worker_ltv_finished(
        self, op_id: int, snap: object, msg: str, err: str, tech: str
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err or not isinstance(snap, LearningTableSnapshot):
            dashboard_analytics.track(
                "ecu_tools_action", {"action": "read_ltv", "outcome": "failed"}
            )
            self._set_status(err or "Refresh LTV failed.", tech)
            return
        dashboard_analytics.track("ecu_tools_action", {"action": "read_ltv", "outcome": "ok"})
        self._apply_ltv_snapshot(snap, msg)

    def _on_worker_reset_finished(
        self,
        op_id: int,
        ok: bool,  # noqa: FBT001
        detail: str,
        err: str,
        tech: str,
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        mode = str(self.reset_mode_combo.currentData() or "learned")
        action = "learned_reset" if mode == "learned" else "ecu_reset"
        if not ok:
            dashboard_analytics.track("ecu_tools_action", {"action": action, "outcome": "failed"})
            self._set_status(err or "ECU Reset failed.", tech)
            return
        dashboard_analytics.track("ecu_tools_action", {"action": action, "outcome": "ok"})
        self._set_status(detail)

    def _on_read_ecu_info_clicked(self) -> None:
        if not self._worker_busy:
            start_read_info_worker(self)

    def _on_probe_capabilities_clicked(self) -> None:
        if not self._worker_busy:
            start_probe_capabilities_worker(self)

    def _on_refresh_ltv_clicked(self) -> None:
        if not self._worker_busy:
            start_refresh_ltv_worker(self)

    def _on_execute_reset_clicked(self) -> None:
        if not self._worker_busy:
            start_reset_worker(self)

    def copy_ecu_info(self) -> str:
        """Copy ECU identification and extended capability rows to the clipboard."""
        text = format_ecu_info_clipboard(
            vin=self.vin_label.text(),
            cal=self.cal_label.text(),
            ecu_id=self.ecu_id_label.text(),
            part_number=self.part_label.text(),
            extra_rows=self._extra_rows,
        )
        QApplication.clipboard().setText(text)
        self._set_status("Copied ECU identification to clipboard.")
        return text

    def read_ecu_info(self) -> EcuInfo | None:
        try:
            with self._busy():
                info = _sync_exec_info(self)
        except Exception as exc:  # noqa: BLE001
            dashboard_analytics.track(
                "ecu_tools_action", {"action": "read_id", "outcome": "failed"}
            )
            self._set_status(f"Read ECU Info failed: {exc}")
            return None
        if info is None:
            return None
        dashboard_analytics.track("ecu_tools_action", {"action": "read_id", "outcome": "ok"})
        self._apply_ecu_info(info, f"ECU identification loaded ({info.protocol_id}).")
        return info

    def probe_capabilities(self) -> dict[str, str]:
        try:
            with self._busy():
                caps = _sync_exec_probe(self)
        except Exception as exc:  # noqa: BLE001
            dashboard_analytics.track("ecu_tools_action", {"action": "probe", "outcome": "failed"})
            self._set_status(f"Probe Capabilities failed: {exc}")
            return {}
        if caps is None:
            return {}
        dashboard_analytics.track("ecu_tools_action", {"action": "probe", "outcome": "ok"})
        self._apply_probe_caps(caps, f"Probed {len(caps)} capability row(s).")
        return dict(caps)

    def refresh_ltv(self) -> LearningTableSnapshot | None:
        try:
            with self._busy():
                snap = _sync_exec_ltv(self)
        except Exception as exc:  # noqa: BLE001
            dashboard_analytics.track(
                "ecu_tools_action", {"action": "read_ltv", "outcome": "failed"}
            )
            self._set_status(f"Refresh LTV failed: {exc}")
            return None
        if snap is None:
            return None
        dashboard_analytics.track("ecu_tools_action", {"action": "read_ltv", "outcome": "ok"})
        self._apply_ltv_snapshot(snap, snap.note or f"LTV updated ({snap.protocol_id}).")
        return snap

    def _populate_trims_table(self, snap: LearningTableSnapshot) -> None:
        populate_ltv_trims_table(self.trims_table, snap)

    def _populate_knock_grid(self, snap: LearningTableSnapshot) -> None:
        populate_ltv_knock_grid(self.grid_table, snap)

    def execute_reset(self) -> bool:
        mode = str(self.reset_mode_combo.currentData() or "learned")
        mode_label = self.reset_mode_combo.currentText()
        reset_action = "learned_reset" if mode == "learned" else "ecu_reset"
        try:
            with self._busy():
                ok, detail = _sync_exec_reset(self, mode, mode_label)
        except Exception as exc:  # noqa: BLE001
            dashboard_analytics.track(
                "ecu_tools_action", {"action": reset_action, "outcome": "failed"}
            )
            self._set_status(f"ECU Reset failed: {exc}")
            return False
        if not ok:
            if detail:
                self._set_status(detail)
            return False
        dashboard_analytics.track("ecu_tools_action", {"action": reset_action, "outcome": "ok"})
        emit_ecu_reset_lifecycle(self.controller)
        self._set_status(detail)
        return True
