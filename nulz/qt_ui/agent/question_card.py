"""Inline interactive QuestionCard rendered inside AgentChatDock for ask_user_question."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.theme import DARK_THEME, ThemeTokens
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from PySide6.QtGui import QMouseEvent, QResizeEvent

    from nulz.agent.types import ChatQuestion, QuestionRequest

MAX_QUESTION_BODY_HEIGHT = 260


class _FitScrollArea(QScrollArea):
    """Scroll area that keeps its inner widget width locked to the viewport width."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

    def _sync_inner_width(self) -> None:
        w = self.widget()
        if w is not None:
            vw = max(120, self.viewport().width())
            w.setMaximumWidth(vw)
            w.setMinimumWidth(vw)

    def setWidget(self, widget: QWidget) -> None:
        super().setWidget(widget)
        self._sync_inner_width()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_inner_width()


class _OptionRow(QFrame):
    """Clickable option row pairing an empty-text control with wrapped label & description."""

    def __init__(
        self,
        *,
        label: str,
        description: str = "",
        multi_select: bool = False,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("AgentQuestionOptionRow")
        self.option_label = label
        self._theme = theme
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)

        row = QHBoxLayout(self)
        row.setContentsMargins(6, 5, 6, 5)
        row.setSpacing(8)

        if multi_select:
            self.control: QRadioButton | QCheckBox = QCheckBox("", self)
        else:
            self.control = QRadioButton("", self)
        self.control.setProperty("opt_label", label)
        self.control.setFixedSize(18, 18)
        self.control.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.control.toggled.connect(self._on_toggled)
        row.addWidget(self.control, 0, Qt.AlignmentFlag.AlignTop)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        self.title_lbl = QLabel(label, self)
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        text_col.addWidget(self.title_lbl)

        self.desc_lbl: QLabel | None = None
        if description:
            self.desc_lbl = QLabel(description, self)
            self.desc_lbl.setWordWrap(True)
            self.desc_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
            text_col.addWidget(self.desc_lbl)

        row.addLayout(text_col, 1)
        self.set_theme(theme)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if isinstance(self.control, QCheckBox):
                self.control.setChecked(not self.control.isChecked())
            else:
                self.control.setChecked(True)
            event.accept()
            return
        super().mousePressEvent(event)

    def _on_toggled(self, _checked: bool) -> None:  # noqa: FBT001
        self._sync_style()

    def _sync_style(self) -> None:
        t = self._theme
        checked = self.control.isChecked()
        if checked:
            bg = "#1b2635" if t.is_dark else "#e6f0fb"
            border = "#2d4c70" if t.is_dark else "#a8c7e8"
        else:
            bg = "transparent"
            border = t.thin
        self.setStyleSheet(
            f"QFrame#AgentQuestionOptionRow {{ background: {bg}; "
            f"border: 1px solid {border}; border-radius: 5px; }}"
        )

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.title_lbl.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {theme.text}; background: transparent;"
        )
        if self.desc_lbl is not None:
            self.desc_lbl.setStyleSheet(
                f"font-size: 10px; color: {theme.muted}; background: transparent;"
            )
        self._sync_style()


