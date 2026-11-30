"""Protocol & Schema diagnostics dialog."""

from __future__ import annotations

from typing import Callable

from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.controller import DashboardController, schema_status


class ProtocolInfoDialog(QDialog):
    """Display protocol version, schema CRC verification, dynamic page, and link diagnostics."""

    def __init__(
        self,
        controller: DashboardController,
        *,
        channel: str,
        ack: bool,
        on_open_settings: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._channel = channel
        self._ack = ack
        self._on_open_settings = on_open_settings
        self.setWindowTitle("Protocol & Schema Info")
        self.setMinimumSize(520, 380)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        self.table = QTableWidget(0, 2, self)
        self.table.setHorizontalHeaderLabels(["Field", "Value"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        root.addWidget(self.table, 1)

        note = QLabel(
            "Schema CRC is verified continuously against the ECU telemetry stream. "
            "A header warning appears when firmware profile identity diverges from the decoder schema."
        )
        note.setWordWrap(True)
        note.setProperty("role", "muted")
        root.addWidget(note)

        footer = QHBoxLayout()
        if on_open_settings is not None:
            settings_btn = QPushButton("Settings...")
            settings_btn.clicked.connect(self._open_settings)
            footer.addWidget(settings_btn)
        footer.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.setProperty("accent", "true")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        root.addLayout(footer)

        self.refresh()

    def _open_settings(self) -> None:
        self.accept()
        if self._on_open_settings is not None:
            self._on_open_settings()

    def refresh(self) -> None:
        ctrl = self.controller
        model = ctrl.model
        stats = model.stats(ctrl.clock.monotonic())
        expected = model.decoder.expected_identity
        received = model.decoder.reported_identity
        exp_text = f"v{expected[0]} / profile {expected[1]} / 0x{expected[2]:04X}"
        rec_text = (
            f"v{received[0]} / profile {received[1]} / 0x{received[2]:04X}"
            if received is not None
            else "waiting"
        )
        mode = (
            "Replay file"
            if ctrl.player is not None
            else "Deterministic demo"
            if ctrl.demo_source
            else "Active ACK"
            if self._ack
            else "Listen-only"
        )
        rows = [
            ("Protocol / Decoder", exp_text),
            ("Reported ECU identity", rec_text),
            ("Schema verification", f"{schema_status(model)} (mismatch {stats.schema_mismatches})"),
            (
                "Active ECU Dynamic Page",
                f"{model.page_configuration_label or 'Default'} (echo: {ctrl.page_metric('page_echo') or '--'})",
            ),
            (
                "CAN channel & frame ID",
                f"{self._channel} · {ctrl.bitrate // 1000} kbit/s · 0x{model.can_id:03X}",
            ),
            ("Transport mode", f"{mode} ({ctrl.source_state}: {ctrl.source_detail})"),
            (
                "Live packet rate",
                f"{stats.snapshot_hz:.1f} Hz groups / {stats.telemetry_frame_hz:.1f} Hz frames",
            ),
            (
                "Link diagnostics",
                f"loss {stats.missed_snapshots} · incomplete {stats.incomplete_groups} · "
                f"malformed {stats.malformed_frames} · errors {stats.error_frames} · drops {ctrl.source_drops}",
            ),
            ("Last control status", ctrl.control_status),
            ("RomRaider live feed", ctrl.feed_status),
        ]
        self.table.setRowCount(len(rows))
        for idx, (label, value) in enumerate(rows):
            self.table.setItem(idx, 0, QTableWidgetItem(label))
            self.table.setItem(idx, 1, QTableWidgetItem(value))
