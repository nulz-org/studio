"""DtcManagerDialog: protocol-agnostic DTC read, Freeze Frame view, and confirmed Clear DTC."""

from __future__ import annotations

import contextlib
import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING, TypeVar, cast

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QMessageBox,
    QWidget,
)

from nulz import analytics as dashboard_analytics
from nulz.diagnostics import (
    DiagnosticsProvider,
    DiagnosticTargetSpec,
    DtcDescriptionCatalog,
    format_diagnostic_error,
    format_target_tooltip,
)
from nulz.model import format_bitrate_label
from nulz.protocols.base import DtcEntry, ProtocolSession
from nulz.qt_ui.dialogs._dtc_dialog_ops import (
    clear_dtcs_sync,
    on_clear_clicked,
    on_freeze_clicked,
    on_read_clicked,
    read_dtcs_sync,
    read_freeze_frame_sync,
)
from nulz.qt_ui.dialogs._dtc_dialog_transport import (
    available_targets,
    can_share_scan_connection,
    compatible_targets_for_scan,
    create_target_session,
    open_target_connection,
    run_on_target,
    run_read_single_target,
    run_scan_all_targets,
    target_bus_mismatch_tag,
    target_compatibility_reason,
)
from nulz.qt_ui.dialogs._dtc_dialog_ui import (
    _ALL_TARGETS_SENTINEL,
    _AdapterSnapshot,
    _DtcWorkerSignals,
    _opt_int,
    _transport_kind_for,
    build_dtc_dialog_ui,
    populate_dtc_table,
    render_freeze_frame,
    sync_dtc_controls,
)
from nulz.transport.sm2_defs import format_sm2_channel_label

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QCheckBox, QComboBox, QLabel, QPushButton, QTableWidget

    from nulz.diagnostics import FreezeFrameSnapshot
    from nulz.plugins.api import DiagnosticsRegistry, ProtocolRegistry, TransportRegistry
    from nulz.transport.base import TransportConnection

_T = TypeVar("_T")

__all__ = [
    "_ALL_TARGETS_SENTINEL",
    "DtcManagerDialog",
    "_AdapterSnapshot",
    "_DtcWorkerSignals",
    "_opt_int",
    "_transport_kind_for",
]


