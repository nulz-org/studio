"""DtcManagerDialog: protocol-agnostic DTC read, Freeze Frame view, and confirmed Clear DTC."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import threading
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.diagnostics import (
    BUILTIN_OBD2_TARGET,
    DiagnosticTargetSpec,
    DiagnosticsProvider,
    DtcDescriptionCatalog,
    format_diagnostic_error,
    format_target_tooltip,
)
from nulz.plugins.api import DiagnosticsRegistry, ProtocolRegistry, TransportRegistry
from nulz.protocols.base import DtcEntry, ProtocolError, ProtocolSession
from nulz.transport.base import TransportConfig, TransportConnection, TransportError
from nulz.transport.isotp import IsoTpError

_ALL_TARGETS_SENTINEL = "__all_compatible_targets__"


def _opt_int(options: Any, key: str, default: int = -1) -> int:
    if not options:
        return default
    raw = options.get(key)
    if raw is None:
        return default
    try:
        return int(raw, 0) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError):
        return default


def _transport_kind_for(provider_id: str, interface: str) -> str:
    pid = (provider_id or "").strip().lower()
    iface = (interface or "").strip().lower()
    if pid == "serial-kline" or iface in ("kline", "iso9141", "iso14230"):
        return "kline"
    if pid in ("python-can", "j2534") or iface in (
        "can",
        "iso15765",
        "pcan",
        "gs_usb",
        "socketcan",
        "slcan",
        "kvaser",
        "vector",
        "virtual",
    ):
        return "can"
    return ""


@dataclass(frozen=True)
class _AdapterSnapshot:
    """Immutable adapter configuration passed to background DTC worker threads."""

    provider_id: str
    interface: str
    channel: str
    bitrate: int
    reset_channel: bool


class _DtcWorkerSignals(QObject):
    """Unparented signal bridge carrying background DTC worker updates to the Qt GUI thread."""

    progress = Signal(int, str)
    read_finished = Signal(int, object, str, str, str)
    freeze_finished = Signal(int, object, str, str)
    clear_finished = Signal(int, bool, str, str, str)


class DtcManagerDialog(QDialog):
    """Protocol-agnostic DTC Manager backed by ``DiagnosticsProvider`` and plugin module targets."""

    def __init__(
        self,
        controller,
        *,
        session: ProtocolSession | None = None,
        rom_session: Any = None,
        transport_registry: TransportRegistry | None = None,
        protocol_registry: ProtocolRegistry | None = None,
        diagnostics_registry: DiagnosticsRegistry | None = None,
        default_transport_provider: str = "",
        default_interface: str = "",
        default_channel: str = "",
        default_channel_label: str = "",
        default_bitrate: int = 500_000,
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

        root = QVBoxLayout(self)
        root.setSpacing(8)

        # Adapter summary bar (visible when autonomous target mode is available)
        conn_row = QHBoxLayout()
        self.adapter_label = QLabel("", self)
        self.adapter_label.setProperty("role", "muted")
        conn_row.addWidget(self.adapter_label, 1)
        self.connection_btn = QPushButton("Connection...", self)
        self.connection_btn.clicked.connect(self._open_connection_settings)
        conn_row.addWidget(self.connection_btn)
        self._conn_bar_widgets = (self.adapter_label, self.connection_btn)
        if self._transport_registry is None and self._connection_factory is None:
            for w in self._conn_bar_widgets:
                w.hide()
        else:
            if self._on_open_connection_settings is None:
                self.connection_btn.hide()
            root.addLayout(conn_row)

        # Target / Session bar
        top = QHBoxLayout()
        top.addWidget(QLabel("Target / Module:"))
        self.session_combo = QComboBox(self)
        top.addWidget(self.session_combo, 1)

        self.pending_cb = QCheckBox("Include pending", self)
        self.pending_cb.setChecked(True)
        self.pending_cb.setToolTip(
            "Include unconfirmed (pending) faults detected in the current or last drive cycle."
        )
        top.addWidget(self.pending_cb)

        self.permanent_cb = QCheckBox("Include permanent", self)
        self.permanent_cb.setChecked(False)
        self.permanent_cb.setToolTip(
            "Include emissions-related permanent faults that remain stored after clearing until ECU self-tests pass."
        )
        top.addWidget(self.permanent_cb)
        root.addLayout(top)

        # Action bar
        btns = QHBoxLayout()
        self.read_btn = QPushButton("Read DTCs", self)
        self.read_btn.clicked.connect(self._on_read_clicked)
        btns.addWidget(self.read_btn)

        self.freeze_btn = QPushButton("Read Freeze Frame", self)
        self.freeze_btn.clicked.connect(self._on_freeze_clicked)
        btns.addWidget(self.freeze_btn)

        btns.addStretch(1)

        self.clear_btn = QPushButton("Clear DTCs...", self)
        self.clear_btn.clicked.connect(self._on_clear_clicked)
        btns.addWidget(self.clear_btn)
        root.addLayout(btns)

        # DTC list
        dtc_box = QGroupBox("Diagnostic Trouble Codes", self)
        dtc_lay = QVBoxLayout(dtc_box)
        self.dtc_table = QTableWidget(0, 4, self)
        self.dtc_table.setHorizontalHeaderLabels(["Module", "Code", "Status", "Description"])
        self.dtc_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.dtc_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.dtc_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        hdr = self.dtc_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        dtc_lay.addWidget(self.dtc_table)
        root.addWidget(dtc_box, 2)

        # Freeze Frame table
        ff_box = QGroupBox("Freeze Frame Snapshot", self)
        ff_lay = QVBoxLayout(ff_box)
        self.ff_header_label = QLabel("No freeze frame loaded.", self)
        ff_lay.addWidget(self.ff_header_label)
        self.ff_table = QTableWidget(0, 3, self)
        self.ff_table.setHorizontalHeaderLabels(["Parameter", "Value", "Unit"])
        self.ff_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        ff_hdr = self.ff_table.horizontalHeader()
        ff_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        ff_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        ff_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        ff_lay.addWidget(self.ff_table)
        root.addWidget(ff_box, 1)

        self.status_label = QLabel("Ready.", self)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        close_box.rejected.connect(self.reject)
        root.addWidget(close_box)

        self._update_adapter_label()
        self._populate_sessions()
        self.session_combo.currentIndexChanged.connect(self._on_session_changed)
        self._sync_controls()

    def _current_selection_key(self) -> tuple[str, Any]:
        data = self.session_combo.currentData()
        if data == _ALL_TARGETS_SENTINEL:
            return ("all", _ALL_TARGETS_SENTINEL)
        if isinstance(data, DiagnosticTargetSpec):
            return ("target", data.target_id.strip().lower())
        if isinstance(data, ProtocolSession):
            return ("session", data)
        return ("none", None)

    def _restore_selection_key(self, key: tuple[str, Any]) -> None:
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

    def sync_connection_settings(
        self,
        *,
        provider_id: str,
        interface: str,
        channel: str,
        bitrate: int,
        channel_label: str = "",
    ) -> None:
        """Refresh adapter settings after the user edits Settings -> Connection."""
        prev_key = self._current_selection_key()
        self._transport_provider = (provider_id or "").strip().lower()
        self._transport_interface = (interface or "").strip().lower()
        self._channel = (channel or "").strip()
        self._channel_label = (channel_label or "").strip()
        self._bitrate = int(bitrate or 500_000)
        self._update_adapter_label()
        self.session_combo.blockSignals(True)
        try:
            self._populate_sessions()
            self._restore_selection_key(prev_key)
        finally:
            self.session_combo.blockSignals(False)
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
        ch_disp = self._channel_label or self._channel or "(not selected)"
        proto = (
            f"{self._transport_provider}/{self._transport_interface}"
            if self._transport_interface
            else (self._transport_provider or "none")
        )
        br_txt = f"{self._bitrate // 1000} kbps" if self._bitrate >= 50_000 else f"{self._bitrate} baud"
        self.adapter_label.setText(f"Adapter: {proto} · {ch_disp} · {br_txt}")

    def _available_targets(self) -> list[DiagnosticTargetSpec]:
        if self._protocol_registry is None:
            return []
        registered = {
            p.protocol_id.strip().lower() for p in self._protocol_registry.providers()
        }
        targets: list[DiagnosticTargetSpec] = []
        seen: set[str] = set()
        if BUILTIN_OBD2_TARGET.protocol_id in registered:
            targets.append(BUILTIN_OBD2_TARGET)
            seen.add(BUILTIN_OBD2_TARGET.target_id.lower())
        if self._diagnostics_registry is not None:
            for tgt in self._diagnostics_registry.diagnostic_targets():
                tid = tgt.target_id.strip().lower()
                if tid in seen:
                    continue
                if tgt.protocol_id.strip().lower() not in registered:
                    continue
                seen.add(tid)
                targets.append(tgt)
        targets.sort(key=lambda t: (int(t.order), t.name.lower(), t.target_id.lower()))
        return targets

    def _adapter_snapshot(self) -> _AdapterSnapshot:
        return _AdapterSnapshot(
            provider_id=self._transport_provider,
            interface=self._transport_interface,
            channel=self._channel,
            bitrate=self._bitrate,
            reset_channel=self._reset_channel,
        )

    def _request_close_or_defer(self) -> bool:
        """Defer closing until an in-flight hardware operation exits cleanly (2nd close forces)."""
        if not self._worker_busy or self._close_after_worker:
            return True
        self._close_after_worker = True
        self._cancel_event.set()
        self.read_btn.setEnabled(False)
        self._set_status(
            "Waiting for active diagnostic operation to finish before closing (click Close again to force)..."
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
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        if self._cursor_active:
            self._cursor_active = False
            if QApplication.instance() is not None:
                QApplication.restoreOverrideCursor()

    def reject(self) -> None:
        if not self._closed and not self._request_close_or_defer():
            return
        self._teardown_on_close()
        super().reject()

    def closeEvent(self, event) -> None:
        if not self._closed and not self._request_close_or_defer():
            event.ignore()
            return
        self._teardown_on_close()
        super().closeEvent(event)

    def _target_bus_mismatch_tag(self, target: DiagnosticTargetSpec) -> str:
        """Return 'CAN' / 'K-Line' when the selected provider cannot speak target's bus, else ''."""
        if self._connection_factory is not None or self._transport_registry is None:
            return ""
        if not self._transport_provider:
            return ""
        try:
            prov = self._transport_registry.get(self._transport_provider)
        except KeyError:
            return ""
        hint = (target.transport_hint or "").strip().lower()
        caps = getattr(prov, "capabilities", None)
        if hint == "can" and caps is not None and not (caps.can_frames or caps.isotp_native):
            return "CAN"
        if hint == "kline" and caps is not None and not caps.kline_bytes:
            return "K-Line"
        return ""

    def _target_compatibility_reason(self, target: DiagnosticTargetSpec) -> str:
        """Return empty string if current adapter can open ``target``, else human-readable reason."""
        if self._connection_factory is not None:
            return ""
        if self._transport_registry is None:
            return "No transport registry configured."
        if not self._transport_provider:
            return "No adapter provider configured (open Connection...)."
        try:
            self._transport_registry.get(self._transport_provider)
        except KeyError:
            return f"Transport provider {self._transport_provider!r} is not available."
        mismatch = self._target_bus_mismatch_tag(target)
        if mismatch:
            return f"Requires {mismatch} adapter (current: {self._transport_provider})."
        if not self._channel:
            return "No adapter channel configured (open Connection...)."
        return ""

    def _compatible_targets_for_scan(self) -> list[DiagnosticTargetSpec]:
        cur_kind = _transport_kind_for(self._transport_provider, self._transport_interface)
        out: list[DiagnosticTargetSpec] = []
        for tgt in self._available_targets():
            if self._target_compatibility_reason(tgt):
                continue
            hint = (tgt.transport_hint or "").strip().lower()
            if self._connection_factory is None and cur_kind and hint and hint != cur_kind:
                continue
            out.append(tgt)
        # Avoid scanning the same physical 0x7E0/0x7E8 ECM twice when a platform plugin
        # already supplies a native ECM target (OBD-II remains directly selectable in the dropdown).
        has_native_ecm = any(
            t.target_id != BUILTIN_OBD2_TARGET.target_id
            and (t.transport_hint or "").strip().lower() == "can"
            and _opt_int(t.protocol_options, "tx_id") == 0x7E0
            and _opt_int(t.protocol_options, "rx_id") == 0x7E8
            for t in out
        )
        if has_native_ecm:
            out = [t for t in out if t.target_id != BUILTIN_OBD2_TARGET.target_id]
        return out

    def _populate_sessions(self) -> None:
        self.session_combo.clear()
        if self._explicit_session is not None:
            self.session_combo.addItem(
                f"{self._explicit_session.protocol_id} (active)",
                self._explicit_session,
            )
        sessions = getattr(self.controller, "_protocol_sessions", {})
        for sid, entry in sessions.items():
            sess = entry[0]
            if sess is self._explicit_session:
                continue
            self.session_combo.addItem(f"{sid} ({sess.protocol_id})", sess)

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
        return self.session_combo.currentData() == _ALL_TARGETS_SENTINEL

    def _build_catalog(self, session: ProtocolSession | None = None) -> DtcDescriptionCatalog:
        providers = (
            self._diagnostics_registry.providers()
            if self._diagnostics_registry is not None
            else ()
        )
        return DtcDescriptionCatalog(
            logger_def=getattr(session, "logger_def", None)
            or getattr(self.controller, "logger_xml_definition", None),
            rom_session=self._rom_session,
            providers=providers,
        )

    def _provider(self) -> DiagnosticsProvider | None:
        sess = self.current_session()
        if sess is None:
            return None
        return DiagnosticsProvider(sess, catalog=self._build_catalog(sess))

    def _set_busy_ui(self, busy: bool, *, cancellable: bool = False) -> None:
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
    def _busy(self):
        self._set_busy_ui(True, cancellable=False)
        try:
            yield
        finally:
            self._set_busy_ui(False)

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
        if self._worker_busy:
            return
        sess = self.current_session()
        tgt = self.current_target()
        scan_all = self.is_scan_all_selected()

        if sess is not None:
            conn = getattr(sess, "connection", None)
            cfg = getattr(conn, "config", None)
            listen_only = bool(getattr(cfg, "listen_only", True))
            is_open = bool(getattr(sess, "is_open", False) and getattr(conn, "is_open", False))
            can_tx = is_open and not listen_only
            self.read_btn.setEnabled(can_tx)
            self.freeze_btn.setEnabled(can_tx)
            self.freeze_btn.setToolTip(
                "Read sensor snapshot captured when the selected fault code was stored."
                if can_tx
                else "Requires an open active diagnostic session."
            )
            self.clear_btn.setEnabled(can_tx)
            is_obd = (sess.protocol_id or "").strip().lower() == "obd2"
            self.pending_cb.setVisible(is_obd)
            self.permanent_cb.setVisible(is_obd)
            self.pending_cb.setEnabled(is_obd)
            self.permanent_cb.setEnabled(is_obd)
            self.session_combo.setToolTip(f"Active diagnostic session ({sess.protocol_id}).")
            if not is_open:
                self._set_status("Selected diagnostic session is closed.")
            elif listen_only:
                self._set_status("Session is in listen-only mode; active diagnostic requests disabled.")
            else:
                self._set_status(f"Ready ({sess.protocol_id}).")
            return

        if scan_all:
            compat = self._compatible_targets_for_scan()
            can_scan = bool(compat)
            self.read_btn.setEnabled(can_scan)
            self.freeze_btn.setEnabled(False)
            self.freeze_btn.setToolTip(
                "Select a single module that supports Freeze Frame to read a snapshot."
            )
            self.clear_btn.setEnabled(False)
            has_obd = any(t.protocol_id.strip().lower() == "obd2" for t in compat)
            self.pending_cb.setVisible(has_obd)
            self.permanent_cb.setVisible(has_obd)
            self.pending_cb.setEnabled(has_obd)
            self.permanent_cb.setEnabled(has_obd)
            self.session_combo.setToolTip(
                f"Scan {len(compat)} compatible vehicle module(s) on the current bus."
                if can_scan
                else "No compatible modules available for the current adapter."
            )
            if can_scan:
                self._set_status(
                    f"Ready to scan {len(compat)} compatible module(s). Select a single module to clear DTCs."
                )
            else:
                self._set_status("No compatible modules available for the current adapter.")
            return

        if tgt is not None:
            reason = self._target_compatibility_reason(tgt)
            ok = not reason
            self.read_btn.setEnabled(ok)
            supports_ff = bool(tgt.supports_freeze_frame)
            self.freeze_btn.setEnabled(ok and supports_ff)
            if not supports_ff:
                self.freeze_btn.setToolTip(
                    f"Freeze Frame snapshot is not supported by {tgt.name}."
                )
            elif not ok:
                self.freeze_btn.setToolTip(reason)
            else:
                self.freeze_btn.setToolTip(
                    "Read sensor snapshot captured when the selected fault code was stored."
                )
            self.clear_btn.setEnabled(ok and bool(tgt.supports_clear))
            is_obd = tgt.protocol_id.strip().lower() == "obd2"
            self.pending_cb.setVisible(is_obd)
            self.permanent_cb.setVisible(is_obd)
            self.pending_cb.setEnabled(is_obd)
            self.permanent_cb.setEnabled(is_obd)
            tip = format_target_tooltip(tgt)
            self.session_combo.setToolTip(tip)
            if reason:
                self._set_status(f"{tgt.name}: {reason}", tip)
            else:
                desc = f" – {tgt.description}" if tgt.description else ""
                self._set_status(f"Ready{desc}", tip)
            return

        self.read_btn.setEnabled(False)
        self.freeze_btn.setEnabled(False)
        self.freeze_btn.setToolTip("No diagnostic module selected.")
        self.clear_btn.setEnabled(False)
        self.pending_cb.setVisible(False)
        self.permanent_cb.setVisible(False)
        self.pending_cb.setEnabled(False)
        self.permanent_cb.setEnabled(False)
        self.session_combo.setToolTip("")
        self._set_status(
            "No diagnostic protocol session attached (OBD-II / UDS / plugin diagnostic protocol)."
        )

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
        if not callable(self._live_bus_conflict_provider):
            return True
        reason = (self._live_bus_conflict_provider() or "").strip()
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
        self._on_disconnect_live_bus()
        return True

    def _open_target_connection(
        self,
        target: DiagnosticTargetSpec,
        adapter: _AdapterSnapshot | None = None,
    ) -> tuple[TransportConnection, bool]:
        if self._connection_factory is not None:
            conn = self._connection_factory(target)
            opened_here = False
            if not getattr(conn, "is_open", False):
                conn.open()
                opened_here = True
            return conn, opened_here
        if self._transport_registry is None:
            raise ProtocolError("No transport registry configured.")
        snap = adapter if adapter is not None else self._adapter_snapshot()
        prov = self._transport_registry.get(snap.provider_id)
        hint = (target.transport_hint or "").strip().lower()
        iface = snap.interface
        bitrate = snap.bitrate
        options: dict[str, Any] = {}
        if hint == "kline":
            if snap.provider_id == "j2534" and iface not in ("iso14230", "iso9141"):
                iface = "iso14230"
            elif snap.provider_id == "serial-kline" and not iface:
                iface = "kline"
            if bitrate >= 50_000 or bitrate <= 0:
                bitrate = 10_400
            protocol = iface if iface in ("iso14230", "iso9141") else "kline"
        elif hint == "can":
            if snap.provider_id == "j2534" and iface in ("iso14230", "iso9141"):
                iface = "can"
            if bitrate < 50_000:
                bitrate = 500_000
            protocol = "iso15765" if (snap.provider_id == "j2534" and iface == "iso15765") else "can"
            if protocol == "iso15765":
                tx_id = _opt_int(target.protocol_options, "tx_id")
                rx_id = _opt_int(target.protocol_options, "rx_id")
                if tx_id >= 0 and rx_id >= 0:
                    options["isotp_tx_id"] = tx_id
                    options["isotp_rx_id"] = rx_id
        else:
            protocol = iface or "can"
        cfg = TransportConfig(
            provider_id=snap.provider_id,
            interface=iface,
            channel=snap.channel,
            bitrate=bitrate,
            listen_only=False,
            reset_channel=snap.reset_channel,
            protocol=protocol,
            options=options,
        )
        conn = prov.open(cfg)
        return conn, True

    def _can_share_scan_connection(
        self,
        targets: list[DiagnosticTargetSpec],
        adapter: _AdapterSnapshot | None = None,
    ) -> bool:
        """Share one open connection across raw-CAN targets only (never J2534 ISO15765 or K-Line)."""
        if self._connection_factory is not None or not targets:
            return False
        hints = {(t.transport_hint or "").strip().lower() for t in targets}
        if hints != {"can"}:
            return False
        snap = adapter if adapter is not None else self._adapter_snapshot()
        # J2534 hardware ISO15765 accumulates per-(tx,rx) FLOW_CONTROL_FILTER slots on the channel
        # without releasing them; opening per target avoids ERR_EXCEEDED_LIMIT on PassThru DLLs.
        if snap.provider_id == "j2534" and snap.interface == "iso15765":
            return False
        return True

    def _create_target_session(
        self, target: DiagnosticTargetSpec, conn: TransportConnection
    ) -> ProtocolSession:
        if self._protocol_registry is None:
            raise ProtocolError("No protocol registry configured.")
        proto_prov = self._protocol_registry.get(target.protocol_id)
        return proto_prov.create_session(conn, **dict(target.protocol_options or {}))

    def _run_on_target(
        self,
        tgt: DiagnosticTargetSpec,
        adapter: _AdapterSnapshot,
        catalog: DtcDescriptionCatalog,
        fn: Callable[[DiagnosticsProvider], Any],
    ) -> Any:
        conn, owns = self._open_target_connection(tgt, adapter)
        try:
            sess = self._create_target_session(tgt, conn)
            with sess:
                dprov = DiagnosticsProvider(sess, catalog=catalog)
                return fn(dprov)
        finally:
            if owns:
                try:
                    conn.close()
                except Exception:
                    pass

    def _populate_dtc_table(
        self,
        rows: list[tuple[str, str, DtcEntry]],
    ) -> None:
        self._entries = [(mod, entry) for mod, _proto_id, entry in rows]
        self.dtc_table.setRowCount(len(rows))
        status_colors = {
            "confirmed": QColor("#ef4444"),
            "active": QColor("#ef4444"),
            "current": QColor("#ef4444"),
            "pending": QColor("#f59e0b"),
            "past": QColor("#f59e0b"),
            "permanent": QColor("#f97316"),
        }
        from nulz.protocols.base import decode_j2012_dtc

        for row, (module_name, proto_id, entry) in enumerate(rows):
            mod_item = QTableWidgetItem(module_name)
            code_item = QTableWidgetItem(entry.code)
            st_item = QTableWidgetItem(entry.status.upper())
            col = status_colors.get(entry.status.lower())
            if col is not None:
                st_item.setForeground(col)
            raw_int = int(entry.raw_code)
            is_24bit = (
                raw_int > 0xFFFF
                or proto_id in ("uds", "ssm")
                or "-" in (entry.code or "")
                or (
                    raw_int > 0
                    and decode_j2012_dtc(raw_int) != (entry.code or "").strip().upper()
                )
            )
            raw_hex = f"0x{raw_int:06X}" if is_24bit else f"0x{raw_int:04X}"
            code_item.setToolTip(f"Raw DTC: {raw_hex}")
            if entry.status_byte is not None:
                st_item.setToolTip(f"Status byte: 0x{int(entry.status_byte):02X}")
            desc_item = QTableWidgetItem(entry.description)
            self.dtc_table.setItem(row, 0, mod_item)
            self.dtc_table.setItem(row, 1, code_item)
            self.dtc_table.setItem(row, 2, st_item)
            self.dtc_table.setItem(row, 3, desc_item)
        if rows:
            self.dtc_table.selectRow(0)

    def _run_read_single_target(
        self,
        tgt: DiagnosticTargetSpec,
        adapter: _AdapterSnapshot,
        catalog: DtcDescriptionCatalog,
        *,
        include_pending: bool,
        include_permanent: bool,
    ) -> tuple[list[tuple[str, str, DtcEntry]], str]:
        entries = self._run_on_target(
            tgt,
            adapter,
            catalog,
            lambda dprov: dprov.read_dtcs(
                include_pending=include_pending,
                include_permanent=include_permanent,
            ),
        )
        rows = [(tgt.name, tgt.protocol_id, e) for e in entries]
        msg = (
            f"Read {len(entries)} DTC(s) from {tgt.name}."
            if entries
            else f"No DTCs stored in {tgt.name}."
        )
        return rows, msg

    def _run_scan_all_targets(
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
        rows: list[tuple[str, str, DtcEntry]] = []
        responded = 0
        no_response: list[str] = []
        cancelled = False
        shared_conn: TransportConnection | None = None
        shared_owns = False
        try:
            if self._can_share_scan_connection(targets, adapter):
                shared_conn, shared_owns = self._open_target_connection(targets[0], adapter)
            for idx, tgt in enumerate(targets, start=1):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                if on_progress is not None:
                    on_progress(f"Scanning {idx}/{len(targets)}: {tgt.name}...")
                conn = shared_conn
                owns = False
                # Adapter/driver open errors abort immediately rather than repeating per module.
                if conn is None:
                    conn, owns = self._open_target_connection(tgt, adapter)
                try:
                    sess = self._create_target_session(tgt, conn)
                    with sess:
                        dprov = DiagnosticsProvider(sess, catalog=catalog)
                        entries = dprov.read_dtcs(
                            include_pending=include_pending,
                            include_permanent=include_permanent,
                            timeout_s=0.8,
                        )
                    responded += 1
                    for entry in entries:
                        rows.append((tgt.name, tgt.protocol_id, entry))
                except (ProtocolError, TransportError, IsoTpError, TimeoutError, OSError):
                    if shared_conn is not None and not getattr(shared_conn, "is_open", True):
                        raise
                    no_response.append(tgt.name)
                finally:
                    if owns and conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
        finally:
            if shared_owns and shared_conn is not None:
                try:
                    shared_conn.close()
                except Exception:
                    pass

        nr_note = f" ({len(no_response)} no response)" if no_response else ""
        prefix = "Scan cancelled · " if cancelled else ""
        if rows:
            msg = f"{prefix}Scanned {responded}/{len(targets)} module(s){nr_note} · found {len(rows)} DTC(s)."
        elif responded > 0:
            msg = f"{prefix}Scanned {responded}/{len(targets)} module(s){nr_note} · no DTCs stored."
        elif cancelled:
            msg = f"Scan cancelled ({responded}/{len(targets)} module(s) checked)."
        else:
            msg = f"No modules responded ({len(targets)} scanned). Check ignition and adapter connection."
        return rows, msg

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
        self._set_busy_ui(False)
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
        self._set_busy_ui(True, cancellable=cancellable)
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
        self, op_id: int, rows: Any, status: str, err: str, err_tip: str
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err:
            self._set_status(err, err_tip)
            return
        self._apply_read_result(list(rows or ()), status)

    def _on_worker_freeze_finished(
        self, op_id: int, snap: Any, err: str, err_tip: str
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err:
            self._set_status(err, err_tip)
            return
        self._render_freeze_frame(snap)

    def _on_worker_clear_finished(
        self, op_id: int, ok: bool, status: str, err: str, err_tip: str
    ) -> None:
        if not self._finish_worker_op(op_id):
            return
        if err or not ok:
            self._set_status(err or status, err_tip)
            return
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
            "This mutates module diagnostic state and may also reset learned fuel trims and readiness monitors.",
        )
        if not ok:
            self._set_status("Clear DTCs cancelled by operator.")
        return ok

    def _on_read_clicked(self) -> None:
        if self._worker_busy:
            if self._worker_cancellable:
                self._cancel_event.set()
                self.read_btn.setEnabled(False)
                self._set_status("Cancelling scan...")
            return
        include_pending = self.pending_cb.isChecked()
        include_permanent = self.permanent_cb.isChecked()

        prov = self._provider()
        if prov is not None:
            def _run_sess(op_id: int, _cancel: threading.Event) -> None:
                try:
                    entries = prov.read_dtcs(
                        include_pending=include_pending,
                        include_permanent=include_permanent,
                    )
                    rows = [(prov.protocol_id, prov.protocol_id, e) for e in entries]
                    msg = (
                        f"Read {len(entries)} DTC(s) via {prov.protocol_id}."
                        if entries
                        else f"No DTCs stored ({prov.protocol_id})."
                    )
                    self._signals.read_finished.emit(op_id, rows, msg, "", "")
                except Exception as exc:
                    u_msg, tech = format_diagnostic_error(exc, action="Read DTCs")
                    self._signals.read_finished.emit(op_id, [], "", u_msg, tech)

            self._start_worker(_run_sess, initial_status=f"Reading DTCs ({prov.protocol_id})...")
            return

        if self.is_scan_all_selected():
            targets = self._compatible_targets_for_scan()
            if not targets:
                self._set_status("No compatible modules available to scan.")
                return
            if not self._ensure_bus_available():
                return
            adapter = self._adapter_snapshot()
            catalog = self._build_catalog()

            def _run_scan(op_id: int, cancel_ev: threading.Event) -> None:
                try:
                    rows, msg = self._run_scan_all_targets(
                        targets,
                        adapter,
                        catalog,
                        include_pending=include_pending,
                        include_permanent=include_permanent,
                        cancel_event=cancel_ev,
                        on_progress=lambda text: self._signals.progress.emit(op_id, text),
                    )
                    self._signals.read_finished.emit(op_id, rows, msg, "", "")
                except Exception as exc:
                    u_msg, tech = format_diagnostic_error(exc, action="Module scan")
                    self._signals.read_finished.emit(op_id, [], "", u_msg, tech)

            self._start_worker(
                _run_scan,
                cancellable=True,
                initial_status=f"Scanning 1/{len(targets)}: {targets[0].name}...",
            )
            return

        tgt = self.current_target()
        if tgt is None:
            self._set_status("No active diagnostic session or module selected.")
            return
        if not self._ensure_bus_available():
            return
        adapter = self._adapter_snapshot()
        catalog = self._build_catalog()

        def _run_tgt(op_id: int, _cancel: threading.Event) -> None:
            try:
                rows, msg = self._run_read_single_target(
                    tgt,
                    adapter,
                    catalog,
                    include_pending=include_pending,
                    include_permanent=include_permanent,
                )
                self._signals.read_finished.emit(op_id, rows, msg, "", "")
            except Exception as exc:
                u_msg, tech = format_diagnostic_error(
                    exc, action="Read DTCs", target_name=tgt.name
                )
                self._signals.read_finished.emit(op_id, [], "", u_msg, tech)

        self._start_worker(_run_tgt, initial_status=f"Reading DTCs from {tgt.name}...")

    def _on_freeze_clicked(self) -> None:
        if self._worker_busy:
            return
        selected = self._selected_dtc_entry()

        prov = self._provider()
        if prov is not None:
            def _run_sess_ff(op_id: int, _cancel: threading.Event) -> None:
                try:
                    snap = prov.read_freeze_frame(dtc_entry=selected)
                    self._signals.freeze_finished.emit(op_id, snap, "", "")
                except Exception as exc:
                    u_msg, tech = format_diagnostic_error(exc, action="Read Freeze Frame")
                    self._signals.freeze_finished.emit(op_id, None, u_msg, tech)

            self._start_worker(_run_sess_ff, initial_status="Reading Freeze Frame...")
            return

        tgt = self.current_target()
        if tgt is None:
            self._set_status("Select a specific module to read Freeze Frame.")
            return
        if not self._ensure_bus_available():
            return
        adapter = self._adapter_snapshot()
        catalog = self._build_catalog()

        def _run_tgt_ff(op_id: int, _cancel: threading.Event) -> None:
            try:
                snap = self._run_on_target(
                    tgt, adapter, catalog, lambda dprov: dprov.read_freeze_frame(dtc_entry=selected)
                )
                self._signals.freeze_finished.emit(op_id, snap, "", "")
            except Exception as exc:
                u_msg, tech = format_diagnostic_error(
                    exc, action="Read Freeze Frame", target_name=tgt.name
                )
                self._signals.freeze_finished.emit(op_id, None, u_msg, tech)

        self._start_worker(_run_tgt_ff, initial_status=f"Reading Freeze Frame ({tgt.name})...")

    def _on_clear_clicked(self) -> None:
        if self._worker_busy:
            return
        prov = self._provider()
        if prov is not None:
            if not self._confirm_clear_prompt(f"ECU ({prov.protocol_id})"):
                return

            def _run_sess_clr(op_id: int, _cancel: threading.Event) -> None:
                try:
                    prov.clear_dtcs(confirmed=True)
                    self._signals.clear_finished.emit(
                        op_id, True, f"DTCs cleared via {prov.protocol_id}.", "", ""
                    )
                except Exception as exc:
                    u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs")
                    self._signals.clear_finished.emit(op_id, False, "", u_msg, tech)

            self._start_worker(_run_sess_clr, initial_status=f"Clearing DTCs ({prov.protocol_id})...")
            return

        tgt = self.current_target()
        if tgt is None:
            self._set_status("Select a specific module to clear DTCs.")
            return
        if not tgt.supports_clear:
            self._set_status(f"{tgt.name} does not support clearing DTCs.")
            return
        if not self._confirm_clear_prompt(tgt.name):
            return
        if not self._ensure_bus_available():
            return
        adapter = self._adapter_snapshot()
        catalog = self._build_catalog()

        def _run_tgt_clr(op_id: int, _cancel: threading.Event) -> None:
            try:
                self._run_on_target(tgt, adapter, catalog, lambda dprov: dprov.clear_dtcs(confirmed=True))
                self._signals.clear_finished.emit(op_id, True, f"DTCs cleared on {tgt.name}.", "", "")
            except Exception as exc:
                u_msg, tech = format_diagnostic_error(
                    exc, action="Clear DTCs", target_name=tgt.name
                )
                self._signals.clear_finished.emit(op_id, False, "", u_msg, tech)

        self._start_worker(_run_tgt_clr, initial_status=f"Clearing DTCs on {tgt.name}...")

    def read_dtcs(self) -> list[DtcEntry]:
        """Synchronously read DTCs from the selected session, module, or all compatible modules."""
        if self._worker_busy:
            return []
        include_pending = self.pending_cb.isChecked()
        include_permanent = self.permanent_cb.isChecked()
        prov = self._provider()
        if prov is not None:
            try:
                with self._busy():
                    entries = prov.read_dtcs(
                        include_pending=include_pending,
                        include_permanent=include_permanent,
                    )
            except Exception as exc:
                u_msg, tech = format_diagnostic_error(exc, action="Read DTCs")
                self._set_status(u_msg, tech)
                return []
            msg = (
                f"Read {len(entries)} DTC(s) via {prov.protocol_id}."
                if entries
                else f"No DTCs stored ({prov.protocol_id})."
            )
            self._apply_read_result([(prov.protocol_id, prov.protocol_id, e) for e in entries], msg)
            return list(entries)

        if self.is_scan_all_selected():
            return self._scan_all_targets()

        tgt = self.current_target()
        if tgt is None:
            self._set_status("No active diagnostic session or module selected.")
            return []
        if not self._ensure_bus_available():
            return []
        adapter = self._adapter_snapshot()
        catalog = self._build_catalog()
        try:
            with self._busy():
                rows, msg = self._run_read_single_target(
                    tgt,
                    adapter,
                    catalog,
                    include_pending=include_pending,
                    include_permanent=include_permanent,
                )
        except Exception as exc:
            u_msg, tech = format_diagnostic_error(exc, action="Read DTCs", target_name=tgt.name)
            self._set_status(u_msg, tech)
            return []
        self._apply_read_result(rows, msg)
        return [entry for _mod, _pid, entry in rows]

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
        except Exception as exc:
            u_msg, tech = format_diagnostic_error(exc, action="Module scan")
            self._set_status(u_msg, tech)
            return []
        self._apply_read_result(rows, msg)
        return [entry for _mod, _pid, entry in rows]

    def read_freeze_frame(self) -> None:
        """Synchronously read Freeze Frame data for the selected session or module."""
        if self._worker_busy:
            return
        selected = self._selected_dtc_entry()

        prov = self._provider()
        if prov is not None:
            try:
                with self._busy():
                    snap = prov.read_freeze_frame(dtc_entry=selected)
            except Exception as exc:
                u_msg, tech = format_diagnostic_error(exc, action="Read Freeze Frame")
                self._set_status(u_msg, tech)
                return
            self._render_freeze_frame(snap)
            return

        tgt = self.current_target()
        if tgt is None:
            self._set_status("Select a specific module to read Freeze Frame.")
            return
        if not self._ensure_bus_available():
            return
        adapter = self._adapter_snapshot()
        catalog = self._build_catalog()
        try:
            with self._busy():
                snap = self._run_on_target(
                    tgt, adapter, catalog, lambda dprov: dprov.read_freeze_frame(dtc_entry=selected)
                )
        except Exception as exc:
            u_msg, tech = format_diagnostic_error(
                exc, action="Read Freeze Frame", target_name=tgt.name
            )
            self._set_status(u_msg, tech)
            return
        self._render_freeze_frame(snap)

    def _render_freeze_frame(self, snap: Any) -> None:
        header = f"Freeze Frame ({snap.protocol_id})"
        if snap.dtc_code:
            header += f" - DTC {snap.dtc_code}"
        if snap.note:
            header += f": {snap.note}"
        self.ff_header_label.setText(header)
        self.ff_table.setRowCount(len(snap.fields))
        for idx, f in enumerate(snap.fields):
            val_txt = f"{f.value:.3f}" if isinstance(f.value, float) else str(f.value)
            self.ff_table.setItem(idx, 0, QTableWidgetItem(f.name))
            self.ff_table.setItem(idx, 1, QTableWidgetItem(val_txt))
            self.ff_table.setItem(idx, 2, QTableWidgetItem(f.unit))
        self._set_status(header)

    def clear_dtcs(self) -> bool:
        """Synchronously clear DTCs after explicit operator confirmation."""
        if self._worker_busy:
            return False
        prov = self._provider()
        if prov is not None:
            if not self._confirm_clear_prompt(f"ECU ({prov.protocol_id})"):
                return False
            try:
                with self._busy():
                    prov.clear_dtcs(confirmed=True)
            except Exception as exc:
                u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs")
                self._set_status(u_msg, tech)
                return False
            self._apply_clear_result(f"DTCs cleared via {prov.protocol_id}.")
            return True

        tgt = self.current_target()
        if tgt is None:
            self._set_status("Select a specific module to clear DTCs.")
            return False
        if not tgt.supports_clear:
            self._set_status(f"{tgt.name} does not support clearing DTCs.")
            return False
        if not self._confirm_clear_prompt(tgt.name):
            return False
        if not self._ensure_bus_available():
            return False
        adapter = self._adapter_snapshot()
        catalog = self._build_catalog()
        try:
            with self._busy():
                self._run_on_target(tgt, adapter, catalog, lambda dprov: dprov.clear_dtcs(confirmed=True))
        except Exception as exc:
            u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs", target_name=tgt.name)
            self._set_status(u_msg, tech)
            return False
        self._apply_clear_result(f"DTCs cleared on {tgt.name}.")
        return True
