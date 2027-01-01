"""Offscreen PySide6 regression tests for inline agent confirmation and question cards."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from nulz import cli
from nulz.agent import ChatQuestion, ChatQuestionOption, CodexEngine, QuestionRequest
from nulz.mcp.bridge import CanTxConfirmationRequest, CanTxFrameSpec
from nulz.qt_ui.agent import AGENT_DOCK_ID, CanTxConfirmCard, QuestionCard, install_agent_plugin
from nulz.qt_ui.agent.can_confirm_card import MAX_CAN_TX_BODY_HEIGHT
from nulz.qt_ui.agent.question_card import MAX_QUESTION_BODY_HEIGHT
from nulz.qt_ui.agent.tool_permission_card import MAX_PERMISSION_BODY_HEIGHT
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.theme import DARK_THEME, apply_theme, ensure_fusion_style
from qt_tests._qt_mcp_helpers import ensure_qt_app

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

    from nulz.qt_ui.agent._card_layout import WrappedTextBlock


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = ensure_qt_app("pytest-qt-agent-inline-cards")
    ensure_fusion_style()
    return app


def _pump(app: QApplication, rounds: int = 8) -> None:
    for _ in range(rounds):
        app.processEvents()


def _assert_buttons_unclipped(
    card: QWidget,
    buttons: Sequence[tuple[str, QPushButton]],
    context: str,
) -> None:
    geos: list[tuple[str, QRect]] = []
    for name, btn in buttons:
        sh = btn.sizeHint()
        text_w = btn.fontMetrics().horizontalAdvance(btn.text())
        geo = btn.geometry()
        assert btn.width() >= sh.width(), (
            f"{context}: {name} width clipped ({btn.width()} < sizeHint {sh.width()})"
        )
        assert btn.width() >= text_w + 8, (
            f"{context}: {name} label {btn.text()!r} truncated "
            f"(width={btn.width()}, text_w={text_w})"
        )
        assert btn.height() >= sh.height(), (
            f"{context}: {name} height clipped ({btn.height()} < sizeHint {sh.height()})"
        )
        assert geo.left() >= 0 and geo.right() <= card.width(), (
            f"{context}: {name} overflows card horizontally (geo={geo}, card_w={card.width()})"
        )
        assert geo.top() >= 0 and geo.bottom() <= card.height(), (
            f"{context}: {name} overflows card vertically (geo={geo}, card_h={card.height()})"
        )
        geos.append((name, geo))

    for i in range(len(geos)):
        name_a, geo_a = geos[i]
        for j in range(i + 1, len(geos)):
            name_b, geo_b = geos[j]
            assert not geo_a.intersects(geo_b), (
                f"{context}: buttons {name_a} and {name_b} overlap ({geo_a} vs {geo_b})"
            )


def _assert_text_unclipped(widget: QLabel | WrappedTextBlock | None, name: str, ctx: str) -> None:
    if widget is None:
        return
    width = widget.width()
    height = widget.height()
    required = widget.heightForWidth(width)
    assert width > 0, f"{ctx}: {name} width must be positive, got {width}"
    assert widget.sizePolicy().hasHeightForWidth(), (
        f"{ctx}: {name} lost height-for-width size policy"
    )
    assert height >= required, (
        f"{ctx}: {name} clipped vertically (height={height} < heightForWidth({width})={required})"
    )


def _make_window_with_chat_dock(
    qt_app: QApplication, tmp_path: Path, *, name: str, height: int = 720
):
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / f"{name}.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    window.resize(1280, height)
    window.show()
    _pump(qt_app)
    plugin = install_agent_plugin(
        window,
        config_dir=tmp_path / f"{name}_cfg",
        auto_start=False,
        write_runtime_file=False,
        engine_factory=lambda _engine: CodexEngine(user_codex_home=tmp_path / f"{name}_no_codex"),
    )
    plugin.toggle_chat_dock()
    plugin.chat_dock.onboarding_card.hide()
    _pump(qt_app)
    return window, plugin


def _long_can_tx_request() -> CanTxConfirmationRequest:
    frames = tuple(
        CanTxFrameSpec(0x7E0, bytes.fromhex(f"03 22 F1 {idx:02X} 00 00 00 00")) for idx in range(10)
    )
    rationale = (
        "Paragraph 1: Read ECU identification, software calibration version, and active "
        "diagnostic trouble codes over standard ISO-TP CAN transport.\n\n"
        "Paragraph 2: Confirm the vehicle is stationary with ignition ON and battery "
        "maintainer connected before transmitting active frames.\n\n"
        "Paragraph 3: Verify expected response arbitration ID 0x7E8 and keep bus traffic "
        "isolated from other scan tools during the session."
    )
    return CanTxConfirmationRequest(
        kind="send_frames",
        action="send_can_frames",
        rationale=rationale,
        interface="PCAN_USBBUS1",
        bitrate=500_000,
        ack_mode=True,
        frames=frames,
        tx_ids=(0x7E0,),
        dangerous_sids=((0x7E0, 0x2E, "WriteDataByIdentifier"),),
        allow_session_grant=True,
    )


def test_can_tx_confirm_card_adaptive_buttons_and_bounded_scroll_across_scales(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    window, plugin = _make_window_with_chat_dock(qt_app, tmp_path, name="can_tx")
    dock = plugin.chat_dock
    try:
        dock._cards_panel.show_can_tx_confirm(_long_can_tx_request(), lambda _d: None, notify=False)
        for theme_name in ("dark", "day"):
            for scale in (1.0, 1.25, 1.5):
                tokens = apply_theme(qt_app, theme_name, ui_scale=scale)
                dock.set_theme(tokens)
                for dock_w in (300, 380, 520):
                    window.dock_host.set_dock_width(AGENT_DOCK_ID, dock_w)
                    _pump(qt_app)
                    card = dock._active_can_tx_card
                    assert card is not None
                    ctx = f"CanTx theme={theme_name} scale={scale} dock_w={dock_w}"

                    assert dock._inline_card_host.verticalScrollBar().maximum() == 0, (
                        f"{ctx}: single card should not activate outer host scrollbar"
                    )
                    buttons = (
                        ("deny", card.deny_btn),
                        ("approve_once", card.approve_once_btn),
                        ("approve_session", card.approve_session_btn),
                    )
                    _assert_buttons_unclipped(card, buttons, ctx)

                    assert card.deny_btn.styleSheet() == ""
                    assert card.approve_once_btn.styleSheet() == ""
                    assert card.approve_session_btn.styleSheet() == ""
                    # Unified full-width paired grid: Deny + Approve Once on row 1,
                    # Allow TX IDs (Session) full-width flush below on row 2.
                    assert (
                        card.approve_session_btn.geometry().top()
                        > card.approve_once_btn.geometry().bottom()
                    ), f"{ctx}: expected full-width session grant on row 2"
                    assert card.approve_once_btn.geometry().left() > (
                        card.deny_btn.geometry().right()
                    )
                    assert (
                        abs(
                            card.deny_btn.geometry().center().y()
                            - card.approve_once_btn.geometry().center().y()
                        )
                        <= 1
                    )
                    assert card.approve_session_btn.geometry().left() == (
                        card.deny_btn.geometry().left()
                    )
                    assert card.approve_session_btn.geometry().right() == (
                        card.approve_once_btn.geometry().right()
                    )

                    for name, lbl in (
                        ("header", card._header_label),
                        ("meta", card._meta_label),
                        ("warning", card.warning_label),
                        ("rationale", card._rationale_label),
                        ("frames", card._frames_label),
                    ):
                        _assert_text_unclipped(lbl, name, ctx)

                    assert card._scroll.height() <= MAX_CAN_TX_BODY_HEIGHT
                    assert card._scroll.verticalScrollBar().maximum() > 0, (
                        f"{ctx}: long rationale + frames must scroll inside bounded body"
                    )
                    assert card._meta_label.geometry().bottom() < card._scroll.geometry().top()
                    min_btn_top = min(b.geometry().top() for _, b in buttons)
                    assert card._scroll.geometry().bottom() < min_btn_top

        # Short single-line rationale with no frames stays compact with no scrollbar.
        apply_theme(qt_app, "dark", ui_scale=1.0)
        dock.set_theme(DARK_THEME)
        short_req = CanTxConfirmationRequest(
            kind="control_connection",
            action="enable_active_ack",
            rationale="Switch adapter to active ACK mode.",
            interface="PCAN_USBBUS1",
            bitrate=500_000,
            ack_mode=True,
            frames=(),
            tx_ids=(),
            dangerous_sids=(),
            allow_session_grant=False,
        )
        dock._cards_panel.show_can_tx_confirm(short_req, lambda _d: None, notify=False)
        window.dock_host.set_dock_width(AGENT_DOCK_ID, 300)
        _pump(qt_app)
        short_card = dock._active_can_tx_card
        assert short_card is not None
        assert short_card._scroll.verticalScrollBar().maximum() == 0
        _assert_text_unclipped(short_card._rationale_label, "short_rationale", "CanTx short")

        # Ultra-narrow fallback stacks all 3 buttons vertically without overlap.
        apply_theme(qt_app, "dark", ui_scale=1.5)
        narrow_card = CanTxConfirmCard(short_req, theme=DARK_THEME)
        try:
            narrow_card.set_theme(DARK_THEME)
            narrow_card.show()
            h = narrow_card.heightForWidth(220)
            narrow_card.resize(220, max(h, narrow_card.sizeHint().height()))
            _pump(qt_app)
            assert (
                narrow_card.approve_once_btn.geometry().top()
                > narrow_card.deny_btn.geometry().bottom()
            )
            assert (
                narrow_card.approve_session_btn.geometry().top()
                > narrow_card.approve_once_btn.geometry().bottom()
            )
        finally:
            narrow_card.close()
            narrow_card.deleteLater()
    finally:
        apply_theme(qt_app, "dark", ui_scale=1.0)
        window.close()
        window.deleteLater()
        _pump(qt_app)


def test_tool_permission_card_adaptive_buttons_and_body_scroll_across_scales(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    window, plugin = _make_window_with_chat_dock(qt_app, tmp_path, name="tool_perm")
    dock = plugin.chat_dock
    payloads = (
        {
            "request_id": "perm-mcp-1",
            "is_mcp": True,
            "server_name": "engine-calibration-kb",
            "tool_name": "engine_calibration_kb_diagnose_symptom",
            "display_label": "engine-calibration-kb/engine_calibration_kb_diagnose_symptom",
            "arguments_preview": (
                '{"symptom": "knock retard under high load 4500-6500 RPM with lean AFR '
                'spikes on bank 1 and bank 2 during 3rd-gear WOT pull", '
                '"extra": "inspect_ignition_timing_and_fuel_trims_across_load_axis"}'
            ),
        },
        {
            "request_id": "perm-cli-1",
            "is_mcp": False,
            "server_name": "",
            "tool_name": "run_calibration_audit",
            "display_label": "run_calibration_audit",
            "arguments_preview": '{"target": "high_load_spark_map", "strict": true}',
        },
    )
    try:
        for payload in payloads:
            dock._cards_panel.show_permission_card(payload, notify=False)
            for theme_name in ("dark", "day"):
                for scale in (1.0, 1.25, 1.5):
                    tokens = apply_theme(qt_app, theme_name, ui_scale=scale)
                    dock.set_theme(tokens)
                    heights_by_w: dict[int, int] = {}
                    for dock_w in (300, 380, 520):
                        window.dock_host.set_dock_width(AGENT_DOCK_ID, dock_w)
                        _pump(qt_app)
                        card = dock._active_permission_card
                        assert card is not None
                        ctx = (
                            f"Perm {payload['request_id']} theme={theme_name} "
                            f"scale={scale} dock_w={dock_w}"
                        )
                        assert dock._inline_card_host.verticalScrollBar().maximum() == 0, (
                            f"{ctx}: single card should not activate outer host scrollbar"
                        )
                        buttons = (
                            ("deny", card.deny_btn),
                            ("allow_once", card.allow_once_btn),
                            ("allow_scope", card.allow_scope_btn),
                            ("allow_all", card.allow_all_btn),
                        )
                        assert card.deny_btn.property("danger") == "true"
                        assert card.allow_once_btn.property("accent") == "true"
                        for _, btn in buttons:
                            assert btn.styleSheet() == ""
                        _assert_buttons_unclipped(card, buttons, ctx)
                        if dock_w == 300:
                            # Session grant buttons stack onto separate rows at minimum dock width.
                            assert (
                                card.allow_all_btn.geometry().top()
                                > card.allow_scope_btn.geometry().bottom()
                            ), f"{ctx}: expected stacked session buttons at narrow dock width"

                        _assert_text_unclipped(card.header_label, "header_label", ctx)
                        _assert_text_unclipped(card.tool_label, "tool_label", ctx)
                        _assert_text_unclipped(card.args_label, "args_label", ctx)
                        assert card.tool_label.verticalScrollBar().maximum() == 0
                        assert card._scroll.height() <= MAX_PERMISSION_BODY_HEIGHT
                        min_btn_top = min(b.geometry().top() for _, b in buttons)
                        assert card._scroll.geometry().bottom() < min_btn_top
                        heights_by_w[dock_w] = card.height()

                    # Widening from 300px to 520px must allow the card to shrink cleanly.
                    assert heights_by_w[520] <= heights_by_w[300]
    finally:
        apply_theme(qt_app, "dark", ui_scale=1.0)
        window.close()
        window.deleteLater()
        _pump(qt_app)


def test_question_card_scales_100_to_150_and_wraps_descriptions_without_clipping(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    window, plugin = _make_window_with_chat_dock(qt_app, tmp_path, name="question_scales")
    dock = plugin.chat_dock
    try:
        dock._cards_panel.show_question_card(
            {
                "request_id": "q-scale-1",
                "title": "Confirm Calibration Strategy for High-Load Knock Region",
                "questions": [
                    {
                        "header": "Target Strategy",
                        "question": (
                            "Paragraph 1: Select how to address knock events recorded during "
                            "the 3rd-gear WOT pull.\n\n"
                            "Paragraph 2: Confirm stationary ignition ON and battery maintainer."
                        ),
                        "options": [
                            {
                                "label": "Apply conservative timing retard (-1.5 deg)",
                                "description": (
                                    "Reduces base ignition timing across 4500-6500 RPM at loads "
                                    ">1.8 g/rev while preserving cruise efficiency.\n\n"
                                    "Recommended when fuel octane is uncertain or IAT is high."
                                ),
                            },
                            {
                                "label": "Capture additional diagnostic log first",
                                "description": (
                                    "Keep current ROM unchanged and log individual cylinder "
                                    "knock counts and wideband AFR on both banks."
                                ),
                            },
                        ],
                        "multi_select": False,
                        "allow_custom": True,
                    }
                ],
            },
            notify=False,
        )
        for theme_name in ("dark", "day"):
            for scale in (1.0, 1.25, 1.5):
                tokens = apply_theme(qt_app, theme_name, ui_scale=scale)
                dock.set_theme(tokens)
                for dock_w in (300, 380, 520):
                    window.dock_host.set_dock_width(AGENT_DOCK_ID, dock_w)
                    _pump(qt_app)
                    card = dock._active_question_card
                    assert card is not None
                    ctx = f"Question theme={theme_name} scale={scale} dock_w={dock_w}"

                    assert dock._inline_card_host.verticalScrollBar().maximum() == 0, (
                        f"{ctx}: single QuestionCard should not activate outer host scrollbar"
                    )
                    assert card.submit_btn.property("accent") == "true"
                    assert card.cancel_btn.styleSheet() == ""
                    assert card.submit_btn.styleSheet() == ""
                    buttons = (("cancel", card.cancel_btn), ("submit", card.submit_btn))
                    _assert_buttons_unclipped(card, buttons, ctx)
                    _assert_text_unclipped(card.title_lbl, "title_lbl", ctx)
                    for idx, q_lbl in enumerate(card._q_labels):
                        _assert_text_unclipped(q_lbl, f"q_lbl[{idx}]", ctx)
                    for idx, row in enumerate(card._option_rows):
                        _assert_text_unclipped(row.title_lbl, f"opt[{idx}].title", ctx)
                        _assert_text_unclipped(row.desc_lbl, f"opt[{idx}].desc", ctx)
                    for idx, edit in enumerate(card._custom_edits):
                        assert edit.height() >= edit.sizeHint().height(), (
                            f"{ctx}: custom edit[{idx}] clipped vertically"
                        )
                    assert card._scroll.height() <= MAX_QUESTION_BODY_HEIGHT
                    assert card.title_lbl.geometry().bottom() < card._scroll.geometry().top()
                    min_btn_top = min(b.geometry().top() for _, b in buttons)
                    assert card._scroll.geometry().bottom() < min_btn_top

        # Ultra-narrow QuestionCard at 150% scale stacks Cancel/Submit without clipping.
        apply_theme(qt_app, "dark", ui_scale=1.5)
        narrow_q = QuestionCard(
            QuestionRequest(
                request_id="q-narrow-150",
                title="Confirm action",
                questions=(
                    ChatQuestion(
                        header="Mode",
                        question="Choose mode",
                        options=(ChatQuestionOption("A"), ChatQuestionOption("B")),
                    ),
                ),
            ),
            theme=DARK_THEME,
        )
        try:
            narrow_q.show()
            h = narrow_q.heightForWidth(220)
            narrow_q.resize(220, max(h, narrow_q.sizeHint().height()))
            _pump(qt_app)
            _assert_buttons_unclipped(
                narrow_q,
                (("cancel", narrow_q.cancel_btn), ("submit", narrow_q.submit_btn)),
                "Question narrow 220px @150%",
            )
            assert narrow_q.submit_btn.geometry().top() > narrow_q.cancel_btn.geometry().bottom()
        finally:
            narrow_q.close()
            narrow_q.deleteLater()
    finally:
        apply_theme(qt_app, "dark", ui_scale=1.0)
        window.close()
        window.deleteLater()
        _pump(qt_app)


def test_stacked_inline_cards_scroll_host_without_crushing_cards(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    window, plugin = _make_window_with_chat_dock(qt_app, tmp_path, name="stacked", height=640)
    dock = plugin.chat_dock
    try:
        dock._cards_panel.show_question_card(
            {
                "request_id": "q-stack",
                "title": "Confirm ECU Safety Pre-Check",
                "questions": [
                    {
                        "header": "Safety",
                        "question": "Confirm stationary ignition ON before active probe.",
                        "options": [
                            {"label": "Confirmed", "description": "Vehicle stationary."},
                            {"label": "Cancel", "description": "Stay listen-only."},
                        ],
                    }
                ],
            },
            notify=False,
        )
        dock._cards_panel.show_can_tx_confirm(_long_can_tx_request(), lambda _d: None, notify=False)
        dock._cards_panel.show_permission_card(
            {
                "request_id": "p-stack",
                "is_mcp": True,
                "server_name": "engine-calibration-kb",
                "tool_name": "diagnose_symptom",
                "display_label": "engine-calibration-kb/diagnose_symptom",
                "arguments_preview": '{"symptom": "knock retard under high load"}',
            },
            notify=False,
        )

        for scale in (1.0, 1.5):
            tokens = apply_theme(qt_app, "dark", ui_scale=scale)
            dock.set_theme(tokens)
            window.dock_host.set_dock_width(AGENT_DOCK_ID, 300)
            _pump(qt_app)
            qc = dock._active_question_card
            cc = dock._active_can_tx_card
            pc = dock._active_permission_card
            assert qc is not None and cc is not None and pc is not None
            assert dock._inline_card_host.verticalScrollBar().maximum() > 0, (
                f"stacked scale={scale}: expected host scroll when 3 cards exceed dock height"
            )
            assert qc._scroll.height() >= 48
            assert cc._scroll.height() >= 48
            assert pc._scroll.height() >= 40
            _assert_buttons_unclipped(
                cc,
                (
                    ("deny", cc.deny_btn),
                    ("once", cc.approve_once_btn),
                    ("session", cc.approve_session_btn),
                ),
                f"stacked CanTx s={scale}",
            )
            _assert_buttons_unclipped(
                pc,
                (
                    ("deny", pc.deny_btn),
                    ("once", pc.allow_once_btn),
                    ("scope", pc.allow_scope_btn),
                    ("all", pc.allow_all_btn),
                ),
                f"stacked Perm s={scale}",
            )
            _assert_buttons_unclipped(
                qc,
                (("cancel", qc.cancel_btn), ("submit", qc.submit_btn)),
                f"stacked Question s={scale}",
            )

        # Clearing back to a single card removes outer host scrollbar when dock fits readable floor.
        dock._cards_panel.clear_question_card(advance_queue=False)
        dock._cards_panel.clear_permission_card(advance_queue=False)
        _pump(qt_app)
        assert dock._active_can_tx_card is not None
        assert dock._active_can_tx_card._scroll.height() >= 48

        # At 150% scale in standard 720px height or at 100% in 640px height, outer scroll vanishes.
        window.resize(1280, 720)
        _pump(qt_app)
        assert dock._inline_card_host.verticalScrollBar().maximum() == 0

        window.resize(1280, 640)
        tokens = apply_theme(qt_app, "dark", ui_scale=1.0)
        dock.set_theme(tokens)
        _pump(qt_app)
        assert dock._inline_card_host.verticalScrollBar().maximum() == 0
    finally:
        apply_theme(qt_app, "dark", ui_scale=1.0)
        window.close()
        window.deleteLater()
        _pump(qt_app)


def test_asymmetric_stacked_cards_do_not_crush_short_card_body(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    """Compressing a tall + short card stack must trim only reducible body height."""
    window, plugin = _make_window_with_chat_dock(qt_app, tmp_path, name="asym_stack", height=690)
    dock = plugin.chat_dock
    try:
        dock._cards_panel.show_question_card(
            {
                "request_id": "q-asym",
                "title": "Confirm Calibration Strategy for High-Load Knock Region",
                "questions": [
                    {
                        "header": "Target Strategy",
                        "question": (
                            "Paragraph 1: Select how to address knock events recorded during "
                            "the 3rd-gear WOT pull.\n\n"
                            "Paragraph 2: Confirm stationary ignition ON and battery maintainer."
                        ),
                        "options": [
                            {
                                "label": "Apply conservative timing retard (-1.5 deg)",
                                "description": (
                                    "Reduces base ignition timing across 4500-6500 RPM at loads "
                                    ">1.8 g/rev while preserving cruise efficiency."
                                ),
                            },
                            {
                                "label": "Capture additional diagnostic log first",
                                "description": (
                                    "Keep current ROM unchanged and log individual cylinder "
                                    "knock counts and wideband AFR on both banks."
                                ),
                            },
                        ],
                        "multi_select": False,
                        "allow_custom": True,
                    }
                ],
            },
            notify=False,
        )
        dock._cards_panel.show_permission_card(
            {
                "request_id": "p-asym-short",
                "is_mcp": True,
                "server_name": "ecu-mcp",
                "tool_name": "read_vin",
                "display_label": "ecu-mcp/read_vin",
                "arguments_preview": "",
            },
            notify=False,
        )
        for scale, win_h in ((1.0, 690), (1.5, 860)):
            tokens = apply_theme(qt_app, "dark", ui_scale=scale)
            dock.set_theme(tokens)
            window.resize(1280, win_h)
            window.dock_host.set_dock_width(AGENT_DOCK_ID, 300)
            _pump(qt_app)
            qc = dock._active_question_card
            pc = dock._active_permission_card
            assert qc is not None and pc is not None
            ctx = f"asym scale={scale} win_h={win_h}"
            assert pc._scroll.height() >= pc._scroll.min_readable_height, (
                f"{ctx}: short ToolPermissionCard body crushed "
                f"({pc._scroll.height()} < {pc._scroll.min_readable_height})"
            )
            assert qc._scroll.height() >= qc._scroll.min_readable_height, (
                f"{ctx}: QuestionCard body crushed below readable floor"
            )
            _assert_buttons_unclipped(
                pc,
                (
                    ("deny", pc.deny_btn),
                    ("once", pc.allow_once_btn),
                    ("scope", pc.allow_scope_btn),
                    ("all", pc.allow_all_btn),
                ),
                ctx,
            )
            _assert_buttons_unclipped(
                qc,
                (("cancel", qc.cancel_btn), ("submit", qc.submit_btn)),
                ctx,
            )
    finally:
        apply_theme(qt_app, "dark", ui_scale=1.0)
        window.close()
        window.deleteLater()
        _pump(qt_app)


def test_bounded_scroll_height_for_width_is_pure_across_width_changes(
    qt_app: QApplication,
) -> None:
    """Querying heightForWidth(narrow) from a wide card must match actual height after narrowing."""
    apply_theme(qt_app, "dark", ui_scale=1.0)
    req = CanTxConfirmationRequest(
        kind="send_frames",
        action="send_frames",
        rationale=(
            "Requesting UDS diagnostic session and reading vehicle identification VIN "
            "plus active DTC status before any calibration change."
        ),
        interface="PCAN_USBBUS1",
        bitrate=500_000,
        ack_mode=True,
        frames=(CanTxFrameSpec(can_id=0x7E0, data=b"\x03\x22\xf1\x90\x00\x00\x00\x00"),),
        tx_ids=(0x7E0,),
        dangerous_sids=(),
        allow_session_grant=True,
    )
    card = CanTxConfirmCard(req, theme=DARK_THEME)
    try:
        card.show()
        card.resize(500, card.heightForWidth(500))
        _pump(qt_app)
        predicted = card.heightForWidth(284)
        card.resize(284, predicted)
        _pump(qt_app)
        actual = card.heightForWidth(284)
        assert abs(predicted - actual) <= 2, (
            f"stale heightForWidth after wide layout: predicted={predicted}, actual={actual}"
        )
    finally:
        card.close()
        card.deleteLater()
        _pump(qt_app)


def test_scope_button_font_metrics_fallback_long_tokens_and_tab_focus(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    """Verify font-metric scope fallback, long-token soft wrapping, and Tab focus hygiene."""
    from PySide6.QtCore import Qt

    window, plugin = _make_window_with_chat_dock(qt_app, tmp_path, name="edge_cases")
    dock = plugin.chat_dock
    try:
        # 1. Uppercase 16-char server names must never clip at 300px @ 1.5x (fallback or full).
        for server_name, expect_fallback in (
            ("OBD2_DIAG_SERVER", False),
            ("WWWWWWWWWWWWWWWW", True),
        ):
            dock._cards_panel.show_permission_card(
                {
                    "request_id": f"perm-{server_name}",
                    "is_mcp": True,
                    "server_name": server_name,
                    "tool_name": "read_dtc",
                    "display_label": f"{server_name}/read_dtc",
                    "arguments_preview": '{"bank": 1}',
                },
                notify=False,
            )
            tokens = apply_theme(qt_app, "dark", ui_scale=1.5)
            dock.set_theme(tokens)
            window.dock_host.set_dock_width(AGENT_DOCK_ID, 300)
            _pump(qt_app)
            pc = dock._active_permission_card
            assert pc is not None
            if expect_fallback:
                assert pc.allow_scope_btn.text() == "Allow Server (Session)"
            assert pc.tool_label.tabChangesFocus() is True
            assert pc.tool_label.focusPolicy() == Qt.FocusPolicy.ClickFocus
            assert pc.args_label is not None
            assert pc.args_label.tabChangesFocus() is True
            assert pc.args_label.focusPolicy() == Qt.FocusPolicy.ClickFocus
            _assert_buttons_unclipped(
                pc,
                (
                    ("deny", pc.deny_btn),
                    ("once", pc.allow_once_btn),
                    ("scope", pc.allow_scope_btn),
                    ("all", pc.allow_all_btn),
                ),
                f"scope fallback {server_name} 300px @1.5x",
            )
            # Widening dock restores full server label cleanly.
            window.dock_host.set_dock_width(AGENT_DOCK_ID, 520)
            _pump(qt_app)
            assert pc.allow_scope_btn.text() == f"Allow {server_name}"
            _assert_buttons_unclipped(
                pc,
                (
                    ("deny", pc.deny_btn),
                    ("once", pc.allow_once_btn),
                    ("scope", pc.allow_scope_btn),
                    ("all", pc.allow_all_btn),
                ),
                f"scope restored {server_name} 520px @1.5x",
            )
            dock._cards_panel.clear_permission_card(advance_queue=False)

        # 1b. Quick-attach bar buttons elide cleanly with '...' instead of hard-clipping at 150%.
        from nulz.qt_ui.agent._card_layout import ElidedPushButton

        tokens = apply_theme(qt_app, "dark", ui_scale=1.5)
        dock.set_theme(tokens)
        window.dock_host.set_dock_width(AGENT_DOCK_ID, 300)
        _pump(qt_app)
        for qbtn in (
            dock.pick_btn,
            dock.add_replay_btn,
            dock.add_rom_btn,
            dock.add_shot_btn,
            dock.add_file_btn,
        ):
            assert isinstance(qbtn, ElidedPushButton)
            disp = qbtn.displayed_text()
            assert qbtn.fontMetrics().horizontalAdvance(disp) <= max(1, qbtn._content_text_width())
            if disp != qbtn.text():
                assert disp.endswith("\u2026"), (
                    f"expected ellipsis on {qbtn.text()!r}, got {disp!r}"
                )
                assert qbtn.text() in qbtn.toolTip() or qbtn.toolTip() != ""

        # 2. Long unbroken URLs / paths / hashes in QuestionCard wrap cleanly & keep raw answers.
        raw_opt = "Use https://example.com/firmware/ecu_calibration_release_20260401.bin"
        dock._cards_panel.show_question_card(
            {
                "request_id": "q-long-tokens",
                "title": "Inspect /home/isrudoy/calibration/very_long_rom_backup_directory/rom.bin",
                "questions": [
                    {
                        "header": "ROM",
                        "question": (
                            "Verify hash 0123456789abcdef0123456789abcdef0123456789abcdef "
                            "at https://example.com/very/long/calibration_path/rom_v2.bin"
                        ),
                        "options": [
                            {
                                "label": raw_opt,
                                "description": (
                                    "Backup path: /var/backups/ecu_calibration/"
                                    "ecu_high_load_spark_map_snapshot_2026.bin"
                                ),
                            },
                            {"label": "Abort", "description": "Cancel operation"},
                        ],
                        "multi_select": False,
                        "allow_custom": False,
                    }
                ],
            },
            notify=False,
        )
        tokens = apply_theme(qt_app, "dark", ui_scale=1.5)
        dock.set_theme(tokens)
        window.dock_host.set_dock_width(AGENT_DOCK_ID, 300)
        _pump(qt_app)
        qc = dock._active_question_card
        assert qc is not None
        for name, lbl in (
            ("title", qc.title_lbl),
            ("q0", qc._q_labels[0]),
            ("opt0.title", qc._option_rows[0].title_lbl),
            ("opt0.desc", qc._option_rows[0].desc_lbl),
        ):
            assert lbl is not None
            _assert_text_unclipped(lbl, name, "long tokens 300px @1.5x")
            # Every breakable segment between whitespace and \u200b fits inside label width.
            fm = lbl.fontMetrics()
            for token in lbl.text().split():
                for seg in token.split("\u200b"):
                    assert fm.horizontalAdvance(seg) <= lbl.width(), (
                        f"{name}: segment {seg!r} overflows label width "
                        f"({fm.horizontalAdvance(seg)} > {lbl.width()})"
                    )
        # Submitted option answer must remain raw (no zero-width spaces).
        answers = qc.collect_answers()
        assert answers["ROM"] == raw_opt
        assert "\u200b" not in answers["ROM"]
    finally:
        apply_theme(qt_app, "dark", ui_scale=1.0)
        window.close()
        window.deleteLater()
        _pump(qt_app)


def test_quick_attach_bar_preserves_standard_row_fill_and_narrow_elision(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    """Quick-attach buttons match native Fusion row fill at 380px and elide cleanly at 300px."""
    from nulz.qt_ui.agent._card_layout import ElidedPushButton

    window, plugin = _make_window_with_chat_dock(qt_app, tmp_path, name="quick_attach_bar")
    dock = plugin.chat_dock
    try:
        buttons = (
            dock.pick_btn,
            dock.add_replay_btn,
            dock.add_rom_btn,
            dock.add_shot_btn,
            dock.add_file_btn,
        )
        quick_bar = dock.pick_btn.parentWidget()
        assert quick_bar is not None

        # Quick-attach bar must not inflate AgentChatDock's minimumSizeHint beyond 300px.
        assert dock.minimumSizeHint().width() <= 300

        # Standard 380px dock (both pinned and overlay, Dark and Daylight @ 1.0x):
        # buttons evenly fill the row like stock Fusion QPushButton without right dead space.
        for pinned in (True, False):
            window.dock_host.set_side_pinned("left", pinned, active_dock_id=AGENT_DOCK_ID)
            for theme_name in ("dark", "day"):
                tokens = apply_theme(qt_app, theme_name, ui_scale=1.0)
                assert tokens.is_dark is (theme_name == "dark")
                dock.set_theme(tokens)
                window.dock_host.set_dock_width(AGENT_DOCK_ID, 380)
                _pump(qt_app)

                widths = [b.width() for b in buttons]
                quick_layout = quick_bar.layout()
                assert quick_layout is not None
                margins = quick_layout.contentsMargins()
                spacing = quick_layout.spacing()
                avail = (
                    quick_bar.width()
                    - margins.left()
                    - margins.right()
                    - spacing * (len(buttons) - 1)
                )
                base, rem = divmod(avail, len(buttons))
                expected_widths = [base + (1 if idx < rem else 0) for idx in range(len(buttons))]
                assert widths == expected_widths, (
                    f"pinned={pinned} theme={theme_name}: expected stock QPushButton "
                    f"widths {expected_widths}, got {widths}"
                )
                right_gap = quick_bar.width() - (buttons[-1].geometry().right() + 1)
                assert right_gap == margins.right(), (
                    f"pinned={pinned} theme={theme_name}: unexpected empty right gap "
                    f"({right_gap}px != {margins.right()}px, widths={widths})"
                )
                for b in buttons:
                    assert isinstance(b, ElidedPushButton)
                    assert not b.is_elided()
                    assert b.displayed_text() == b.text()

        # Wide 520px dock: buttons stretch evenly across the full row with no right dead space.
        window.dock_host.set_side_pinned("left", True, active_dock_id=AGENT_DOCK_ID)
        tokens = apply_theme(qt_app, "dark", ui_scale=1.0)
        dock.set_theme(tokens)
        window.dock_host.set_dock_width(AGENT_DOCK_ID, 520)
        _pump(qt_app)
        wide_widths = [b.width() for b in buttons]
        wide_layout = quick_bar.layout()
        assert wide_layout is not None
        wide_margins = wide_layout.contentsMargins()
        assert max(wide_widths) - min(wide_widths) <= 1, (
            f"wide 520px: uneven button widths {wide_widths}"
        )
        assert min(wide_widths) > buttons[0].sizeHint().width(), (
            f"wide 520px: buttons did not expand beyond sizeHint ({wide_widths})"
        )
        assert quick_bar.width() - (buttons[-1].geometry().right() + 1) == wide_margins.right()

        # Narrow 300px dock at 1.0x/1.25x/1.5x: no overflow/overlap, elide with full tooltip,
        # and restore original tooltip when widened back to 380px or scaled back to 1.0x.
        orig_replay_tip = dock.add_replay_btn.toolTip()
        for scale in (1.0, 1.25, 1.5):
            tokens = apply_theme(qt_app, "dark", ui_scale=scale)
            dock.set_theme(tokens)
            window.dock_host.set_dock_width(AGENT_DOCK_ID, 300)
            _pump(qt_app)

            prev_right = -1
            for b in buttons:
                geo = b.geometry()
                assert geo.left() > prev_right, f"scale={scale}: button overlap on {b.text()!r}"
                assert geo.right() < quick_bar.width(), (
                    f"scale={scale}: button {b.text()!r} overflows quick_bar"
                )
                prev_right = geo.right()
                assert isinstance(b, ElidedPushButton)
                disp = b.displayed_text()
                assert b.fontMetrics().horizontalAdvance(disp) <= max(1, b._content_text_width())
                if b.is_elided():
                    assert disp.endswith("\u2026")
                    assert b.text() in b.toolTip()

        # At 300px @ 1.5x Replay must elide cleanly with full label in tooltip;
        # widening back to 380px at 1.5x and restoring 1.0x restores unelided text and tooltip.
        assert isinstance(dock.add_replay_btn, ElidedPushButton)
        assert dock.add_replay_btn.is_elided()
        assert dock.add_replay_btn.displayed_text().endswith("\u2026")
        assert "Replay" in dock.add_replay_btn.toolTip()

        window.dock_host.set_dock_width(AGENT_DOCK_ID, 380)
        _pump(qt_app)
        assert not dock.add_replay_btn.is_elided()
        assert dock.add_replay_btn.toolTip() == orig_replay_tip

        # Scaling back from 1.5x to 1.0x at 300px keeps tooltip consistent with elision state.
        window.dock_host.set_dock_width(AGENT_DOCK_ID, 300)
        _pump(qt_app)
        assert dock.add_replay_btn.is_elided()
        tokens = apply_theme(qt_app, "dark", ui_scale=1.0)
        dock.set_theme(tokens)
        _pump(qt_app)
        if dock.add_replay_btn.is_elided():
            assert "Replay" in dock.add_replay_btn.toolTip()
        else:
            assert dock.add_replay_btn.toolTip() == orig_replay_tip
    finally:
        apply_theme(qt_app, "dark", ui_scale=1.0)
        window.close()
        window.deleteLater()
        _pump(qt_app)


def test_elided_push_button_syncs_tooltip_on_font_and_icon_changes_without_resize(
    qt_app: QApplication,
) -> None:
    """ElidedPushButton syncs elision and tooltip on font, icon, and icon-size changes."""
    from PySide6.QtCore import QSize, Qt
    from PySide6.QtGui import QFont, QFontMetrics, QIcon, QPixmap

    from nulz.qt_ui.agent._card_layout import ElidedPushButton

    btn = ElidedPushButton("Replay")
    btn.setToolTip("Attach replay")
    try:
        small_font = QFont(btn.font())
        small_font.setPixelSize(9)
        large_font = QFont(btn.font())
        large_font.setPixelSize(18)
        adv_small = QFontMetrics(small_font).horizontalAdvance("Replay")
        adv_large = QFontMetrics(large_font).horizontalAdvance("Replay")
        assert adv_large > adv_small + 4

        btn.setFont(small_font)
        btn.setFixedSize(160, 32)
        btn.show()
        _pump(qt_app)
        chrome_w = btn.width() - btn._content_text_width()

        # 1. FontChange crosses available text width on a fixed-size button (no Resize event).
        mid_w = chrome_w + (adv_small + adv_large) // 2
        btn.setFixedSize(mid_w, 32)
        _pump(qt_app)
        fixed_size = btn.size()
        assert not btn.is_elided()
        assert btn.toolTip() == "Attach replay"

        btn.setFont(large_font)
        _pump(qt_app)
        assert btn.size() == fixed_size
        assert btn.is_elided()
        assert btn.displayed_text().endswith("\u2026")
        assert btn.toolTip() == "Replay: Attach replay"

        btn.setFont(small_font)
        _pump(qt_app)
        assert btn.size() == fixed_size
        assert not btn.is_elided()
        assert btn.toolTip() == "Attach replay"

        # 2. setIcon / setIconSize cross available text width without resizing the button.
        icon_test_w = chrome_w + adv_small + 6
        btn.setFixedSize(icon_test_w, 32)
        _pump(qt_app)
        icon_fixed_size = btn.size()
        assert not btn.is_elided()
        assert btn.toolTip() == "Attach replay"

        pm = QPixmap(12, 12)
        pm.fill(Qt.GlobalColor.white)
        btn.setIconSize(QSize(12, 12))
        btn.setIcon(QIcon(pm))
        _pump(qt_app)
        assert btn.size() == icon_fixed_size
        assert btn.is_elided()
        assert btn.toolTip() == "Replay: Attach replay"

        btn.setIconSize(QSize(1, 1))
        _pump(qt_app)
        assert btn.size() == icon_fixed_size
        assert not btn.is_elided()
        assert btn.toolTip() == "Attach replay"

        btn.setIconSize(QSize(12, 12))
        _pump(qt_app)
        assert btn.size() == icon_fixed_size
        assert btn.is_elided()
        assert btn.toolTip() == "Replay: Attach replay"

        btn.setIcon(QIcon())
        _pump(qt_app)
        assert btn.size() == icon_fixed_size
        assert not btn.is_elided()
        assert btn.toolTip() == "Attach replay"
    finally:
        btn.close()
        btn.deleteLater()
        _pump(qt_app)