class DtcManagerDialog(QDialog):
    """Protocol-agnostic DTC Manager backed by ``DiagnosticsProvider`` and plugin module targets."""

    adapter_label: QLabel
    connection_btn: QPushButton
    _conn_bar_widgets: tuple[QWidget, ...]
    session_combo: QComboBox
    pending_cb: QCheckBox
    permanent_cb: QCheckBox
    read_btn: QPushButton
    freeze_btn: QPushButton
    clear_btn: QPushButton
    dtc_table: QTableWidget
    ff_header_label: QLabel
    ff_table: QTableWidget
    status_label: QLabel

    def __init__(  # noqa: PLR0913
        self,
        controller: object,
        *,
        session: ProtocolSession | None = None,
        rom_session: object = None,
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
        self._rom_session = rom_session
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
        self._entries: list[tuple[str, DtcEntry]] = []
        self._closed = False
        self._close_after_worker = False
        self._worker_busy = False
        self._worker_cancellable = False
        self._worker_op_id = 0
        self._cancel_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._cursor_active = False

        self._signals = _DtcWorkerSignals()
        self._signals.progress.connect(self._on_worker_progress)
        self._signals.read_finished.connect(self._on_worker_read_finished)
        self._signals.freeze_finished.connect(self._on_worker_freeze_finished)
        self._signals.clear_finished.connect(self._on_worker_clear_finished)

        self.setWindowTitle("DTC Manager")
        self.setMinimumSize(760, 500)
        build_dtc_dialog_ui(self)

        self._update_adapter_label()
        self._populate_sessions()
        self.session_combo.currentIndexChanged.connect(self._on_session_changed)
        self._sync_controls()

    def _current_selection_key(self) -> tuple[str, object]:
        data = self.session_combo.currentData()
        if data == _ALL_TARGETS_SENTINEL:
            return ("all", _ALL_TARGETS_SENTINEL)
        if isinstance(data, DiagnosticTargetSpec):
            return ("target", data.target_id.strip().lower())
        if isinstance(data, ProtocolSession):
            return ("session", data)
        return ("none", None)

    def _restore_selection_key(self, key: tuple[str, object]) -> None:
        kind, val = key
        if kind == "none":
            return
        for idx in range(self.session_combo.count()):
            data = self.session_combo.itemData(idx)
            if kind == "all" and data == _ALL_TARGETS_SENTINEL:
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
        if self._worker_busy:
            return
        if callable(self._on_open_connection_settings):
            self._on_open_connection_settings()

    def _update_adapter_label(self) -> None:
        if self._connection_factory is not None and self._transport_registry is None:
            self.adapter_label.setText("Adapter: custom diagnostic connection")
            return
        if self._transport_registry is None:
            self.adapter_label.setText("")
            return
        ch_disp = (
            self._channel_label
            or (
                format_sm2_channel_label(self._channel)
                if (self._transport_provider == "sm2" and self._channel)
                else self._channel
            )
            or "(not selected)"
        )
        proto = (
            f"{self._transport_provider}/{self._transport_interface}"
            if self._transport_interface
            else (self._transport_provider or "none")
        )
        if self._transport_provider == "serial-kline":
            self.adapter_label.setText(f"Adapter: {proto} · {ch_disp}")
            return
        br_txt = format_bitrate_label(self._bitrate, can_unit="kbps")
        self.adapter_label.setText(f"Adapter: {proto} · {ch_disp} · {br_txt}")

    def _available_targets(self) -> list[DiagnosticTargetSpec]:
        return available_targets(self)

    def _adapter_snapshot(self) -> _AdapterSnapshot:
        return _AdapterSnapshot(
            provider_id=self._transport_provider,
            interface=self._transport_interface,
            channel=self._channel,
            bitrate=self._bitrate,
            reset_channel=self._reset_channel,
            transport_options=dict(self._transport_options),
        )

    def _request_close_or_defer(self) -> bool:
        """Defer closing until an in-flight hardware operation exits cleanly (2nd close forces)."""
        if not self._worker_busy or self._close_after_worker:
            return True
        self._close_after_worker = True
        self._cancel_event.set()
        self.read_btn.setEnabled(False)
        self._set_status(
            "Waiting for active diagnostic operation to finish before closing "
            "(click Close again to force)..."
        )
        return False

    def _teardown_on_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_event.set()
        for sig, slot in (
            (self._signals.progress, self._on_worker_progress),
            (self._signals.read_finished, self._on_worker_read_finished),
            (self._signals.freeze_finished, self._on_worker_freeze_finished),
            (self._signals.clear_finished, self._on_worker_clear_finished),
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

    def _target_bus_mismatch_tag(self, target: DiagnosticTargetSpec) -> str:
        return target_bus_mismatch_tag(self, target)

    def _target_compatibility_reason(self, target: DiagnosticTargetSpec) -> str:
        return target_compatibility_reason(self, target)

    def _compatible_targets_for_scan(self) -> list[DiagnosticTargetSpec]:
        return compatible_targets_for_scan(self)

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
            lbl = (
                f"{meta.display_name} (active)"
                if meta is not None and meta.display_name
                else f"{sid} ({sess.protocol_id})"
            )
            self.session_combo.addItem(lbl, sess)

        if self._transport_registry is not None or self._connection_factory is not None:
            targets = self._available_targets()
            compat_scan = self._compatible_targets_for_scan()
            if len(compat_scan) >= 2:
                self.session_combo.addItem(
                    f"All Compatible Modules ({len(compat_scan)} modules · Scan)",
                    _ALL_TARGETS_SENTINEL,
                )
            for tgt in targets:
                mismatch = self._target_bus_mismatch_tag(tgt)
                lbl = f"{tgt.name} [requires {mismatch}]" if mismatch else tgt.name
                self.session_combo.addItem(lbl, tgt)
                tip = format_target_tooltip(tgt)
                if tip:
                    self.session_combo.setItemData(
                        self.session_combo.count() - 1,
                        tip,
                        Qt.ItemDataRole.ToolTipRole,
                    )

        if self.session_combo.count() == 0:
            self.session_combo.addItem("No active diagnostic session", None)

    def current_session(self) -> ProtocolSession | None:
        data = self.session_combo.currentData()
        return data if isinstance(data, ProtocolSession) else None

    def current_target(self) -> DiagnosticTargetSpec | None:
        data = self.session_combo.currentData()
        return data if isinstance(data, DiagnosticTargetSpec) else None

    def is_scan_all_selected(self) -> bool:
        return bool(self.session_combo.currentData() == _ALL_TARGETS_SENTINEL)

    def _build_catalog(self, session: ProtocolSession | None = None) -> DtcDescriptionCatalog:
        providers = (
            self._diagnostics_registry.providers() if self._diagnostics_registry is not None else ()
        )
        return DtcDescriptionCatalog(
            logger_def=getattr(session, "logger_def", None)
            or getattr(self.controller, "logger_xml_definition", None),
            rom_session=self._rom_session,
            providers=providers,
        )

    def _active_session_target_id(self, sess: ProtocolSession) -> str:
        sid_fn = getattr(self.controller, "protocol_session_id_for", None)
        meta_fn = getattr(self.controller, "protocol_session_meta", None)
        sid = sid_fn(sess) if callable(sid_fn) else None
        meta = meta_fn(sid) if (sid is not None and callable(meta_fn)) else None
        if meta is not None and meta.target_id:
            return str(meta.target_id)
        return sess.protocol_id

    def _provider(self) -> DiagnosticsProvider | None:
        sess = self.current_session()
        if sess is None:
            return None
        tgt = self.current_target()
        eff_target_id = tgt.target_id if tgt is not None else self._active_session_target_id(sess)
        return DiagnosticsProvider.for_session(
            sess,
            catalog=self._build_catalog(sess),
            target_id=eff_target_id,
            diagnostics_registry=self._diagnostics_registry,
        )

    def _set_busy_ui(self, *, busy: bool, cancellable: bool = False) -> None:
        self._worker_busy = bool(busy)
        self._worker_cancellable = bool(busy and cancellable)
        if busy:
            self.read_btn.setText("Cancel Scan" if cancellable else "Read DTCs")
            self.read_btn.setEnabled(cancellable)
            self.freeze_btn.setEnabled(False)
            self.clear_btn.setEnabled(False)
            self.session_combo.setEnabled(False)
            self.connection_btn.setEnabled(False)
            self.pending_cb.setEnabled(False)
            self.permanent_cb.setEnabled(False)
            if not self._cursor_active and QApplication.instance() is not None:
                QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
                self._cursor_active = True
        else:
            self.read_btn.setText("Read DTCs")
            if self._cursor_active:
                self._cursor_active = False
                if QApplication.instance() is not None:
                    QApplication.restoreOverrideCursor()
            self.session_combo.setEnabled(True)
            self.connection_btn.setEnabled(True)
            self._sync_controls()

    @contextmanager
    def _busy(self) -> Generator[None, None, None]:
        self._set_busy_ui(busy=True, cancellable=False)
        try:
            yield
        finally:
            self._set_busy_ui(busy=False)

    def _on_session_changed(self) -> None:
        self._entries.clear()
        self.dtc_table.setRowCount(0)
        self.ff_table.setRowCount(0)
        self.ff_header_label.setText("No freeze frame loaded.")
        self._sync_controls()

    def _set_status(self, text: str, tooltip: str = "") -> None:
        self.status_label.setText(text)
        self.status_label.setToolTip(tooltip)

    def _sync_controls(self) -> None:
        sync_dtc_controls(self)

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
            "Disconnect the live telemetry stream so DTC Manager can query the vehicle?",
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

    def _open_target_connection(
        self,
        target: DiagnosticTargetSpec,
        adapter: _AdapterSnapshot | None = None,
    ) -> tuple[TransportConnection, bool]:
        return open_target_connection(self, target, adapter)

    def _can_share_scan_connection(
        self,
        targets: list[DiagnosticTargetSpec],
        adapter: _AdapterSnapshot | None = None,
    ) -> bool:
        return can_share_scan_connection(self, targets, adapter)

    def _create_target_session(
        self,
        target: DiagnosticTargetSpec,
        conn: TransportConnection,
    ) -> ProtocolSession:
        return create_target_session(self, target, conn)

    def _run_on_target(
        self,
        tgt: DiagnosticTargetSpec,
        adapter: _AdapterSnapshot,
        catalog: DtcDescriptionCatalog,
        fn: Callable[[DiagnosticsProvider], _T],
    ) -> _T:
        return run_on_target(self, tgt, adapter, catalog, fn)

    def _populate_dtc_table(self, rows: list[tuple[str, str, DtcEntry]]) -> None:
        populate_dtc_table(self, rows)

    def _run_read_single_target(
        self,
        tgt: DiagnosticTargetSpec,
        adapter: _AdapterSnapshot,
        catalog: DtcDescriptionCatalog,
        *,
        include_pending: bool,
        include_permanent: bool,
    ) -> tuple[list[tuple[str, str, DtcEntry]], str]:
        return run_read_single_target(
            self,
            tgt,
            adapter,
            catalog,
            include_pending=include_pending,
            include_permanent=include_permanent,
        )

    def _run_scan_all_targets(  # noqa: PLR0913
        self,
        targets: list[DiagnosticTargetSpec],
        adapter: _AdapterSnapshot,
        catalog: DtcDescriptionCatalog,
        *,
        include_pending: bool,
        include_permanent: bool,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[list[tuple[str, str, DtcEntry]], str]:
        return run_scan_all_targets(
            self,
            targets,
            adapter,
            catalog,
            include_pending=include_pending,
            include_permanent=include_permanent,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )

    def _apply_read_result(self, rows: list[tuple[str, str, DtcEntry]], status: str) -> None:
        self._populate_dtc_table(rows)
        self._set_status(status)

    def _apply_clear_result(self, status: str) -> None:
        self._entries.clear()
        self.dtc_table.setRowCount(0)
        self.ff_table.setRowCount(0)
        self.ff_header_label.setText("Freeze frame cleared.")
        self._set_status(status)

    def _finish_worker_op(self, op_id: int) -> bool:
        if self._closed or op_id != self._worker_op_id:
            return False
        self._set_busy_ui(busy=False)
        if self._close_after_worker:
            self._teardown_on_close()
            super().reject()
            return False
        return True

    def _start_worker(
        self,
        fn: Callable[[int, threading.Event], None],
        *,
        cancellable: bool = False,
        initial_status: str = "",
    ) -> None:
        if self._worker_busy:
            return
        self._worker_op_id += 1
        op_id = self._worker_op_id
        self._cancel_event = threading.Event()
        cancel_ev = self._cancel_event
        self._set_busy_ui(busy=True, cancellable=cancellable)
        if initial_status:
            self._set_status(initial_status)
        th = threading.Thread(
            target=fn,
            args=(op_id, cancel_ev),
            name=f"nulz-dtc-worker-{op_id}",
            daemon=True,
        )
        self._worker_thread = th
        th.start()

    def _on_worker_progress(self, op_id: int, text: str) -> None:
        if self._closed or op_id != self._worker_op_id or self._close_after_worker:
            return
        self._set_status(text)

    def _on_worker_read_finished(
        self,
        op_id: int,
        rows: object,
        status: str,
        err: str,
        err_tip: str,
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err:
            dashboard_analytics.track(
                "dtc_scan_completed",
                {"scope": "single", "dtcs_found_count": 0, "outcome": "failed"},
            )
            self._set_status(err, err_tip)
            return
        typed_rows = list(rows) if isinstance(rows, (list, tuple)) else []
        dashboard_analytics.track(
            "dtc_scan_completed",
            {"scope": "single", "dtcs_found_count": len(typed_rows), "outcome": "ok"},
        )
        self._apply_read_result(typed_rows, status)

    def _on_worker_freeze_finished(
        self,
        op_id: int,
        snap: object,
        err: str,
        err_tip: str,
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err:
            self._set_status(err, err_tip)
            return
        if snap is not None:
            self._render_freeze_frame(cast("FreezeFrameSnapshot", snap))

    def _on_worker_clear_finished(
        self,
        op_id: int,
        ok: bool,  # noqa: FBT001
        status: str,
        err: str,
        err_tip: str,
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err or not ok:
            dashboard_analytics.track("dtc_cleared", {"outcome": "failed"})
            self._set_status(err or status, err_tip)
            return
        dashboard_analytics.track("dtc_cleared", {"outcome": "ok"})
        self._apply_clear_result(status)

    def _selected_dtc_entry(self) -> DtcEntry | None:
        row = self.dtc_table.currentRow()
        if 0 <= row < len(self._entries):
            return self._entries[row][1]
        return None

    def _confirm_clear_prompt(self, target_desc: str) -> bool:
        ok = self._ask_confirmation(
            "Confirm Clear DTCs",
            f"Clear all stored/pending DTCs and freeze frames on {target_desc}?\n\n"
            "This mutates module diagnostic state and may also reset learned fuel trims "
            "and readiness monitors.",
        )
        if not ok:
            self._set_status("Clear DTCs cancelled by operator.")
        return ok

    def _on_read_clicked(self) -> None:
        on_read_clicked(self)

    def _on_freeze_clicked(self) -> None:
        on_freeze_clicked(self)

    def _on_clear_clicked(self) -> None:
        on_clear_clicked(self)

    def read_dtcs(self) -> list[DtcEntry]:
        """Synchronously read DTCs from the selected session, module, or all compatible modules."""
        return read_dtcs_sync(self)

    def _scan_all_targets(self) -> list[DtcEntry]:
        targets = self._compatible_targets_for_scan()
        if not targets:
            self._set_status("No compatible modules available to scan.")
            return []
        if not self._ensure_bus_available():
            return []
        adapter = self._adapter_snapshot()
        catalog = self._build_catalog()
        try:
            with self._busy():
                rows, msg = self._run_scan_all_targets(
                    targets,
                    adapter,
                    catalog,
                    include_pending=self.pending_cb.isChecked(),
                    include_permanent=self.permanent_cb.isChecked(),
                )
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Module scan")
            self._set_status(u_msg, tech)
            return []
        self._apply_read_result(rows, msg)
        return [entry for _mod, _pid, entry in rows]

    def read_freeze_frame(self) -> None:
        """Synchronously read Freeze Frame data for the selected session or module."""
        read_freeze_frame_sync(self)

    def _render_freeze_frame(self, snap: FreezeFrameSnapshot) -> None:
        render_freeze_frame(self, snap)

    def clear_dtcs(self) -> bool:
        """Synchronously clear DTCs after explicit operator confirmation."""
        return clear_dtcs_sync(self)
