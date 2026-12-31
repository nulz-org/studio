"""Inline interactive QuestionCard rendered inside AgentChatDock for ask_user_question."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QRadioButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.agent._card_layout import (
    AdaptiveActionLayout,
    BoundedFitScrollArea,
    CardRootLayout,
    ElidedPushButton,
    configure_wrapped_label,
    fit_scroll_body,
    soft_break_long_tokens,
)
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from PySide6.QtGui import QMouseEvent, QResizeEvent, QShowEvent

    from nulz.agent.types import ChatQuestion, QuestionRequest

MAX_QUESTION_BODY_HEIGHT = 260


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
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        row = QHBoxLayout(self)
        row.setContentsMargins(6, 5, 6, 5)
        row.setSpacing(8)

        if multi_select:
            self.control: QRadioButton | QCheckBox = QCheckBox("", self)
        else:
            self.control = QRadioButton("", self)
        self.control.setProperty("opt_label", label)
        ctrl_sz = scaled_px(18)
        self.control.setFixedSize(ctrl_sz, ctrl_sz)
        self.control.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.control.toggled.connect(self._on_toggled)
        row.addWidget(self.control, 0, Qt.AlignmentFlag.AlignTop)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        self.title_lbl = configure_wrapped_label(QLabel(soft_break_long_tokens(label), self))
        text_col.addWidget(self.title_lbl)

        self.desc_lbl: QLabel | None = None
        if description:
            self.desc_lbl = configure_wrapped_label(
                QLabel(soft_break_long_tokens(description), self)
            )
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
        ctrl_sz = scaled_px(18)
        self.control.setFixedSize(ctrl_sz, ctrl_sz)
        self.title_lbl.setStyleSheet(
            f"font-size: {scaled_px(11)}px; font-weight: 600; color: {theme.text}; "
            "background: transparent;"
        )
        if self.desc_lbl is not None:
            self.desc_lbl.setStyleSheet(
                f"font-size: {scaled_px(10)}px; color: {theme.muted}; background: transparent;"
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
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._fitting = False
        self._widgets: list[dict[str, Any]] = []
        self._option_rows: list[_OptionRow] = []
        self._q_labels: list[QLabel] = []
        self._custom_edits: list[QLineEdit] = []

        root = CardRootLayout(self)
        root.setContentsMargins(10, 8, 10, 10)
        root.setSpacing(8)

        self.title_lbl = configure_wrapped_label(
            QLabel(soft_break_long_tokens(request.title or "Agent Question"), self)
        )
        root.add_widget(self.title_lbl)

        self._scroll = BoundedFitScrollArea(
            max_body_height=MAX_QUESTION_BODY_HEIGHT,
            min_target_height=48,
            min_readable_height=48,
            parent=self,
        )
        self._scroll.viewport_resized.connect(self._fit_scroll_height)

        self._body = QWidget(self._scroll)
        self._body.setObjectName("AgentQuestionBody")
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(0, 0, 2, 2)
        self._body_layout.setSpacing(10)

        for idx, q in enumerate(request.questions):
            self._add_question_block(idx, q, theme)

        self._scroll.setWidget(self._body)
        root.add_widget(self._scroll, 1)

        self._buttons_layout = self._build_footer_buttons()
        root.add_layout(self._buttons_layout)
        set_ui_ids(
            (
                (self, "agent.card.question"),
                (self.cancel_btn, "agent.card.question.cancel_btn"),
                (self.submit_btn, "agent.card.question.submit_btn"),
            )
        )

        self.set_theme(theme)
        QTimer.singleShot(0, self, self._fit_scroll_height)

    def _add_question_block(self, idx: int, q: ChatQuestion, theme: ThemeTokens) -> None:
        q_frame = QFrame(self._body)
        q_frame.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        q_layout = QVBoxLayout(q_frame)
        q_layout.setContentsMargins(0, 0, 0, 0)
        q_layout.setSpacing(4)

        hdr = f"{q.header}: {q.question}" if q.header else q.question
        q_lbl = configure_wrapped_label(QLabel(soft_break_long_tokens(hdr), q_frame))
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
            custom.setMinimumHeight(scaled_px(26))
            q_layout.addWidget(custom)
            self._custom_edits.append(custom)
            entry["custom"] = custom

        self._widgets.append(entry)
        self._body_layout.addWidget(q_frame)

    def _build_footer_buttons(self) -> AdaptiveActionLayout:
        btns = AdaptiveActionLayout(spacing=6)
        btns.setContentsMargins(0, 2, 0, 0)

        self.cancel_btn = ElidedPushButton("Cancel", self)
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.clicked.connect(self._on_cancel)
        btns.addWidget(self.cancel_btn)

        self.submit_btn = ElidedPushButton("Submit Answer", self)
        self.submit_btn.setProperty("accent", "true")
        self.submit_btn.setAutoDefault(False)
        self.submit_btn.clicked.connect(self._on_submit)
        btns.addWidget(self.submit_btn)
        return btns

    def _fit_scroll_height(self) -> None:
        if self._fitting:
            return
        self._fitting = True
        try:
            fit_scroll_body(self._scroll, self._body, self._body_layout)
            self._buttons_layout.invalidate()
            self.updateGeometry()
        finally:
            self._fitting = False

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._fit_scroll_height()
        QTimer.singleShot(0, self, self._fit_scroll_height)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_scroll_height()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._fit_scroll_height()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.setStyleSheet(
            f"QFrame#AgentQuestionCard {{ background: {theme.raised}; "
            f"border: 1px solid {theme.line}; border-radius: 8px; }}"
            "QScrollArea { background: transparent; border: none; }"
            "QWidget#AgentQuestionBody { background: transparent; }"
        )
        self.title_lbl.setStyleSheet(
            f"font-weight: 700; font-size: {scaled_px(12)}px; color: {theme.cyan}; "
            "background: transparent;"
        )
        for lbl in self._q_labels:
            lbl.setStyleSheet(
                f"font-weight: 600; font-size: {scaled_px(11)}px; color: {theme.text}; "
                "background: transparent;"
            )
        for row in self._option_rows:
            row.set_theme(theme)
        edit_min_h = scaled_px(24)
        edit_widget_min_h = scaled_px(26)
        for edit in self._custom_edits:
            edit.setMinimumHeight(edit_widget_min_h)
            edit.setStyleSheet(
                f"QLineEdit#AgentQuestionCustomInput {{ background: {theme.bg}; "
                f"color: {theme.text}; border: 1px solid {theme.line}; border-radius: 4px; "
                f"padding: 0px {scaled_px(7)}px; min-height: {edit_min_h}px; "
                f"font-size: {scaled_px(11)}px; }}"
                f"QLineEdit#AgentQuestionCustomInput:focus {{ border-color: {theme.cyan}; }}"
            )
        self._fit_scroll_height()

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
