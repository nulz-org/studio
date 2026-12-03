"""Inline interactive QuestionCard rendered inside AgentChatDock for ask_user_question."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.agent.types import QuestionRequest
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens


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
        self._widgets: list[dict[str, Any]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(8)

        title = QLabel(request.title or "Agent Question", self)
        title.setStyleSheet(f"font-weight: 700; font-size: 12px; color: {theme.cyan};")
        root.addWidget(title)

        for idx, q in enumerate(request.questions):
            q_frame = QFrame(self)
            q_layout = QVBoxLayout(q_frame)
            q_layout.setContentsMargins(0, 2, 0, 2)
            q_layout.setSpacing(4)

            hdr = f"{q.header}: {q.question}" if q.header else q.question
            q_lbl = QLabel(hdr, q_frame)
            q_lbl.setWordWrap(True)
            q_lbl.setStyleSheet("font-weight: 600;")
            q_layout.addWidget(q_lbl)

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
                        txt = f"{opt.label} - {opt.description}" if opt.description else opt.label
                        cb = QCheckBox(txt, q_frame)
                        cb.setProperty("opt_label", opt.label)
                        q_layout.addWidget(cb)
                        entry["checks"].append(cb)
                else:
                    group = QButtonGroup(q_frame)
                    for opt_idx, opt in enumerate(q.options):
                        txt = f"{opt.label} - {opt.description}" if opt.description else opt.label
                        rb = QRadioButton(txt, q_frame)
                        rb.setProperty("opt_label", opt.label)
                        if opt_idx == 0:
                            rb.setChecked(True)
                        group.addButton(rb)
                        q_layout.addWidget(rb)
                        entry["radios"].append(rb)
                    entry["group"] = group

            if q.allow_custom or not q.options:
                custom = QLineEdit(q_frame)
                custom.setPlaceholderText("Optional custom answer / note...")
                q_layout.addWidget(custom)
                entry["custom"] = custom

            self._widgets.append(entry)
            root.addWidget(q_frame)

        btns = QHBoxLayout()
        btns.setSpacing(6)
        btns.addStretch(1)

        self.cancel_btn = QPushButton("Cancel", self)
        self.cancel_btn.clicked.connect(self._on_cancel)
        btns.addWidget(self.cancel_btn)

        self.submit_btn = QPushButton("Submit Answer", self)
        self.submit_btn.clicked.connect(self._on_submit)
        btns.addWidget(self.submit_btn)
        root.addLayout(btns)

        self.set_theme(theme)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.setStyleSheet(
            f"#AgentQuestionCard {{ background: {theme.raised}; "
            f"border: 1px solid {theme.cyan}; border-radius: 5px; }}"
        )

    def collect_answers(self) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        for entry in self._widgets:
            key = entry["key"]
            custom_txt = (
                entry["custom"].text().strip()
                if entry["custom"] is not None
                else ""
            )
            if entry["multi"]:
                picked = [
                    str(cb.property("opt_label"))
                    for cb in entry["checks"]
                    if cb.isChecked()
                ]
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
