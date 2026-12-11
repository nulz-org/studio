"""RomRaider UDP Live Feed configuration and channel preview dialog."""

from __future__ import annotations

import math

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard.controller import DashboardController


class LiveFeedDialog(QDialog):
    """Configure the UDP live engineering value feed and inspect published channels."""

    def __init__(
        self,
        controller: DashboardController,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("RomRaider Live Feed")
        self.setMinimumSize(580, 420)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        controls = QHBoxLayout()
        self.enable_check = QCheckBox("Enable UDP feed")
        self.enable_check.setChecked(controller.feed_settings.enabled)
        controls.addWidget(self.enable_check)

        controls.addWidget(QLabel("Endpoint"))
        self.endpoint_edit = QLineEdit(
            dashboard_settings.endpoint_text(
                controller.feed_settings.host,
                controller.feed_settings.port,
            )
        )
        self.endpoint_edit.setPlaceholderText("127.0.0.1:28765")
        controls.addWidget(self.endpoint_edit, 1)

        self.apply_btn = QPushButton("Apply")
        self.apply_btn.setProperty("accent", "true")
        self.apply_btn.clicked.connect(self._on_apply)
        controls.addWidget(self.apply_btn)
        root.addLayout(controls)

        self.status_label = QLabel(controller.feed_status)
        self.status_label.setProperty("role", "muted")
        root.addWidget(self.status_label)

        self.error_label = QLabel("")
        self.error_label.setProperty("role", "error")
        self.error_label.hide()
        root.addWidget(self.error_label)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Filter channels by name or RomRaider key...")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self.refresh)
        root.addWidget(self.search_edit)

        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(["Channel", "Key", "Value", "Unit"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        root.addWidget(self.table, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        root.addLayout(footer)

        self.refresh()

    def _on_apply(self) -> None:
        try:
            feed = dashboard_settings.parse_feed_form(
                self.enable_check.isChecked(),
                self.endpoint_edit.text(),
            )
        except ValueError as error:
            self.error_label.setText(str(error))
            self.error_label.show()
            return
        self.error_label.setText("")
        self.error_label.hide()
        self.controller.apply_feed(feed)
        self.refresh()

    def refresh(self) -> None:
        self.status_label.setText(self.controller.feed_status)
        self.endpoint_edit.setEnabled(not self.controller.feed_settings.enabled)
        needle = self.search_edit.text().strip().lower()
        channels = [
            ch
            for ch in self.controller.feed_channels
            if not needle
            or needle in ch.name.lower()
            or needle in ch.key.lower()
            or needle in ch.source.lower()
        ]
        self.table.setRowCount(len(channels))
        for row, ch in enumerate(channels):
            val = self.controller.metric_value(ch.source, convert_units=False)
            if isinstance(val, (int, float)) and math.isfinite(val):
                text = f"{val:.3f}"
            elif val is not None:
                text = str(val)
            else:
                text = "--"
            self.table.setItem(row, 0, QTableWidgetItem(ch.name))
            self.table.setItem(row, 1, QTableWidgetItem(ch.key))
            self.table.setItem(row, 2, QTableWidgetItem(text))
            self.table.setItem(row, 3, QTableWidgetItem(ch.units))
