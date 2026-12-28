"""ProtocolParametersDialog: live parameter selection for an active ProtocolSession."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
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

from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from nulz.protocols.base import ProtocolParameter, ProtocolSession


class ProtocolParametersDialog(QDialog):
    """Select which parameters an active ``ProtocolSession`` polls live."""

    def __init__(
        self,
        session: ProtocolSession,
        *,
        session_label: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.session = session
        self._params: tuple[ProtocolParameter, ...] = tuple(
            sorted(
                session.available_parameters(),
                key=lambda p: (p.group.lower(), p.label.lower(), p.key.lower()),
            )
        )
        self._checked: set[str] = set(session.selected_parameters())
        if not self._checked:
            defaults = session.default_poll_keys()
            self._checked = set(defaults) if defaults else {p.key for p in self._params[:12]}
        self._visible_params: list[ProtocolParameter] = []
        self._updating_table = False

        title_suffix = f" ({session_label})" if session_label else f" ({session.protocol_id})"
        self.setWindowTitle(f"Select Poll Parameters{title_suffix}")
        self.setMinimumSize(680, 480)

        root = QVBoxLayout(self)
        root.setSpacing(8)
        root.addLayout(self._build_filter_row())
        root.addWidget(self._build_params_table(), 1)

        self.summary_label = QLabel("", self)
        root.addWidget(self.summary_label)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Apply | QDialogButtonBox.StandardButton.Close,
            self,
        )
        apply_btn = btns.button(QDialogButtonBox.StandardButton.Apply)
        assert apply_btn is not None  # noqa: S101
        self.apply_btn = apply_btn
        self.apply_btn.clicked.connect(self._apply_selection)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

        set_ui_ids(
            [
                (self, "dialog.protocol_params"),
                (self.search_edit, "dialog.protocol_params.search"),
                (self.table, "dialog.protocol_params.table"),
                (self.apply_btn, "dialog.protocol_params.apply"),
                (self.summary_label, "dialog.protocol_params.summary"),
            ]
        )
        self._rebuild_table()

    def _build_filter_row(self) -> QHBoxLayout:
        filter_row = QHBoxLayout()
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Filter by parameter name, key, or group...")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._rebuild_table)
        filter_row.addWidget(self.search_edit, 1)

        self.select_default_btn = QPushButton("Default", self)
        self.select_default_btn.clicked.connect(self._select_defaults)
        filter_row.addWidget(self.select_default_btn)

        self.select_all_btn = QPushButton("All", self)
        self.select_all_btn.clicked.connect(self._select_all_visible)
        filter_row.addWidget(self.select_all_btn)

        self.clear_btn = QPushButton("Clear", self)
        self.clear_btn.clicked.connect(self._clear_all)
        filter_row.addWidget(self.clear_btn)
        return filter_row

    def _build_params_table(self) -> QTableWidget:
        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(["Parameter", "Key", "Unit", "Group"])
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table.itemChanged.connect(self._on_item_changed)
        return self.table

    def _rebuild_table(self) -> None:
        query = self.search_edit.text().strip().lower()
        self._visible_params = [
            p
            for p in self._params
            if not query
            or query in p.label.lower()
            or query in p.key.lower()
            or query in p.group.lower()
        ]
        self._updating_table = True
        try:
            self.table.setRowCount(len(self._visible_params))
            for row, param in enumerate(self._visible_params):
                name_item = QTableWidgetItem(param.label)
                name_item.setFlags(name_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                name_item.setCheckState(
                    Qt.CheckState.Checked if param.key in self._checked else Qt.CheckState.Unchecked
                )
                name_item.setData(Qt.ItemDataRole.UserRole, param.key)
                if param.description:
                    name_item.setToolTip(param.description)
                self.table.setItem(row, 0, name_item)
                self.table.setItem(row, 1, QTableWidgetItem(param.key))
                self.table.setItem(row, 2, QTableWidgetItem(param.unit))
                self.table.setItem(row, 3, QTableWidgetItem(param.group))
        finally:
            self._updating_table = False
        self._update_summary()

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_table or item.column() != 0:
            return
        key = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not key:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._checked.add(key)
        else:
            self._checked.discard(key)
        self._update_summary()

    def _update_summary(self) -> None:
        total = len(self._params)
        selected = len(self._checked)
        self.summary_label.setText(f"{selected} of {total} parameter(s) selected.")
        self.apply_btn.setEnabled(selected > 0)

    def _select_defaults(self) -> None:
        defaults = self.session.default_poll_keys()
        self._checked = set(defaults) if defaults else {p.key for p in self._params[:12]}
        self._rebuild_table()

    def _select_all_visible(self) -> None:
        for p in self._visible_params:
            self._checked.add(p.key)
        self._rebuild_table()

    def _clear_all(self) -> None:
        self._checked.clear()
        self._rebuild_table()

    def selected_keys(self) -> tuple[str, ...]:
        return tuple(p.key for p in self._params if p.key in self._checked)

    def _apply_selection(self) -> None:
        chosen = self.selected_keys()
        if not chosen:
            return
        self.session.select_parameters(chosen)
        self.accept()
