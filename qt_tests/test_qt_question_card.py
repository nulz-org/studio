"""Offscreen PySide6 regression tests for QuestionCard wrapped text sizing and resizing."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from PySide6.QtWidgets import QFrame, QVBoxLayout, QWidget

from nulz import cli
from nulz.agent import (
    ChatQuestion,
    ChatQuestionOption,
    CodexEngine,
    QuestionRequest,
)
from nulz.qt_ui.agent import AGENT_DOCK_ID, QuestionCard, install_agent_plugin
from nulz.qt_ui.agent.question_card import MAX_QUESTION_BODY_HEIGHT
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.theme import DARK_THEME, THEMES, apply_theme, ensure_fusion_style
from qt_tests._qt_mcp_helpers import ensure_qt_app

if TYPE_CHECKING:
    from pathlib import Path

    from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = ensure_qt_app("pytest-qt-question-card")
    ensure_fusion_style()
    return app


def _pump(app: QApplication, rounds: int = 5) -> None:
    for _ in range(rounds):
        app.processEvents()


def _assert_card_unclipped(card: QuestionCard, context: str) -> None:
    labels = [("title_lbl", card.title_lbl)]
    for idx, q_lbl in enumerate(card._q_labels):
        labels.append((f"q_lbl[{idx}]", q_lbl))
    for idx, row in enumerate(card._option_rows):
        labels.append((f"opt[{idx}].title_lbl", row.title_lbl))
        if row.desc_lbl is not None:
            labels.append((f"opt[{idx}].desc_lbl", row.desc_lbl))

    for name, lbl in labels:
        width = lbl.width()
        height = lbl.height()
        required = lbl.heightForWidth(width)
        assert width > 0, f"{context}: {name} width must be positive, got {width}"
        assert height >= required, (
            f"{context}: {name} clipped vertically "
            f"(height={height} < heightForWidth({width})={required})"
        )

    body_w = card._body.width()
    body_required = card._body.heightForWidth(body_w)
    assert card._body.height() >= body_required, (
        f"{context}: body clipped "
        f"(height={card._body.height()} < heightForWidth({body_w})={body_required})"
    )
    assert card._scroll.height() <= MAX_QUESTION_BODY_HEIGHT
    assert card.title_lbl.geometry().bottom() < card._scroll.geometry().top(), (
        f"{context}: title overlaps scroll area"
    )
    assert card._scroll.geometry().bottom() < card.submit_btn.geometry().top(), (
        f"{context}: scroll area overlaps footer buttons"
    )
    assert card.submit_btn.geometry().bottom() <= card.height(), (
        f"{context}: footer buttons overflow card bottom"
    )

    last_item = card._body_layout.itemAt(card._body_layout.count() - 1)
    last_widget = last_item.widget() if last_item is not None else None
    if last_widget is not None:
        assert last_widget.geometry().bottom() <= card._body.height()


def _make_dock_host(parent_width: int = 280) -> tuple[QFrame, QVBoxLayout]:
    dock = QFrame()
    root = QVBoxLayout(dock)
    root.setContentsMargins(0, 0, 0, 0)
    root.setSpacing(0)
    root.addWidget(QWidget(dock), 1)

    cards_host = QWidget(dock)
    cards_layout = QVBoxLayout(cards_host)
    cards_layout.setContentsMargins(8, 2, 8, 4)
    cards_layout.setSpacing(6)
    root.addWidget(cards_host)

    dock.resize(parent_width, 640)
    return dock, cards_layout


def test_multiline_question_card_never_clips_wrapped_labels_across_widths(
    qt_app: QApplication,
) -> None:
    apply_theme(qt_app, "dark")
    dock, cards_layout = _make_dock_host(260)
    req = QuestionRequest(
        request_id="q-wrap-1",
        title=(
            "Confirm Ignition Timing & CAN Safety Pre-Check Before Applying Changes "
            "to Active Calibration Map"
        ),
        questions=(
            ChatQuestion(
                header="Safety Check",
                question=(
                    "Before sending active CAN frames to the ECU or adjusting base ignition "
                    "advance in the high-load knock zone (4500-6500 RPM, >1.8 g/rev), please "
                    "confirm whether the vehicle is stationary with ignition ON and battery "
                    "maintainer connected, and choose the desired step size."
                ),
                options=(
                    ChatQuestionOption(
                        label="Apply conservative -1.0 deg step on high-load knock cells only",
                        description=(
                            "Modifies only the 4 cells where knock sum exceeded threshold "
                            "during the third-gear pull, keeping cruise and idle untouched."
                        ),
                    ),
                    ChatQuestionOption(
                        label="Apply -2.0 deg across neighboring load/RPM band with smoothing",
                        description=(
                            "Retards the primary knock region and blends adjacent rows/columns "
                            "to avoid abrupt timing transitions during boost ramp-up."
                        ),
                    ),
                ),
                multi_select=False,
                allow_custom=True,
            ),
        ),
    )
    card = QuestionCard(req, theme=DARK_THEME, parent=dock)
    cards_layout.addWidget(card)
    try:
        dock.show()
        _pump(qt_app)

        # Narrow dock width: heavily wrapped question and option text, scrolling active.
        dock.resize(260, 640)
        _pump(qt_app)
        _assert_card_unclipped(card, "narrow_260")
        q_lbl = card._q_labels[0]
        assert q_lbl.heightForWidth(q_lbl.width()) > q_lbl.fontMetrics().height() * 4
        narrow_scroll_h = card._scroll.height()
        narrow_card_h = card.height()
        assert narrow_scroll_h == MAX_QUESTION_BODY_HEIGHT
        assert card._scroll.verticalScrollBar().maximum() > 0

        # Default dock width.
        dock.resize(340, 640)
        _pump(qt_app)
        _assert_card_unclipped(card, "default_340")

        # Wide dock width: content wraps into fewer lines, scroll shrinks and drops scrollbar.
        dock.resize(560, 640)
        _pump(qt_app)
        _assert_card_unclipped(card, "wide_560")
        wide_scroll_h = card._scroll.height()
        wide_card_h = card.height()
        assert wide_scroll_h < narrow_scroll_h
        assert wide_card_h < narrow_card_h
        assert card._scroll.verticalScrollBar().maximum() == 0

        # Narrowing back restores scroll height and preserves full wrapped heights.
        dock.resize(260, 640)
        _pump(qt_app)
        _assert_card_unclipped(card, "back_to_narrow_260")
        assert card._scroll.height() == narrow_scroll_h
        assert card._scroll.verticalScrollBar().maximum() > 0
    finally:
        dock.close()
        dock.deleteLater()
        _pump(qt_app)


def test_question_card_theme_switch_and_multi_question_scroll(
    qt_app: QApplication,
) -> None:
    dock, cards_layout = _make_dock_host(280)
    req = QuestionRequest(
        request_id="q-multi-1",
        title="Multi-step ECU verification & trace options",
        questions=(
            ChatQuestion(
                header="CAN Safety",
                question=(
                    "Line 1: Active CAN frames will be transmitted on PCAN_USBBUS1.\n"
                    "Line 2: Confirm ignition ON, engine OFF, battery voltage above 12.2V, "
                    "and no other scan tool active on the bus."
                ),
                options=(
                    ChatQuestionOption(
                        "Send single UDS ReadDataByIdentifier (0x22) probe",
                        "Read-only check; does not alter ECU calibration memory.",
                    ),
                    ChatQuestionOption(
                        "Keep passive listen-only capture mode",
                        "No frames transmitted on the CAN bus.",
                    ),
                ),
                multi_select=True,
                allow_custom=True,
            ),
            ChatQuestion(
                header="Logging",
                question="Record a paired raw .trc trace alongside the CSV telemetry capture?",
                options=(
                    ChatQuestionOption("Yes, record paired .trc"),
                    ChatQuestionOption("No raw trace"),
                ),
                multi_select=False,
                allow_custom=False,
            ),
        ),
    )
    card = QuestionCard(req, theme=DARK_THEME, parent=dock)
    cards_layout.addWidget(card)
    try:
        dock.show()
        _pump(qt_app)

        for theme_name in ("dark", "day", "dark"):
            theme = THEMES[theme_name]
            apply_theme(qt_app, theme_name)
            card.set_theme(theme)
            for width in (260, 480, 280):
                dock.resize(width, 640)
                _pump(qt_app)
                _assert_card_unclipped(card, f"theme={theme_name},w={width}")

        card._option_rows[0].control.setChecked(True)
        answers = card.collect_answers()
        assert answers["CAN Safety"] == ["Send single UDS ReadDataByIdentifier (0x22) probe"]
        assert answers["Logging"] == "Yes, record paired .trc"
    finally:
        apply_theme(qt_app, "dark")
        dock.close()
        dock.deleteLater()
        _pump(qt_app)


def test_question_card_inside_agent_chat_dock_resizes_cleanly(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        window.resize(1280, 760)
        window.show()
        _pump(qt_app)

        plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg",
            auto_start=False,
            write_runtime_file=False,
            engine_factory=lambda _name: CodexEngine(user_codex_home=tmp_path / "no_codex"),
        )
        plugin.toggle_chat_dock()
        _pump(qt_app)

        chat_dock = plugin.chat_dock
        chat_dock._cards_panel.show_question_card(
            {
                "request_id": "q-dock-resize-1",
                "title": "Confirm Calibration Change & CAN Pre-Flight Checks",
                "questions": [
                    {
                        "header": "Safety Check",
                        "question": (
                            "Before applying -1.5 deg ignition retard to the 4500-6500 RPM "
                            "high-load knock cells and sending active CAN diagnostic requests, "
                            "confirm ignition ON, engine OFF, and stable battery voltage."
                        ),
                        "options": [
                            {
                                "label": "Apply -1.5 deg on knock cells only",
                                "description": (
                                    "Targeted edit restricted to cells with knock events in pull 3."
                                ),
                            },
                            {
                                "label": "Apply -2.0 deg with neighbor blending",
                                "description": (
                                    "Conservative retard with smooth transition across load rows."
                                ),
                            },
                        ],
                        "multi_select": False,
                        "allow_custom": True,
                    }
                ],
            }
        )
        _pump(qt_app)

        card = chat_dock._active_question_card
        assert card is not None
        assert card.isVisible()
        # Tight vertical height (onboarding card still shown): scroll compresses cleanly without
        # overlapping footer buttons or clipping wrapped text.
        window.dock_host.set_dock_width(AGENT_DOCK_ID, 280)
        _pump(qt_app)
        _assert_card_unclipped(card, "agent_dock_tight_280")

        # Configured agent state (onboarding card hidden): resizing dock dynamically recalculates
        # card and scroll height cleanly.
        chat_dock.onboarding_card.hide()
        _pump(qt_app)
        observed_heights: dict[int, int] = {}
        observed_widths: dict[int, int] = {}
        for dock_w in (280, 340, 520, 280):
            window.dock_host.set_dock_width(AGENT_DOCK_ID, dock_w)
            _pump(qt_app)
            _assert_card_unclipped(card, f"agent_dock_w={dock_w}")
            observed_heights[dock_w] = card._scroll.height()
            observed_widths[dock_w] = chat_dock.width()

        assert observed_widths[520] > observed_widths[280] + 150
        assert observed_heights[520] < observed_heights[280]
    finally:
        window.close()
        window.deleteLater()
        _pump(qt_app)


def test_long_question_with_short_options_never_clips_q_label(
    qt_app: QApplication,
) -> None:
    apply_theme(qt_app, "dark")
    cases = (
        QuestionRequest(
            request_id="q-short-opts",
            title="Confirm CAN Check",
            questions=(
                ChatQuestion(
                    header="Safety Check",
                    question=(
                        "Before sending active CAN frames to the ECU or adjusting base ignition "
                        "advance in the high-load knock zone (4500-6500 RPM, >1.8 g/rev), please "
                        "confirm whether the vehicle is stationary with ignition ON and battery "
                        "maintainer connected."
                    ),
                    options=(ChatQuestionOption("Yes"), ChatQuestionOption("No")),
                    allow_custom=False,
                ),
            ),
        ),
        QuestionRequest(
            request_id="q-100w-scroll",
            title="Detailed Calibration Confirmation",
            questions=(
                ChatQuestion(
                    header="Review",
                    question=" ".join(f"calibration_step_{idx}" for idx in range(90)),
                    options=(ChatQuestionOption("Yes"), ChatQuestionOption("No")),
                    allow_custom=False,
                ),
            ),
        ),
        QuestionRequest(
            request_id="q-custom-only",
            title="Provide Diagnostic Context",
            questions=(
                ChatQuestion(
                    header="Context",
                    question=" ".join(f"parameter_detail_{idx}" for idx in range(55)),
                    options=(),
                    allow_custom=True,
                ),
            ),
        ),
    )

    for req in cases:
        dock, cards_layout = _make_dock_host(260)
        card = QuestionCard(req, theme=DARK_THEME, parent=dock)
        cards_layout.addWidget(card)
        try:
            dock.show()
            _pump(qt_app)
            for width in (260, 300, 340, 380, 420, 540, 260):
                dock.resize(width, 640)
                _pump(qt_app)
                _assert_card_unclipped(card, f"{req.request_id}@w={width}")
        finally:
            dock.close()
            dock.deleteLater()
            _pump(qt_app)


def test_question_card_under_tight_dock_height_and_stacked_cards_never_overlaps_footer(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings_tight.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        window.resize(1280, 620)
        window.show()
        _pump(qt_app)

        plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg_tight",
            auto_start=False,
            write_runtime_file=False,
            engine_factory=lambda _name: CodexEngine(user_codex_home=tmp_path / "no_codex"),
        )
        plugin.toggle_chat_dock()
        _pump(qt_app)

        chat_dock = plugin.chat_dock
        chat_dock._cards_panel.show_question_card(
            {
                "request_id": "q-tight-1",
                "title": "Confirm ECU Safety Pre-Check Before CAN TX",
                "questions": [
                    {
                        "header": "Safety Check",
                        "question": (
                            "Confirm ignition ON, engine OFF, and stable battery voltage "
                            "before sending active diagnostic requests."
                        ),
                        "options": [
                            {"label": "Yes", "description": ""},
                            {"label": "No", "description": ""},
                        ],
                        "multi_select": False,
                        "allow_custom": False,
                    }
                ],
            }
        )
        _pump(qt_app)

        card = chat_dock._active_question_card
        assert card is not None

        # Constrained window height with onboarding card visible.
        window.dock_host.set_dock_width(AGENT_DOCK_ID, 280)
        for win_h in (620, 600):
            window.resize(1280, win_h)
            _pump(qt_app)
            _assert_card_unclipped(card, f"tight_onboarding_h={win_h}")

        # Simultaneously stacked ToolPermissionCard + QuestionCard at compact window heights.
        chat_dock.onboarding_card.hide()
        chat_dock._cards_panel.show_permission_card(
            {
                "request_id": "perm-tight-1",
                "is_mcp": True,
                "server_name": "ecu-mcp",
                "tool_name": "send_can_frames",
                "display_label": "ecu-mcp.send_can_frames",
                "arguments_preview": '{"tx_id": "0x7E0", "data": "02 22 F1 90"}',
            }
        )
        for win_h in (640, 620, 600):
            window.resize(1280, win_h)
            _pump(qt_app)
            _assert_card_unclipped(card, f"stacked_perm_h={win_h}")
    finally:
        window.close()
        window.deleteLater()
        _pump(qt_app)
