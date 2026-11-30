"""Recorded Events inspector dialog: filter, seek, and rename manual markers."""

from __future__ import annotations

from typing import Callable

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.controller import DashboardController, format_replay_time
from tools.can_dashboard.events import EVENT_KINDS, EventRecord


class EventsDialog(QDialog):
    """Inspect manual and automatic events, seek replay, and rename manual markers."""

    def __init__(
        self,
        controller: DashboardController,
        *,
        on_seek: Callable[[float], None] | None = None,
        on_events_changed: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._on_seek = on_seek
        self._on_events_changed = on_events_changed
        self._visible_events: list[EventRecord] = []
        self.setWindowTitle("Recorded Events")
        self.setMinimumSize(560, 380)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        top = QHBoxLayout()
        top.addWidget(QLabel("Type"))
        self.filter_combo = QComboBox()
        self.filter_combo.addItem("All")
        for kind in EVENT_KINDS:
            self.filter_combo.addItem(kind)
        self.filter_combo.currentTextChanged.connect(self.refresh)
        top.addWidget(self.filter_combo)
        top.addStretch(1)
        source_lbl = QLabel(
            "Replay recording" if controller.player is not None else "Current recording"
        )
        source_lbl.setProperty("role", "muted")
        top.addWidget(source_lbl)
        root.addLayout(top)

        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(["Time", "Type", "Label", "Source"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.itemDoubleClicked.connect(lambda _item: self._seek_selected())
        self.table.itemSelectionChanged.connect(self._sync_buttons)
        root.addWidget(self.table, 1)

        footer = QHBoxLayout()
        self.seek_btn = QPushButton("Jump to Event")
        self.seek_btn.clicked.connect(self._seek_selected)
        footer.addWidget(self.seek_btn)

        self.rename_btn = QPushButton("Rename Marker...")
        self.rename_btn.clicked.connect(self._rename_selected)
        footer.addWidget(self.rename_btn)

        footer.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.setProperty("accent", "true")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        root.addLayout(footer)

        self.refresh()

    def _selected_event(self) -> EventRecord | None:
        row = self.table.currentRow()
        if 0 <= row < len(self._visible_events):
            return self._visible_events[row]
        return None

    def _sync_buttons(self) -> None:
        ev = self._selected_event()
        self.seek_btn.setEnabled(ev is not None and self.controller.player is not None)
        self.rename_btn.setEnabled(ev is not None and ev.is_manual)

    def _seek_selected(self) -> None:
        ev = self._selected_event()
        if ev is None or self.controller.player is None:
            return
        if self._on_seek is not None:
            self._on_seek(ev.time)
        else:
            self.controller.replay_seek(ev.time)
        self.accept()

    def _rename_selected(self) -> None:
        ev = self._selected_event()
        if ev is None or not ev.is_manual:
            return
        new_label, ok = QInputDialog.getText(
            self,
            "Rename Marker",
            "Marker label:",
            text=ev.label,
        )
        if not ok or not new_label.strip():
            return
        updated = self.controller.rename_marker(ev, new_label.strip())
        if updated is not None:
            self.refresh()
            if self._on_events_changed is not None:
                self._on_events_changed()

    def refresh(self) -> None:
        chosen = self.filter_combo.currentText()
        all_events = self.controller.events()
        self._visible_events = [
            ev for ev in all_events if chosen == "All" or ev.kind == chosen
        ]
        self.table.setRowCount(len(self._visible_events))
        for row, ev in enumerate(self._visible_events):
            self.table.setItem(row, 0, QTableWidgetItem(format_replay_time(ev.time)))
            self.table.setItem(row, 1, QTableWidgetItem(ev.kind))
            self.table.setItem(row, 2, QTableWidgetItem(ev.label))
            self.table.setItem(row, 3, QTableWidgetItem(ev.source))
        self._sync_buttons()