class QuestionCard(QFrame):
    """Structured single/multi-select question card shown inline in the chat dock."""

    answered = Signal(str, dict)
    cancelled = Signal(str)

    def __init__(
        self,
        request: QuestionRequest,
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.request = request
        self._theme = theme
        self.setObjectName("AgentQuestionCard")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        self._widgets: list[dict[str, Any]] = []
        self._option_rows: list[_OptionRow] = []
        self._q_labels: list[QLabel] = []
        self._custom_edits: list[QLineEdit] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 10)
        root.setSpacing(8)

        self.title_lbl = QLabel(request.title or "Agent Question", self)
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        root.addWidget(self.title_lbl)

        self._scroll = _FitScrollArea(self)
        self._scroll.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._scroll.setMaximumHeight(MAX_QUESTION_BODY_HEIGHT)

        self._body = QWidget(self._scroll)
        self._body.setObjectName("AgentQuestionBody")
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(0, 0, 2, 2)
        self._body_layout.setSpacing(10)

        for idx, q in enumerate(request.questions):
            self._add_question_block(idx, q, theme)

        self._scroll.setWidget(self._body)
        root.addWidget(self._scroll)
        root.addLayout(self._build_footer_buttons())
        set_ui_ids(
            (
                (self, "agent.card.question"),
                (self.cancel_btn, "agent.card.question.cancel_btn"),
                (self.submit_btn, "agent.card.question.submit_btn"),
            )
        )

        self.set_theme(theme)
        QTimer.singleShot(0, self._fit_scroll_height)

    def _add_question_block(self, idx: int, q: ChatQuestion, theme: ThemeTokens) -> None:
        q_frame = QFrame(self._body)
        q_frame.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        q_layout = QVBoxLayout(q_frame)
        q_layout.setContentsMargins(0, 0, 0, 0)
        q_layout.setSpacing(4)

        hdr = f"{q.header}: {q.question}" if q.header else q.question
        q_lbl = QLabel(hdr, q_frame)
        q_lbl.setWordWrap(True)
        q_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        q_layout.addWidget(q_lbl)
        self._q_labels.append(q_lbl)

        entry: dict[str, Any] = {
            "key": q.header or f"q{idx}",
            "multi": q.multi_select,
            "radios": [],
            "checks": [],
            "custom": None,
        }
        if q.options:
            if q.multi_select:
                for opt in q.options:
                    row = _OptionRow(
                        label=opt.label,
                        description=opt.description,
                        multi_select=True,
                        theme=theme,
                        parent=q_frame,
                    )
                    q_layout.addWidget(row)
                    self._option_rows.append(row)
                    entry["checks"].append(row.control)
            else:
                group = QButtonGroup(q_frame)
                for opt_idx, opt in enumerate(q.options):
                    row = _OptionRow(
                        label=opt.label,
                        description=opt.description,
                        multi_select=False,
                        theme=theme,
                        parent=q_frame,
                    )
                    group.addButton(row.control)
                    if opt_idx == 0:
                        row.control.setChecked(True)
                    q_layout.addWidget(row)
                    self._option_rows.append(row)
                    entry["radios"].append(row.control)
                entry["group"] = group

        if q.allow_custom or not q.options:
            custom = QLineEdit(q_frame)
            custom.setObjectName("AgentQuestionCustomInput")
            custom.setPlaceholderText("Optional custom answer / note...")
            custom.setFixedHeight(26)
            q_layout.addWidget(custom)
            self._custom_edits.append(custom)
            entry["custom"] = custom

        self._widgets.append(entry)
        self._body_layout.addWidget(q_frame)

    def _build_footer_buttons(self) -> QHBoxLayout:
        btns = QHBoxLayout()
        btns.setContentsMargins(0, 2, 0, 0)
        btns.setSpacing(6)
        btns.addStretch(1)

        self.cancel_btn = QPushButton("Cancel", self)
        self.cancel_btn.setFixedHeight(26)
        self.cancel_btn.clicked.connect(self._on_cancel)
        btns.addWidget(self.cancel_btn)

        self.submit_btn = QPushButton("Submit Answer", self)
        self.submit_btn.setFixedHeight(26)
        self.submit_btn.clicked.connect(self._on_submit)
        btns.addWidget(self.submit_btn)
        return btns

    def _fit_scroll_height(self) -> None:
        vw = max(120, self._scroll.viewport().width())
        self._body.setFixedWidth(vw)
        self._body.adjustSize()
        wanted = self._body.sizeHint().height() + 4
        target = max(48, min(MAX_QUESTION_BODY_HEIGHT, wanted))
        self._scroll.setFixedHeight(target)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_scroll_height()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.setStyleSheet(
            f"QFrame#AgentQuestionCard {{ background: {theme.raised}; "
            f"border: 1px solid {theme.line}; border-radius: 8px; }}"
            "QScrollArea { background: transparent; border: none; }"
            "QWidget#AgentQuestionBody { background: transparent; }"
        )
        self._scroll.viewport().setStyleSheet("background: transparent;")
        self.title_lbl.setStyleSheet(
            f"font-weight: 700; font-size: 12px; color: {theme.cyan}; background: transparent;"
        )
        for lbl in self._q_labels:
            lbl.setStyleSheet(
                f"font-weight: 600; font-size: 11px; color: {theme.text}; background: transparent;"
            )
        for row in self._option_rows:
            row.set_theme(theme)
        for edit in self._custom_edits:
            edit.setStyleSheet(
                f"QLineEdit#AgentQuestionCustomInput {{ background: {theme.bg}; "
                f"color: {theme.text}; border: 1px solid {theme.line}; border-radius: 4px; "
                "padding: 0px 7px; min-height: 24px; max-height: 24px; font-size: 11px; }}"
                f"QLineEdit#AgentQuestionCustomInput:focus {{ border-color: {theme.cyan}; }}"
            )

    def collect_answers(self) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        for entry in self._widgets:
            key = entry["key"]
            custom_txt = entry["custom"].text().strip() if entry["custom"] is not None else ""
            if entry["multi"]:
                picked = [str(cb.property("opt_label")) for cb in entry["checks"] if cb.isChecked()]
                if custom_txt:
                    picked.append(custom_txt)
                answers[key] = picked
            elif entry["radios"]:
                chosen = next(
                    (str(rb.property("opt_label")) for rb in entry["radios"] if rb.isChecked()),
                    "",
                )
                answers[key] = custom_txt or chosen
            else:
                answers[key] = custom_txt
        return answers

    def _on_submit(self) -> None:
        self.submit_btn.setEnabled(False)
        self.cancel_btn.setEnabled(False)
        self.answered.emit(self.request.request_id, self.collect_answers())

    def _on_cancel(self) -> None:
        self.submit_btn.setEnabled(False)
        self.cancel_btn.setEnabled(False)
        self.cancelled.emit(self.request.request_id)
