"""Modal dialog to view, add, edit, revoke/restore, and delete session agreements."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.theme import DARK_THEME, ThemeTokens
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from nulz.agent.chat_agent import ChatAgent
    from nulz.agent.types import SessionAgreement


class AgreementsDialog(QDialog):
    """Dedicated editor for durable session agreements that survive /compact."""

    def __init__(
        self,
        agent: ChatAgent,
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.agent = agent
        self._theme = theme
        self._agreements: list[SessionAgreement] = []
        self._selected_id: str | None = None

        self.setWindowTitle("Session Agreements")
        self.resize(620, 400)
        self.setMinimumSize(480, 320)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(8)

        hint = QLabel(
            "Durable engineering constraints and calibration rules attached to this chat session "
            "(included in every turn and preserved across /compact).",
            self,
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {theme.muted}; font-size: 11px;")
        root.addWidget(hint)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        root.addWidget(splitter, 1)

        self._build_left_pane(splitter)
        self._build_right_pane(splitter)
        splitter.setSizes([240, 360])
        set_ui_ids(
            (
                (self, "dialog.agreements"),
                (self.list_widget, "dialog.agreements.list"),
                (self.new_btn, "dialog.agreements.new_btn"),
                (self.delete_btn, "dialog.agreements.delete_btn"),
                (self.title_edit, "dialog.agreements.title"),
                (self.detail_edit, "dialog.agreements.detail"),
                (self.active_check, "dialog.agreements.active_check"),
                (self.save_btn, "dialog.agreements.save_btn"),
                (self.close_btn, "dialog.agreements.close_btn"),
            )
        )
        self._reload_list()

    def _build_left_pane(self, splitter: QSplitter) -> None:
        left = QWidget(splitter)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 4, 0)
        left_lay.setSpacing(6)

        self.list_widget = QListWidget(left)
        self.list_widget.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_widget.currentItemChanged.connect(self._on_selection_changed)
        left_lay.addWidget(self.list_widget, 1)

        left_btns = QHBoxLayout()
        left_btns.setSpacing(6)
        self.new_btn = QPushButton("Add", left)
        self.new_btn.clicked.connect(self._on_new)
        left_btns.addWidget(self.new_btn)

        self.delete_btn = QPushButton("Delete", left)
        self.delete_btn.clicked.connect(self._on_delete)
        left_btns.addWidget(self.delete_btn)
        left_btns.addStretch(1)
        left_lay.addLayout(left_btns)

    def _build_right_pane(self, splitter: QSplitter) -> None:
        right = QWidget(splitter)
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(4, 0, 0, 0)
        right_lay.setSpacing(6)

        right_lay.addWidget(QLabel("Title:", right))
        self.title_edit = QLineEdit(right)
        self.title_edit.setPlaceholderText("Short rule title (e.g. Do not modify Map 1)")
        self.title_edit.textChanged.connect(self._sync_buttons)
        right_lay.addWidget(self.title_edit)

        right_lay.addWidget(QLabel("Detail:", right))
        self.detail_edit = QPlainTextEdit(right)
        self.detail_edit.setTabChangesFocus(True)
        self.detail_edit.setPlaceholderText("Exact constraint, scope, or calibration rule...")
        self.detail_edit.textChanged.connect(self._sync_buttons)
        right_lay.addWidget(self.detail_edit, 1)

        self.active_check = QCheckBox("Active (inject into every agent turn)", right)
        self.active_check.setChecked(True)
        right_lay.addWidget(self.active_check)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, right)
        self.save_btn = box.addButton("Save", QDialogButtonBox.ButtonRole.AcceptRole)
        self.save_btn.clicked.connect(self._on_save)
        self.close_btn = box.button(QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(self.accept)
        right_lay.addWidget(box)

    def _reload_list(self, select_id: str | None = None) -> None:
        self._agreements = self.agent.list_agreements(include_revoked=True)
        target_row = -1
        with QSignalBlocker(self.list_widget):
            self.list_widget.clear()
            for idx, agr in enumerate(self._agreements):
                prefix = "[active] " if agr.status == "active" else "[revoked] "
                item = QListWidgetItem(f"{prefix}{agr.title}")
                item.setData(Qt.ItemDataRole.UserRole, agr.id)
                if agr.status != "active":
                    item.setForeground(Qt.GlobalColor.gray)
                self.list_widget.addItem(item)
                if select_id is not None and select_id != "" and agr.id == select_id:
                    target_row = idx

        if target_row >= 0:
            self.list_widget.setCurrentRow(target_row)
            self._load_agreement(self._agreements[target_row])
        elif self._agreements:
            self.list_widget.setCurrentRow(0)
            self._load_agreement(self._agreements[0])
        else:
            self._enter_new_mode()
        self._sync_buttons()

    def _load_agreement(self, agr: SessionAgreement) -> None:
        self._selected_id = agr.id
        self.title_edit.setText(agr.title)
        self.detail_edit.setPlainText(agr.detail)
        self.active_check.setChecked(agr.status == "active")
        self._sync_buttons()

    def _enter_new_mode(self) -> None:
        self._selected_id = None
        with QSignalBlocker(self.list_widget):
            self.list_widget.clearSelection()
            self.list_widget.setCurrentRow(-1)
        self.title_edit.clear()
        self.detail_edit.clear()
        self.active_check.setChecked(True)
        self.title_edit.setFocus()
        self._sync_buttons()

    def _on_selection_changed(
        self, current: QListWidgetItem | None, _prev: QListWidgetItem | None
    ) -> None:
        if current is None:
            return
        agr_id = current.data(Qt.ItemDataRole.UserRole)
        found = next((a for a in self._agreements if a.id == agr_id), None)
        if found is not None:
            self._load_agreement(found)

    def _on_new(self) -> None:
        self._enter_new_mode()

    def _on_save(self) -> None:
        title = self.title_edit.text().strip()
        detail = self.detail_edit.toPlainText().strip()
        if not title or not detail:
            return
        status = "active" if self.active_check.isChecked() else "revoked"
        if self._selected_id is None:
            created = self.agent.create_agreement(title, detail)
            if status != "active":
                self.agent.update_agreement(created.id, status=status)
            self._reload_list(select_id=created.id)
        else:
            updated = self.agent.update_agreement(
                self._selected_id,
                title=title,
                detail=detail,
                status=status,
            )
            self._reload_list(select_id=updated.id if updated is not None else None)

    def _on_delete(self) -> None:
        if self._selected_id is None:
            return
        self.agent.delete_agreement(self._selected_id)
        self._reload_list()

    def _sync_buttons(self) -> None:
        can_save = bool(self.title_edit.text().strip() and self.detail_edit.toPlainText().strip())
        self.save_btn.setEnabled(can_save)
        self.delete_btn.setEnabled(self._selected_id is not None)
