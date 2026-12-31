"""Offscreen PySide6 tests for parallel agent sessions, event isolation, and UI restore."""

from __future__ import annotations

import json
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.request import Request, urlopen

import pytest

from nulz import cli
from nulz.agent import (
    EngineConfig,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
)
from nulz.agent.engine import ToolPermissionRequest
from nulz.agent.types import AgentEvent, ModelCatalog, ModelOption
from nulz.mcp.bridge import CanTxConfirmationRequest, CanTxFrameSpec
from nulz.qt_ui.agent import install_agent_plugin
from nulz.qt_ui.agent.chat_feed_items import _MessageBubble, _WorkGroupWidget
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.settings import AgentSettings
from qt_tests._qt_mcp_helpers import ensure_qt_app

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    return ensure_qt_app("pytest-qt-agent-parallel-sessions")


def _pump_until(qt_app: QApplication, predicate: Any, *, timeout_s: float = 6.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    qt_app.processEvents()
    assert predicate(), "Timed out waiting for Qt UI state"


def _post_agent_mcp(url: str, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    req = Request(  # noqa: S310
        url,
        data=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        ).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urlopen(req, timeout=10.0) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


class _QtFakeEngine:
    engine_name = "codex"

    def __init__(
        self,
        runner: Callable[[EngineConfig, EngineTurnRequest, EngineTurnCallbacks], EngineTurnResult],
    ) -> None:
        self._runner = runner

    def list_models(self, config: EngineConfig) -> ModelCatalog:
        del config
        return ModelCatalog(
            engine="codex", models=(ModelOption(id="m1", name="M1"),), default_model="m1"
        )

    def run_turn(
        self,
        config: EngineConfig,
        request: EngineTurnRequest,
        callbacks: EngineTurnCallbacks | None = None,
    ) -> EngineTurnResult:
        return self._runner(config, request, callbacks or EngineTurnCallbacks())

    def compact(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    def cancel(self) -> None:
        return None

    def close(self) -> None:
        return None


def _feed_widgets(dock: Any) -> list[Any]:
    return [
        w
        for idx in range(dock._feed_layout.count())
        if (item := dock._feed_layout.itemAt(idx)) is not None and (w := item.widget()) is not None
    ]


def _bubble_texts(dock: Any) -> list[tuple[str, str]]:
    return [(w.role, w.raw_text) for w in _feed_widgets(dock) if isinstance(w, _MessageBubble)]


def test_switch_mid_turn_zero_leak_parallel_run_and_exact_restore(
    qt_app: QApplication, tmp_path: Path
) -> None:
    """Switching mid-turn leaks nothing, runs Session B concurrently, and restores Session A."""
    a_phase1 = threading.Event()
    a_phase2 = threading.Event()
    a_phase2_done = threading.Event()
    a_finish = threading.Event()
    b_entered = threading.Event()
    b_finish = threading.Event()

    def _runner(
        _cfg: EngineConfig, req: EngineTurnRequest, cb: EngineTurnCallbacks
    ) -> EngineTurnResult:
        if "PROMPT_A" in req.prompt:
            cb.on_thinking_delta("Analyzing high-load knock table...")
            ep = req.mcp_servers[0]
            _post_agent_mcp(ep.url, ep.bearer_token, "get_workspace", {"active_only": True})
            cb.on_text_delta("Initial A finding. ")
            a_phase1.set()
            assert a_phase2.wait(timeout=6.0)
            cb.on_text_delta("Background A delta. ")
            a_phase2_done.set()
            assert a_finish.wait(timeout=6.0)
            cb.on_text_delta("Final A line.")
            return EngineTurnResult(
                text="Initial A finding. Background A delta. Final A line.",
                thinking="Analyzing high-load knock table...",
                thread_id="thr-A",
            )
        cb.on_thinking_delta("Reviewing Session B fuel trims...")
        cb.on_text_delta("Session B reply")
        b_entered.set()
        assert b_finish.wait(timeout=6.0)
        return EngineTurnResult(
            text="Session B reply",
            thinking="Reviewing Session B fuel trims...",
            thread_id="thr-B",
        )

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
        window.controller.store_settings(agent=AgentSettings(engine="codex", model="gpt-5-codex"))
        plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg",
            auto_start=True,
            write_runtime_file=False,
            engine_factory=lambda _n: _QtFakeEngine(_runner),
        )
        plugin.toggle_chat_dock()
        window.resize(1200, 760)
        window.show()
        qt_app.processEvents()

        dock = plugin.chat_dock
        agent = plugin.chat_agent
        sid_a = agent.active_session_id
        agent.rename_session(sid_a, "Knock Study")
        dock.refresh_sessions_combo()

        # Start Session A turn and queue one follow-up in Session A.
        dock.prompt_edit.setPlainText("PROMPT_A check knock")
        dock.submit_prompt()
        _pump_until(qt_app, a_phase1.is_set)
        agent.send_message("Queued A follow-up", session_id=sid_a)
        _pump_until(
            qt_app,
            lambda: (
                dock._active_text_bubble is not None
                and "Initial A finding." in dock._active_text_bubble.raw_text
                and not dock.queue_bar.isHidden()
            ),
        )

        # Create Session B via UI button (must NOT stop Session A!).
        dock.new_session_btn.click()
        qt_app.processEvents()
        sid_b = agent.active_session_id
        assert sid_b != sid_a
        agent.rename_session(sid_b, "Fuel Trim")
        dock.refresh_sessions_combo()
        qt_app.processEvents()

        # Zero leak from Session A into Session B!
        assert _bubble_texts(dock) == []
        assert dock._active_work_group is None
        assert dock._active_text_bubble is None
        assert dock._is_busy is False
        assert dock.send_btn.property("busy") == "false"
        assert dock.queue_bar.isHidden()

        # Session selector & workbench chrome clearly show Session A running in background.
        idx_a = dock.session_combo.findData(sid_a)
        assert idx_a >= 0
        assert "Running" in dock.session_combo.itemText(idx_a)
        assert not dock.session_combo.itemIcon(idx_a).isNull()
        assert "Knock Study (Running)" in dock.session_combo.toolTip()
        assert plugin.chat_toggle_btn.text() == "AI Agent *"

        # Stream additional deltas in Session A while viewing Session B -> still ZERO leak!
        a_phase2.set()
        _pump_until(qt_app, a_phase2_done.is_set)
        for _ in range(5):
            qt_app.processEvents()
            time.sleep(0.01)
        assert _bubble_texts(dock) == []

        # Concurrently run a turn in Session B while Session A is still running!
        dock.prompt_edit.setPlainText("PROMPT_B inspect STFT")
        dock.submit_prompt()
        _pump_until(qt_app, b_entered.is_set)
        b_finish.set()
        _pump_until(
            qt_app,
            lambda: any(
                r == "assistant" and "Session B reply" in t for r, t in _bubble_texts(dock)
            ),
        )
        # No Alpha text leaked into Session B.
        assert all("Alpha" not in t and "Initial A" not in t for _r, t in _bubble_texts(dock))

        # Leave a draft in Session B, then switch back to Session A mid-turn via selector!
        dock.prompt_edit.setPlainText("Session B unsent draft")
        dock.session_combo.setCurrentIndex(dock.session_combo.findData(sid_a))
        qt_app.processEvents()
        assert agent.active_session_id == sid_a

        # Exact live-turn restoration: thinking + tool work group, partial bubble with background
        # delta (zero duplication!), busy Stop button, and Session A's queue bar.
        widgets_a = _feed_widgets(dock)
        work_groups_a = [w for w in widgets_a if isinstance(w, _WorkGroupWidget)]
        assert len(work_groups_a) >= 1
        assert any(
            s["kind"] == "tool" and s["activity"].tool == "get_workspace"
            for wg in work_groups_a
            for s in wg._steps
        )
        assert dock._active_text_bubble is not None
        assert dock._active_text_bubble.raw_text == "Initial A finding. Background A delta. "
        assert dock._is_busy is True
        assert dock.send_btn.property("busy") == "true"
        assert not dock.queue_bar.isHidden()
        assert dock.prompt_edit.toPlainText() == ""

        # Finish Session A (and clear its queued follow-up so it finishes cleanly to idle).
        agent.clear_queue(session_id=sid_a)
        a_finish.set()
        _pump_until(
            qt_app,
            lambda: (
                agent.session_status(sid_a) == "idle"
                and any(r == "assistant" and "Final A line." in t for r, t in _bubble_texts(dock))
            ),
        )
        assert dock.session_combo.toolTip() == ""
        assert plugin.chat_toggle_btn.text() == "AI Agent"

        # Switching back to Session B restores its unsent draft text.
        idx_b = dock.session_combo.findData(sid_b)
        dock.session_combo.setCurrentIndex(idx_b)
        qt_app.processEvents()
        assert dock.prompt_edit.toPlainText() == "Session B unsent draft"
    finally:
        a_phase2.set()
        a_finish.set()
        b_finish.set()
        if not window.closed:
            window.shutdown()


def test_pending_question_permission_and_can_tx_cards_preserved_across_switches(
    qt_app: QApplication, tmp_path: Path
) -> None:
    """Switching sessions hides inactive cards cleanly and restores pending cards on return."""
    q_answer_box: list[dict[str, Any]] = []

    def _runner(
        _cfg: EngineConfig, req: EngineTurnRequest, _cb: EngineTurnCallbacks
    ) -> EngineTurnResult:
        ep = req.mcp_servers[0]
        res = _post_agent_mcp(
            ep.url,
            ep.bearer_token,
            "ask_user_question",
            {
                "title": "Select timing step",
                "questions": [
                    {
                        "question": "Choose retard",
                        "header": "retard",
                        "options": ["-1 deg", "-2 deg"],
                    }
                ],
            },
        )
        q_answer_box.append(res)
        return EngineTurnResult(text="Applied operator choice.", thread_id="thr-q")

    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings_cards.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        window.controller.store_settings(agent=AgentSettings(engine="codex", model="gpt-5-codex"))
        plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg_cards",
            auto_start=True,
            write_runtime_file=False,
            engine_factory=lambda _n: _QtFakeEngine(_runner),
        )
        plugin.toggle_chat_dock()
        window.resize(1200, 760)
        window.show()
        qt_app.processEvents()

        dock = plugin.chat_dock
        agent = plugin.chat_agent
        sid_a = agent.active_session_id
        agent.rename_session(sid_a, "Ignition Tune")
        dock.refresh_sessions_combo()

        # 1. Session A asks a live question -> QuestionCard appears in Session A.
        dock.prompt_edit.setPlainText("Start knock tune")
        dock.submit_prompt()
        _pump_until(qt_app, lambda: dock._active_question_card is not None)
        assert plugin.chat_toggle_btn.text() == "AI Agent ?"

        # 2. Switch to new Session B -> QuestionCard MUST NOT leak into Session B!
        dock.new_session_btn.click()
        qt_app.processEvents()
        sid_b = agent.active_session_id
        agent.rename_session(sid_b, "CAN Diagnostics")
        dock.refresh_sessions_combo()
        qt_app.processEvents()

        assert dock._active_question_card is None
        assert dock._inline_card_host.isHidden()
        idx_a = dock.session_combo.findData(sid_a)
        assert "Waiting" in dock.session_combo.itemText(idx_a)
        assert "Ignition Tune (Waiting for input)" in dock.session_combo.toolTip()
        assert plugin.chat_toggle_btn.text() == "AI Agent ?"

        # 3. Trigger a ToolPermissionRequest AND a CanTxConfirmationRequest in Session B.
        perm_box: list[Any] = []
        t_perm = threading.Thread(
            target=lambda: perm_box.append(
                agent.request_tool_permission(
                    sid_b,
                    ToolPermissionRequest(tool_name="run_shell", kind="execute", title="run_shell"),
                    timeout_s=8.0,
                )
            ),
            daemon=True,
        )
        t_perm.start()
        _pump_until(qt_app, lambda: dock._active_permission_card is not None)

        tx_req = CanTxConfirmationRequest(
            kind="send_frames",
            action="send_can_frames",
            rationale="Probe ECU identification",
            interface="virtual:vcan0",
            bitrate=500_000,
            ack_mode=True,
            frames=(CanTxFrameSpec(0x7E0, bytes.fromhex("03 22 F1 90 00 00 00 00")),),
            tx_ids=(0x7E0,),
            allow_session_grant=True,
        )
        tx_box: list[Any] = []
        t_tx = threading.Thread(
            target=lambda: tx_box.append(
                agent.request_can_tx_confirmation(sid_b, tx_req, timeout_s=8.0)
            ),
            daemon=True,
        )
        t_tx.start()
        _pump_until(qt_app, lambda: dock._active_can_tx_card is not None)
        assert dock._active_question_card is None

        # 4. Switch back to Session A -> B's cards hide cleanly, A's QuestionCard restores!
        dock.session_combo.setCurrentIndex(dock.session_combo.findData(sid_a))
        qt_app.processEvents()
        assert dock._active_question_card is not None
        assert dock._active_permission_card is None
        assert dock._active_can_tx_card is None
        assert "CAN Diagnostics (Waiting for input)" in dock.session_combo.toolTip()

        # Answer Session A's restored QuestionCard.
        dock._active_question_card.submit_btn.click()
        _pump_until(qt_app, lambda: agent.session_status(sid_a) == "idle")
        assert q_answer_box and q_answer_box[0]["result"]["isError"] is False

        # 5. Switch via session selector to waiting Session B & restore BOTH pending cards!
        dock.session_combo.setCurrentIndex(dock.session_combo.findData(sid_b))
        qt_app.processEvents()
        assert agent.active_session_id == sid_b
        assert dock._active_permission_card is not None
        assert dock._active_can_tx_card is not None

        # Approve both cards in Session B.
        dock._active_permission_card.allow_once_btn.click()
        dock._active_can_tx_card.approve_once_btn.click()
        t_perm.join(timeout=5.0)
        t_tx.join(timeout=5.0)
        _pump_until(
            qt_app,
            lambda: (
                dock._active_permission_card is None
                and dock._active_can_tx_card is None
                and dock._inline_card_host.isHidden()
            ),
        )
        assert perm_box[0].allowed is True
        assert tx_box[0].decision == "approve_once"
        assert plugin.chat_toggle_btn.text() == "AI Agent"
    finally:
        if not window.closed:
            window.shutdown()


def test_out_of_order_seq_background_error_persistence_and_delete_draft_cleanup(
    qt_app: QApplication, tmp_path: Path
) -> None:
    """Out-of-order events stay intact, background errors persist, and deleted drafts clear."""

    def _runner(
        _cfg: EngineConfig, req: EngineTurnRequest, _cb: EngineTurnCallbacks
    ) -> EngineTurnResult:
        if "FAIL_BG" in req.prompt:
            raise RuntimeError("Simulated background CLI failure")
        return EngineTurnResult(text="ok", thread_id="thr-ok")

    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings_err.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        window.controller.store_settings(agent=AgentSettings(engine="codex", model="gpt-5-codex"))
        plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg_err",
            auto_start=True,
            write_runtime_file=False,
            engine_factory=lambda _n: _QtFakeEngine(_runner),
        )
        plugin.toggle_chat_dock()
        window.resize(1200, 760)
        window.show()
        qt_app.processEvents()

        dock = plugin.chat_dock
        agent = plugin.chat_agent
        sid_a = agent.active_session_id
        agent.rename_session(sid_a, "Error Study")
        dock.refresh_sessions_combo()

        # 1. Out-of-order live events (seq=N+1 before seq=N, both > snapshot watermark) are kept.
        base_seq = dock._snapshot_event_seq
        dock._handle_agent_event(
            AgentEvent(
                kind="text_delta", session_id=sid_a, payload={"delta": "B"}, seq=base_seq + 2
            )
        )
        dock._handle_agent_event(
            AgentEvent(
                kind="text_delta", session_id=sid_a, payload={"delta": "A"}, seq=base_seq + 1
            )
        )
        assert dock._active_text_bubble is not None
        assert dock._active_text_bubble.raw_text == "BA"

        # 2. Background turn failure persists error bubble and shows "Error" in session selector.
        dock.new_session_btn.click()
        qt_app.processEvents()
        sid_b = agent.active_session_id
        agent.send_message("FAIL_BG trigger", session_id=sid_a)
        _pump_until(qt_app, lambda: agent.session_status(sid_a) == "error")
        idx_a = dock.session_combo.findData(sid_a)
        assert idx_a >= 0
        assert "Error" in dock.session_combo.itemText(idx_a)

        # Switching to Session A renders the persisted error bubble.
        dock.session_combo.setCurrentIndex(idx_a)
        qt_app.processEvents()
        assert any(
            role == "system" and "Simulated background CLI failure" in text
            for role, text in _bubble_texts(dock)
        )

        # 3. Deleting a session with unsent draft does not re-save that draft in _session_drafts.
        dock.session_combo.setCurrentIndex(dock.session_combo.findData(sid_b))
        qt_app.processEvents()
        dock.prompt_edit.setPlainText("Draft on doomed session")
        dock._delete_session()
        qt_app.processEvents()
        assert sid_b not in dock._session_drafts
    finally:
        if not window.closed:
            window.shutdown()
