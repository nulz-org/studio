"""DtcManagerDialog: protocol-agnostic DTC read, Freeze Frame view, and confirmed Clear DTC."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable

from PySide6.QtCore import Qt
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
)
from nulz.plugins.api import DiagnosticsRegistry, ProtocolRegistry, TransportRegistry
from nulz.protocols.base import DtcEntry, ProtocolError, ProtocolSession
from nulz.transport.base import TransportConfig, TransportConnection, TransportError

_ALL_TARGETS_SENTINEL = "__all_compatible_targets__"


def _transport_kind_for(provider_id: str, interface: str) -> str:
    pid = (provider_id or "").strip().lower()
    iface = (interface or "").strip().lower()
    if pid == "serial-kline" or iface in ("kline", "iso9141", "iso14230"):
        return "kline"
    if pid in ("python-can", "j2534") or iface in ("can", "iso15765", "pcan", "gs_usb", "socketcan", "slcan", "kvaser", "vector", "virtual"):
        return "can"
    return ""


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

        self.pending_cb = QCheckBox("Pending (Mode 07)", self)
        self.pending_cb.setChecked(True)
        top.addWidget(self.pending_cb)

        self.permanent_cb = QCheckBox("Permanent (Mode 0A)", self)
        self.permanent_cb.setChecked(False)
        top.addWidget(self.permanent_cb)
        root.addLayout(top)

        # Action bar
        btns = QHBoxLayout()
        self.read_btn = QPushButton("Read DTCs", self)
        self.read_btn.clicked.connect(self.read_dtcs)
        btns.addWidget(self.read_btn)

        self.freeze_btn = QPushButton("Read Freeze Frame", self)
        self.freeze_btn.clicked.connect(self.read_freeze_frame)
        btns.addWidget(self.freeze_btn)

        btns.addStretch(1)

        self.clear_btn = QPushButton("Clear DTCs...", self)
        self.clear_btn.clicked.connect(self.clear_dtcs)
        btns.addWidget(self.clear_btn)
        root.addLayout(btns)

        # DTC list
        dtc_box = QGroupBox("Diagnostic Trouble Codes", self)
        dtc_lay = QVBoxLayout(dtc_box)
        self.dtc_table = QTableWidget(0, 5, self)
        self.dtc_table.setHorizontalHeaderLabels(["Module", "Code", "Status", "Raw", "Description"])
        self.dtc_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.dtc_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.dtc_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        hdr = self.dtc_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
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
        self._transport_provider = (provider_id or "").strip().lower()
        self._transport_interface = (interface or "").strip().lower()
        self._channel = (channel or "").strip()
        self._channel_label = (channel_label or "").strip()
        self._bitrate = int(bitrate or 500_000)
        self._update_adapter_label()
        self.session_combo.blockSignals(True)
        try:
            self._populate_sessions()
        finally:
            self.session_combo.blockSignals(False)
        self._sync_controls()

    def _open_connection_settings(self) -> None:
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
        proto = f"{self._transport_provider}/{self._transport_interface}" if self._transport_interface else (self._transport_provider or "none")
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

    def _target_compatibility_reason(self, target: DiagnosticTargetSpec) -> str:
        """Return empty string if current adapter can open ``target``, else human-readable reason."""
        if self._connection_factory is not None:
            return ""
        if self._transport_registry is None:
            return "No transport registry configured."
        if not self._transport_provider:
            return "No adapter provider configured (open Connection...)."
        if not self._channel:
            return "No adapter channel configured (open Connection...)."
        try:
            prov = self._transport_registry.get(self._transport_provider)
        except KeyError:
            return f"Transport provider {self._transport_provider!r} is not available."
        hint = (target.transport_hint or "").strip().lower()
        caps = getattr(prov, "capabilities", None)
        if hint == "can" and caps is not None and not (caps.can_frames or caps.isotp_native):
            return f"Requires CAN adapter (current: {self._transport_provider})."
        if hint == "kline" and caps is not None and not caps.kline_bytes:
            return f"Requires K-Line adapter (current: {self._transport_provider})."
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
                reason = self._target_compatibility_reason(tgt)
                if reason:
                    hint_low = (tgt.transport_hint or "").strip().lower()
                    hint_tag = (
                        "K-Line"
                        if hint_low == "kline"
                        else (hint_low.upper() or "UNAVAILABLE")
                    )
                    lbl = f"{tgt.name} [requires {hint_tag}]"
                else:
                    lbl = tgt.name
                self.session_combo.addItem(lbl, tgt)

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

    @contextmanager
    def _busy(self):
        self.read_btn.setEnabled(False)
        self.freeze_btn.setEnabled(False)
        self.clear_btn.setEnabled(False)
        self.session_combo.setEnabled(False)
        app = QApplication.instance()
        if app is not None:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            yield
        finally:
            if app is not None:
                QApplication.restoreOverrideCursor()
            self.session_combo.setEnabled(True)
            self._sync_controls()

    def _on_session_changed(self) -> None:
        self._entries.clear()
        self.dtc_table.setRowCount(0)
        self.ff_table.setRowCount(0)
        self.ff_header_label.setText("No freeze frame loaded.")
        self._sync_controls()

    def _sync_controls(self) -> None:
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
            self.clear_btn.setEnabled(can_tx)
            is_obd = (sess.protocol_id or "").strip().lower() == "obd2"
            self.pending_cb.setEnabled(is_obd)
            self.permanent_cb.setEnabled(is_obd)
            if not is_open:
                self.status_label.setText("Selected diagnostic session is closed.")
            elif listen_only:
                self.status_label.setText("Session is in listen-only mode; active diagnostic requests disabled.")
            else:
                self.status_label.setText(f"Ready ({sess.protocol_id}).")
            return

        if scan_all:
            compat = self._compatible_targets_for_scan()
            can_scan = bool(compat)
            self.read_btn.setEnabled(can_scan)
            self.freeze_btn.setEnabled(False)
            self.clear_btn.setEnabled(False)
            has_obd = any(t.protocol_id.strip().lower() == "obd2" for t in compat)
            self.pending_cb.setEnabled(has_obd)
            self.permanent_cb.setEnabled(has_obd)
            if can_scan:
                self.status_label.setText(
                    f"Ready to scan {len(compat)} compatible module(s). Select a single module to clear DTCs."
                )
            else:
                self.status_label.setText("No compatible modules available for the current adapter.")
            return

        if tgt is not None:
            reason = self._target_compatibility_reason(tgt)
            ok = not reason
            self.read_btn.setEnabled(ok)
            self.freeze_btn.setEnabled(ok and bool(tgt.supports_freeze_frame))
            self.clear_btn.setEnabled(ok and bool(tgt.supports_clear))
            is_obd = tgt.protocol_id.strip().lower() == "obd2"
            self.pending_cb.setEnabled(is_obd)
            self.permanent_cb.setEnabled(is_obd)
            if reason:
                self.status_label.setText(f"{tgt.name}: {reason}")
            else:
                desc = f" – {tgt.description}" if tgt.description else ""
                self.status_label.setText(f"Ready ({tgt.protocol_id}){desc}")
            return

        self.read_btn.setEnabled(False)
        self.freeze_btn.setEnabled(False)
        self.clear_btn.setEnabled(False)
        self.pending_cb.setEnabled(False)
        self.permanent_cb.setEnabled(False)
        self.status_label.setText(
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
            self.status_label.setText(f"Adapter is busy ({reason}). Stop live capture first.")
            return False
        ok = self._ask_confirmation(
            "Disconnect Live Stream",
            f"The adapter is currently in use ({reason}).\n\n"
            "Disconnect the live telemetry stream so DTC Manager can query the vehicle?",
        )
        if not ok:
            self.status_label.setText("Operation cancelled while live telemetry stream is active.")
            return False
        self._on_disconnect_live_bus()
        return True

    def _open_target_connection(
        self, target: DiagnosticTargetSpec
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
        prov = self._transport_registry.get(self._transport_provider)
        hint = (target.transport_hint or "").strip().lower()
        iface = self._transport_interface
        bitrate = self._bitrate
        if hint == "kline":
            if self._transport_provider == "j2534" and iface not in ("iso14230", "iso9141"):
                iface = "iso14230"
            elif self._transport_provider == "serial-kline" and not iface:
                iface = "kline"
            if bitrate >= 50_000 or bitrate <= 0:
                bitrate = 10_400
        elif hint == "can":
            if self._transport_provider == "j2534" and iface in ("iso14230", "iso9141"):
                iface = "can"
            if bitrate < 50_000:
                bitrate = 500_000
        cfg = TransportConfig(
            provider_id=self._transport_provider,
            interface=iface,
            channel=self._channel,
            bitrate=bitrate,
            listen_only=False,
            reset_channel=self._reset_channel,
            protocol="kline" if hint == "kline" else "can",
        )
        conn = prov.open(cfg)
        return conn, True

    def _create_target_session(
        self, target: DiagnosticTargetSpec, conn: TransportConnection
    ) -> ProtocolSession:
        if self._protocol_registry is None:
            raise ProtocolError("No protocol registry configured.")
        proto_prov = self._protocol_registry.get(target.protocol_id)
        return proto_prov.create_session(conn, **dict(target.protocol_options or {}))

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
            raw_item = QTableWidgetItem(
                f"0x{raw_int:06X}" if is_24bit else f"0x{raw_int:04X}"
            )
            desc_item = QTableWidgetItem(entry.description)
            self.dtc_table.setItem(row, 0, mod_item)
            self.dtc_table.setItem(row, 1, code_item)
            self.dtc_table.setItem(row, 2, st_item)
            self.dtc_table.setItem(row, 3, raw_item)
            self.dtc_table.setItem(row, 4, desc_item)
        if rows:
            self.dtc_table.selectRow(0)

    def read_dtcs(self) -> list[DtcEntry]:
        prov = self._provider()
        if prov is not None:
            try:
                with self._busy():
                    entries = prov.read_dtcs(
                        include_pending=self.pending_cb.isChecked(),
                        include_permanent=self.permanent_cb.isChecked(),
                    )
            except Exception as exc:
                self.status_label.setText(f"Read DTCs failed: {exc}")
                return []
            self._populate_dtc_table([(prov.protocol_id, prov.protocol_id, e) for e in entries])
            if entries:
                self.status_label.setText(f"Read {len(entries)} DTC(s) via {prov.protocol_id}.")
            else:
                self.status_label.setText(f"No DTCs stored ({prov.protocol_id}).")
            return list(entries)

        if self.is_scan_all_selected():
            return self._scan_all_targets()

        tgt = self.current_target()
        if tgt is None:
            self.status_label.setText("No active diagnostic session or module selected.")
            return []
        if not self._ensure_bus_available():
            return []
        try:
            with self._busy():
                conn, owns = self._open_target_connection(tgt)
                try:
                    sess = self._create_target_session(tgt, conn)
                    with sess:
                        dprov = DiagnosticsProvider(sess, catalog=self._build_catalog(sess))
                        entries = dprov.read_dtcs(
                            include_pending=self.pending_cb.isChecked(),
                            include_permanent=self.permanent_cb.isChecked(),
                        )
                finally:
                    if owns:
                        try:
                            conn.close()
                        except Exception:
                            pass
        except Exception as exc:
            self.status_label.setText(f"Read DTCs failed ({tgt.name}): {exc}")
            return []
        self._populate_dtc_table([(tgt.name, tgt.protocol_id, e) for e in entries])
        if entries:
            self.status_label.setText(f"Read {len(entries)} DTC(s) from {tgt.name}.")
        else:
            self.status_label.setText(f"No DTCs stored in {tgt.name}.")
        return list(entries)

    def _scan_all_targets(self) -> list[DtcEntry]:
        targets = self._compatible_targets_for_scan()
        if not targets:
            self.status_label.setText("No compatible modules available to scan.")
            return []
        if not self._ensure_bus_available():
            return []
        rows: list[tuple[str, str, DtcEntry]] = []
        responded = 0
        no_response: list[str] = []
        shared_conn: TransportConnection | None = None
        shared_owns = False
        try:
            with self._busy():
                # Reuse one open connection across homogeneous targets when not using a per-target factory.
                can_share = (
                    self._connection_factory is None
                    and len({(t.transport_hint or "").strip().lower() for t in targets}) == 1
                )
                if can_share:
                    shared_conn, shared_owns = self._open_target_connection(targets[0])
                for tgt in targets:
                    conn = shared_conn
                    owns = False
                    try:
                        if conn is None:
                            conn, owns = self._open_target_connection(tgt)
                        sess = self._create_target_session(tgt, conn)
                        with sess:
                            dprov = DiagnosticsProvider(sess, catalog=self._build_catalog(sess))
                            entries = dprov.read_dtcs(
                                include_pending=self.pending_cb.isChecked(),
                                include_permanent=self.permanent_cb.isChecked(),
                                timeout_s=0.8,
                            )
                        responded += 1
                        for entry in entries:
                            rows.append((tgt.name, tgt.protocol_id, entry))
                    except (ProtocolError, TransportError, TimeoutError, OSError):
                        no_response.append(tgt.name)
                    finally:
                        if owns and conn is not None:
                            try:
                                conn.close()
                            except Exception:
                                pass
        except Exception as exc:
            self.status_label.setText(f"Module scan failed: {exc}")
            return []
        finally:
            if shared_owns and shared_conn is not None:
                try:
                    shared_conn.close()
                except Exception:
                    pass

        self._populate_dtc_table(rows)
        nr_note = f" ({len(no_response)} no response)" if no_response else ""
        if rows:
            self.status_label.setText(
                f"Scanned {responded}/{len(targets)} module(s){nr_note} · found {len(rows)} DTC(s)."
            )
        elif responded > 0:
            self.status_label.setText(
                f"Scanned {responded}/{len(targets)} module(s){nr_note} · no DTCs stored."
            )
        else:
            self.status_label.setText(
                f"No modules responded ({len(targets)} scanned). Check ignition and adapter connection."
            )
        return [entry for _mod, _pid, entry in rows]

    def read_freeze_frame(self) -> None:
        selected: DtcEntry | None = None
        row = self.dtc_table.currentRow()
        if 0 <= row < len(self._entries):
            selected = self._entries[row][1]

        prov = self._provider()
        if prov is not None:
            try:
                with self._busy():
                    snap = prov.read_freeze_frame(dtc_entry=selected)
            except Exception as exc:
                self.status_label.setText(f"Read Freeze Frame failed: {exc}")
                return
            self._render_freeze_frame(snap)
            return

        tgt = self.current_target()
        if tgt is None:
            self.status_label.setText("Select a specific module to read Freeze Frame.")
            return
        if not self._ensure_bus_available():
            return
        try:
            with self._busy():
                conn, owns = self._open_target_connection(tgt)
                try:
                    sess = self._create_target_session(tgt, conn)
                    with sess:
                        dprov = DiagnosticsProvider(sess, catalog=self._build_catalog(sess))
                        snap = dprov.read_freeze_frame(dtc_entry=selected)
                finally:
                    if owns:
                        try:
                            conn.close()
                        except Exception:
                            pass
        except Exception as exc:
            self.status_label.setText(f"Read Freeze Frame failed ({tgt.name}): {exc}")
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
        self.status_label.setText(header)

    def clear_dtcs(self) -> bool:
        prov = self._provider()
        if prov is not None:
            ok = self._ask_confirmation(
                "Confirm Clear DTCs",
                f"Clear all stored/pending DTCs and freeze frames on ECU ({prov.protocol_id})?\n\n"
                "This mutates ECU diagnostic state and may also reset learned fuel trims and readiness monitors.",
            )
            if not ok:
                self.status_label.setText("Clear DTCs cancelled by operator.")
                return False
            try:
                with self._busy():
                    prov.clear_dtcs(confirmed=True)
            except Exception as exc:
                self.status_label.setText(f"Clear DTCs failed: {exc}")
                return False
            self._entries.clear()
            self.dtc_table.setRowCount(0)
            self.ff_table.setRowCount(0)
            self.ff_header_label.setText("Freeze frame cleared.")
            self.status_label.setText(f"DTCs cleared via {prov.protocol_id}.")
            return True

        tgt = self.current_target()
        if tgt is None:
            self.status_label.setText("Select a specific module to clear DTCs.")
            return False
        if not tgt.supports_clear:
            self.status_label.setText(f"{tgt.name} does not support clearing DTCs.")
            return False
        ok = self._ask_confirmation(
            "Confirm Clear DTCs",
            f"Clear all stored/pending DTCs and freeze frames on {tgt.name} ({tgt.protocol_id})?\n\n"
            "This mutates module diagnostic state and may also reset learned fuel trims and readiness monitors.",
        )
        if not ok:
            self.status_label.setText("Clear DTCs cancelled by operator.")
            return False
        if not self._ensure_bus_available():
            return False
        try:
            with self._busy():
                conn, owns = self._open_target_connection(tgt)
                try:
                    sess = self._create_target_session(tgt, conn)
                    with sess:
                        dprov = DiagnosticsProvider(sess, catalog=self._build_catalog(sess))
                        dprov.clear_dtcs(confirmed=True)
                finally:
                    if owns:
                        try:
                            conn.close()
                        except Exception:
                            pass
        except Exception as exc:
            self.status_label.setText(f"Clear DTCs failed ({tgt.name}): {exc}")
            return False
        self._entries.clear()
        self.dtc_table.setRowCount(0)
        self.ff_table.setRowCount(0)
        self.ff_header_label.setText("Freeze frame cleared.")
        self.status_label.setText(f"DTCs cleared on {tgt.name}.")
        return True
