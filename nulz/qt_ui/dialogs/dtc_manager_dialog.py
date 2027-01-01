"""DtcManagerDialog: protocol-agnostic DTC read, Freeze Frame view, and confirmed Clear DTC."""

from __future__ import annotations

import contextlib
import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING, Literal, TypeVar, cast

from PySide6.QtCore import QSignalBlocker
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
)
from nulz.protocols.base import DtcEntry, ProtocolSession
from nulz.qt_ui.dialogs._dtc_clear_all import (
    ClearAllReport,
    clear_all_analytics_props,
    scan_all_analytics_props,
)
from nulz.qt_ui.dialogs._dtc_clear_all_dialog import (
    MultiModuleClearConfirmDialog,
    apply_clear_all_result,
    hide_clear_summary_panel,
)
from nulz.qt_ui.dialogs._dtc_dialog_ops import (
    clear_dtcs_sync,
    ensure_bus_available,
    on_clear_clicked,
    on_freeze_clicked,
    on_read_clicked,
    read_dtcs_sync,
    read_freeze_frame_sync,
    scan_all_targets_sync,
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
    TargetScanSummary,
    _AdapterSnapshot,
    _DtcWorkerSignals,
    _opt_int,
    _ScanAllPayload,
    _transport_kind_for,
    build_dtc_dialog_ui,
    populate_dtc_table,
    populate_sessions,
    render_freeze_frame,
    set_busy_ui,
    sync_dtc_controls,
    update_adapter_label,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QCheckBox, QComboBox, QGroupBox, QLabel, QPushButton, QTableWidget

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
    clear_summary_box: QGroupBox
    clear_summary_label: QLabel
    clear_summary_dismiss_btn: QPushButton
    clear_summary_table: QTableWidget
    ff_box: QGroupBox
    ff_header_label: QLabel
    ff_table: QTableWidget
    status_label: QLabel

    def __init__(  # noqa: PLR0913
        self,
        controller: object,
        *,
        session: ProtocolSession | None = None,
        rom_session: object = None,
        rom_session_provider: Callable[[], object] | None = None,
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
        self._rom_session_provider = rom_session_provider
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
        self._table_rows: list[tuple[str, str, DtcEntry]] = []
        self._table_row_target_ids: list[str] = []
        self._scan_summaries: dict[str, TargetScanSummary] = {}
        self._last_clear_report: ClearAllReport | None = None
        self._closed = False
        self._close_after_worker = False
        self._worker_busy = False
        self._worker_cancellable = False
        self._worker_cancel_target: Literal["read", "clear"] | None = None
        self._worker_op_id = 0
        self._cancel_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._cursor_active = False

        self._signals = _DtcWorkerSignals()
        self._signals.progress.connect(self._on_worker_progress)
        self._signals.read_finished.connect(self._on_worker_read_finished)
        self._signals.scan_all_finished.connect(self._on_worker_scan_all_finished)
        self._signals.freeze_finished.connect(self._on_worker_freeze_finished)
        self._signals.clear_finished.connect(self._on_worker_clear_finished)
        self._signals.clear_all_finished.connect(self._on_worker_clear_all_finished)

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

    def _reset_diagnostic_view(self) -> None:
        """Clear cached DTC rows, scan summaries, freeze frame, and clear summary state."""
        self._entries.clear()
        self._table_rows.clear()
        self._table_row_target_ids.clear()
        self._scan_summaries.clear()
        self._last_clear_report = None
        self.dtc_table.setRowCount(0)
        self.ff_table.setRowCount(0)
        self.ff_header_label.setText("No freeze frame loaded.")
        self._hide_clear_summary()

    def _adapter_config_key(self) -> tuple[object, ...]:
        opts = tuple(sorted((str(k), repr(v)) for k, v in self._transport_options.items()))
        return (
            self._transport_provider,
            self._transport_interface,
            self._channel,
            self._bitrate,
            opts,
        )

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
        prev_cfg = self._adapter_config_key()
        self._transport_provider = (provider_id or "").strip().lower()
        self._transport_interface = (interface or "").strip().lower()
        self._channel = (channel or "").strip()
        self._channel_label = (channel_label or "").strip()
        self._bitrate = int(bitrate or 500_000)
        if transport_options is not None:
            self._transport_options = dict(transport_options)
        self._update_adapter_label()
        if self._closed or self._worker_busy or self._adapter_config_key() == prev_cfg:
            return
        prev_key = self._current_selection_key()
        self._reset_diagnostic_view()
        with QSignalBlocker(self.session_combo):
            self._populate_sessions()
            self._restore_selection_key(prev_key)
        self._sync_controls()

    def refresh_sessions(self) -> None:
        """Refresh active sessions and plugin targets while idle without dropping results."""
        if self._closed or self._worker_busy:
            return
        prev_key = self._current_selection_key()
        prev_enabled = (
            self.read_btn.isEnabled(),
            self.freeze_btn.isEnabled(),
            self.clear_btn.isEnabled(),
        )
        with QSignalBlocker(self.session_combo):
            self._populate_sessions()
            self._restore_selection_key(prev_key)
        same_selection = self._current_selection_key() == prev_key
        if not same_selection and prev_key[0] in {"session", "target"}:
            self._reset_diagnostic_view()
        self._sync_controls(preserve_status=same_selection, prev_enabled=prev_enabled)

    def _open_connection_settings(self) -> None:
        if self._worker_busy:
            return
        if callable(self._on_open_connection_settings):
            self._on_open_connection_settings()

    def _update_adapter_label(self) -> None:
        update_adapter_label(self)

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
        self.clear_btn.setEnabled(False)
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
            (self._signals.scan_all_finished, self._on_worker_scan_all_finished),
            (self._signals.freeze_finished, self._on_worker_freeze_finished),
            (self._signals.clear_finished, self._on_worker_clear_finished),
            (self._signals.clear_all_finished, self._on_worker_clear_all_finished),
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
        populate_sessions(self)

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
        rom_sess = (
            self._rom_session_provider()
            if callable(self._rom_session_provider)
            else self._rom_session
        )
        return DtcDescriptionCatalog(
            logger_def=getattr(session, "logger_def", None)
            or getattr(self.controller, "logger_xml_definition", None),
            rom_session=rom_sess,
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

    def _set_busy_ui(
        self,
        *,
        busy: bool,
        cancellable: bool = False,
        cancel_target: Literal["read", "clear"] | None = None,
    ) -> None:
        set_busy_ui(self, busy=busy, cancellable=cancellable, cancel_target=cancel_target)

    @contextmanager
    def _busy(self) -> Generator[None, None, None]:
        self._set_busy_ui(busy=True, cancellable=False)
        try:
            yield
        finally:
            self._set_busy_ui(busy=False)

    def _on_session_changed(self) -> None:
        self._reset_diagnostic_view()
        self._sync_controls()

    def _set_status(self, text: str, tooltip: str = "") -> None:
        self.status_label.setText(text)
        self.status_label.setToolTip(tooltip)

    def _sync_controls(
        self,
        *,
        preserve_status: bool = False,
        prev_enabled: tuple[bool, bool, bool] | None = None,
    ) -> None:
        sync_dtc_controls(self, preserve_status=preserve_status, prev_enabled=prev_enabled)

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
        return ensure_bus_available(self)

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

    def _hide_clear_summary(self) -> None:
        hide_clear_summary_panel(self)

    @property
    def last_clear_report(self) -> ClearAllReport | None:
        return self._last_clear_report

    def _build_clear_all_dialog(
        self,
        clearable: list[DiagnosticTargetSpec],
        unsupported: list[DiagnosticTargetSpec],
    ) -> MultiModuleClearConfirmDialog:
        return MultiModuleClearConfirmDialog(
            clearable,
            scan_summaries=self._scan_summaries,
            unsupported_targets=unsupported,
            parent=self,
        )

    def _prompt_clear_all_targets(
        self,
        clearable: list[DiagnosticTargetSpec],
        unsupported: list[DiagnosticTargetSpec],
    ) -> list[DiagnosticTargetSpec] | None:
        dlg = self._build_clear_all_dialog(clearable, unsupported)
        try:
            if dlg.exec() == int(QDialog.DialogCode.Accepted):
                return dlg.selected_targets()
            return None
        finally:
            dlg.deleteLater()

    def _apply_read_result(
        self,
        rows: list[tuple[str, str, DtcEntry]],
        status: str,
        *,
        row_target_ids: list[str] | None = None,
        scan_summaries: dict[str, TargetScanSummary] | None = None,
    ) -> None:
        self._table_rows = list(rows)
        self._table_row_target_ids = (
            list(row_target_ids) if row_target_ids is not None else [""] * len(rows)
        )
        self._scan_summaries = dict(scan_summaries) if scan_summaries is not None else {}
        self._last_clear_report = None
        self._hide_clear_summary()
        self._populate_dtc_table(rows)
        self._set_status(status)

    def _apply_clear_result(self, status: str) -> None:
        self._reset_diagnostic_view()
        self.ff_header_label.setText("Freeze frame cleared.")
        self._set_status(status)

    def _apply_clear_all_result(self, report: ClearAllReport) -> None:
        apply_clear_all_result(self, report)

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
        cancel_target: Literal["read", "clear"] | None = None,
        initial_status: str = "",
    ) -> None:
        if self._worker_busy:
            return
        self._worker_op_id += 1
        op_id = self._worker_op_id
        self._cancel_event = threading.Event()
        cancel_ev = self._cancel_event
        self._set_busy_ui(busy=True, cancellable=cancellable, cancel_target=cancel_target)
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

    def _on_worker_read_finished(  # noqa: PLR0913, PLR0917
        self, op_id: int, rows: object, status: str, err: str, err_tip: str, error_kind: str = ""
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err:
            ek = dashboard_analytics.sanitize_error_kind(error_kind, default="unexpected_error")
            dashboard_analytics.track(
                "dtc_scan_completed",
                {"scope": "single", "dtcs_found_count": 0, "outcome": "failed", "error_kind": ek},
            )
            self._set_status(err, err_tip)
            return
        typed_rows = list(rows) if isinstance(rows, (list, tuple)) else []
        dashboard_analytics.track(
            "dtc_scan_completed",
            {"scope": "single", "dtcs_found_count": len(typed_rows), "outcome": "ok"},
        )
        self._apply_read_result(typed_rows, status)

    def _on_worker_scan_all_finished(
        self, op_id: int, payload: object, err: str, err_tip: str, error_kind: str = ""
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err or not isinstance(payload, _ScanAllPayload):
            ek = dashboard_analytics.sanitize_error_kind(error_kind, default="unexpected_error")
            dashboard_analytics.track(
                "dtc_scan_completed",
                {"scope": "all", "dtcs_found_count": 0, "outcome": "failed", "error_kind": ek},
            )
            self._set_status(err or "Module scan failed.", err_tip)
            return
        dashboard_analytics.track("dtc_scan_completed", scan_all_analytics_props(payload))
        self._apply_read_result(
            payload.rows,
            payload.status,
            row_target_ids=payload.row_target_ids,
            scan_summaries=payload.summaries,
        )

    def _on_worker_freeze_finished(self, op_id: int, snap: object, err: str, err_tip: str) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err:
            self._set_status(err, err_tip)
            return
        if snap is not None:
            self._render_freeze_frame(cast("FreezeFrameSnapshot", snap))

    def _on_worker_clear_finished(  # noqa: PLR0913, PLR0917
        self,
        op_id: int,
        ok: bool,  # noqa: FBT001
        status: str,
        err: str,
        err_tip: str,
        error_kind: str = "",
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err or not ok:
            ek = dashboard_analytics.sanitize_error_kind(error_kind, default="declined")
            dashboard_analytics.track(
                "dtc_cleared", {"scope": "single", "outcome": "failed", "error_kind": ek}
            )
            self._set_status(err or status, err_tip)
            return
        dashboard_analytics.track("dtc_cleared", {"scope": "single", "outcome": "ok"})
        self._apply_clear_result(status)

    def _on_worker_clear_all_finished(
        self, op_id: int, report: object, err: str, err_tip: str, error_kind: str = ""
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err or not isinstance(report, ClearAllReport):
            ek = dashboard_analytics.sanitize_error_kind(error_kind, default="unexpected_error")
            dashboard_analytics.track(
                "dtc_cleared",
                {
                    "scope": "all",
                    "outcome": "failed",
                    "error_kind": ek,
                    "cleared_count": 0,
                    "failed_count": 0,
                    "skipped_count": 0,
                },
            )
            self._set_status(err or "Multi-module DTC clear failed.", err_tip)
            return
        dashboard_analytics.track("dtc_cleared", clear_all_analytics_props(report))
        self._apply_clear_all_result(report)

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
        return scan_all_targets_sync(self)

    def read_freeze_frame(self) -> None:
        """Synchronously read Freeze Frame data for the selected session or module."""
        read_freeze_frame_sync(self)

    def _render_freeze_frame(self, snap: FreezeFrameSnapshot) -> None:
        render_freeze_frame(self, snap)

    def clear_dtcs(self) -> bool:
        """Synchronously clear DTCs after explicit operator confirmation."""
        return clear_dtcs_sync(self)
