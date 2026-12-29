"""Unit tests for early-cancel race protection across ChatAgent and CLI engines."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import Future
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest

from nulz.agent import (
    AcpEngine,
    ChatAgent,
    ClaudeEngine,
    CodexEngine,
    ContextUsage,
    EngineConfig,
    EngineError,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
    SessionStore,
)
from nulz.agent.rpc import StdioJsonRpcClient
from nulz.agent.types import AgentEvent, ModelCatalog, ModelOption, QueuedMessage
from nulz.controller import DashboardController
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.settings import AgentSettings

if TYPE_CHECKING:
    from pathlib import Path


class _DeferredThread:
    """Thread double that lets tests inject stop() before the worker runs."""

    def __init__(self, target, args=(), daemon: bool = True, name: str = "") -> None:
        self._target = target
        self._args = args
        self.name = name

    def start(self) -> None:
        return None

    def run_now(self) -> None:
        self._target(*self._args)


class _RecordingEngine:
    engine_name = "codex"

    def __init__(self, *, on_compact=None) -> None:
        self.run_turn_calls: list[EngineTurnRequest] = []
        self.compact_calls: int = 0
        self.cancel_calls: int = 0
        self._on_compact = on_compact

    def list_models(self, config: EngineConfig) -> ModelCatalog:
        return ModelCatalog(
            engine=self.engine_name,
            models=(ModelOption(id="m1", name="M1"),),
            default_model="m1",
        )

    def run_turn(
        self,
        config: EngineConfig,
        request: EngineTurnRequest,
        callbacks: EngineTurnCallbacks | None = None,
    ) -> EngineTurnResult:
        self.run_turn_calls.append(request)
        if callbacks is not None:
            callbacks.on_text_delta("reply-ok")
        return EngineTurnResult(text="reply-ok", thread_id=request.thread_id or "thr-1")

    def compact(self, config: EngineConfig, **kwargs: Any):
        self.compact_calls += 1
        if self._on_compact is not None:
            self._on_compact()
        from nulz.agent.engine import CompactionResult

        return CompactionResult(ok=True, thread_id=kwargs.get("thread_id") or "thr-1", detail="ok")

    def cancel(self) -> None:
        self.cancel_calls += 1

    def close(self) -> None:
        return None


def _make_agent(tmp_path: Path, engine: _RecordingEngine):
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    ctrl.store_settings(agent=AgentSettings(engine="codex", auto_compact=True))
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "auth"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    server.start(port=0)
    store = SessionStore(tmp_path / "sessions")
    agent = ChatAgent(server, store=store, engine_factory=lambda _name: engine)
    events: list[AgentEvent] = []
    agent.subscribe(events.append)
    return server, store, agent, events


def test_stop_before_worker_enters_execute_turn_and_followup_turn_recovers(tmp_path: Path) -> None:
    engine = _RecordingEngine()
    server, _store, agent, events = _make_agent(tmp_path, engine)
    created: list[_DeferredThread] = []

    def _spawn(*, target, args=(), daemon=True, name=""):
        t = _DeferredThread(target=target, args=args, daemon=daemon, name=name)
        created.append(t)
        return t

    try:
        with mock.patch("nulz.agent.chat_agent.threading.Thread", side_effect=_spawn):
            accepted = agent.send_message("first prompt")
            assert accepted["accepted"] is True
            assert agent.status == "running"
            assert agent.is_cancel_requested is False
            agent.stop()
            assert agent.status == "stopping"
            assert agent.is_cancel_requested is True
            assert len(created) == 1
            created[-1].run_now()

        assert engine.run_turn_calls == []
        assert agent.status == "idle"
        turn_done = [e for e in events if e.kind == "turn_done"]
        assert turn_done and turn_done[-1].payload["stopped"] is True
        assistant_msgs = [m for m in agent.active_messages() if m.role == "assistant"]
        assert assistant_msgs and assistant_msgs[-1].metadata["stopped"] is True
        assert all(
            e.payload["status"] != "running"
            for e in events
            if e.kind == "status"
            and events.index(e)
            > max(i for i, ev in enumerate(events) if ev.payload.get("status") == "stopping")
        )

        # Follow-up turn clears cancel_requested synchronously before worker starts.
        with mock.patch("nulz.agent.chat_agent.threading.Thread", side_effect=_spawn):
            follow = agent.send_message("follow-up prompt")
            assert follow["accepted"] is True
            assert agent.status == "running"
            assert agent.is_cancel_requested is False
            created[-1].run_now()

        assert len(engine.run_turn_calls) == 1
        assert "follow-up prompt" in engine.run_turn_calls[0].prompt
        assert engine.run_turn_calls[0].is_cancelled is not None
        assert engine.run_turn_calls[0].is_cancelled() is False
        assert agent.status == "idle"
        assert [m for m in agent.active_messages() if m.role == "assistant"][-1].text == "reply-ok"
    finally:
        agent.close()
        server.stop()
        server.bridge.controller().close(timeout=5.0)


def test_stop_before_worker_for_resume_queue_and_slash_commands(tmp_path: Path) -> None:
    engine = _RecordingEngine()
    server, _store, agent, events = _make_agent(tmp_path, engine)
    created: list[_DeferredThread] = []

    def _spawn(*, target, args=(), daemon=True, name=""):
        t = _DeferredThread(target=target, args=args, daemon=daemon, name=name)
        created.append(t)
        return t

    try:
        # 1. resume_queue
        agent._queue.enqueue(QueuedMessage(client_message_id="q1", text="queued prompt"))
        agent._queue.pause_if_non_empty()
        with mock.patch("nulz.agent.chat_agent.threading.Thread", side_effect=_spawn):
            assert agent.resume_queue() is True
            assert agent.status == "running"
            assert agent.is_cancel_requested is False
            agent.stop()
            created[-1].run_now()
        assert engine.run_turn_calls == []
        assert agent.status == "idle"

        # 2. /debug
        events.clear()
        with mock.patch("nulz.agent.chat_agent.threading.Thread", side_effect=_spawn):
            agent.send_message("/debug inspect")
            assert agent.status == "running"
            assert agent.is_cancel_requested is False
            agent.stop()
            created[-1].run_now()
        assert engine.run_turn_calls == []
        assert agent.status == "idle"
        assert [e for e in events if e.kind == "turn_done"][-1].payload["stopped"] is True

        # 3. /compact
        with mock.patch("nulz.agent.chat_agent.threading.Thread", side_effect=_spawn):
            agent.send_message("/compact")
            assert agent.status == "compacting"
            assert agent.is_cancel_requested is False
            agent.stop()
            created[-1].run_now()
        assert engine.compact_calls == 0
        assert agent.status == "idle"

        # 4. /selfcheck
        with (
            mock.patch("nulz.agent.chat_agent.threading.Thread", side_effect=_spawn),
            mock.patch("nulz.agent.chat_turn.run_selfcheck") as mock_selfcheck,
        ):
            agent.send_message("/selfcheck")
            assert agent.status == "running"
            assert agent.is_cancel_requested is False
            agent.stop()
            created[-1].run_now()
        mock_selfcheck.assert_not_called()
        assert agent.status == "idle"
    finally:
        agent.close()
        server.stop()
        server.bridge.controller().close(timeout=5.0)


def test_stop_skips_or_aborts_after_auto_compact_and_before_engine_run(tmp_path: Path) -> None:
    holder: dict[str, ChatAgent] = {}

    def _stop_agent() -> None:
        holder["agent"].stop()

    engine = _RecordingEngine(on_compact=_stop_agent)
    server, store, agent, events = _make_agent(tmp_path, engine)
    holder["agent"] = agent
    created: list[_DeferredThread] = []

    def _spawn(*, target, args=(), daemon=True, name=""):
        t = _DeferredThread(target=target, args=args, daemon=daemon, name=name)
        created.append(t)
        return t

    try:
        meta = agent.active_metadata()
        meta.thread_id = "thr-existing"
        meta.context_usage = ContextUsage(used_tokens=90000, window_tokens=100000)
        store.save_metadata(meta)

        # Case 1: stop before worker skips both auto-compact and engine.run_turn.
        with mock.patch("nulz.agent.chat_agent.threading.Thread", side_effect=_spawn):
            agent.send_message("needs compact")
            agent.stop()
            created[-1].run_now()
        assert engine.compact_calls == 0
        assert engine.run_turn_calls == []
        assert agent.status == "idle"

        # Case 2: stop triggered during auto-compact prevents engine.run_turn afterwards.
        agent.send_message("stop during compact", blocking=True)
        assert engine.compact_calls == 1
        assert engine.run_turn_calls == []
        assert agent.status == "idle"
        assert [e for e in events if e.kind == "turn_done"][-1].payload["stopped"] is True

        # Case 3: stop triggered while building turn request skips engine.run_turn.
        meta = agent.active_metadata()
        meta.context_usage = ContextUsage(used_tokens=1000, window_tokens=100000)
        store.save_metadata(meta)
        orig_resolve = agent.resolve_images

        def _stop_on_resolve(session_id, attachments):
            agent.stop()
            return orig_resolve(session_id, attachments)

        with mock.patch.object(agent, "resolve_images", side_effect=_stop_on_resolve):
            agent.send_message("stop during prepare", blocking=True)
        assert engine.run_turn_calls == []
        assert agent.status == "idle"
        assert [e for e in events if e.kind == "turn_done"][-1].payload["stopped"] is True

        # Case 4: queued messages are not popped when cancel is already requested.
        agent._queue.enqueue(QueuedMessage(client_message_id="keep-me", text="keep queued"))
        agent._cancel_requested.set()
        agent.drain_queue_from_worker()
        items, paused = agent.queue_snapshot()
        assert [i.client_message_id for i in items] == ["keep-me"]
        assert paused is True
        assert engine.run_turn_calls == []
    finally:
        agent.close()
        server.stop()
        server.bridge.controller().close(timeout=5.0)


def test_claude_engine_honors_request_is_cancelled_without_cancel_event(tmp_path: Path) -> None:
    eng = ClaudeEngine()
    # Pre-cancelled before spawning.
    with mock.patch("nulz.agent.claude_engine.spawn_cli_process") as mock_spawn:
        res = eng.run_turn(
            EngineConfig(engine="claude", binary_override="/nonexistent/claude"),
            EngineTurnRequest(prompt="hi", is_cancelled=lambda: True),
        )
    assert res.stopped is True
    assert res.text == ""
    mock_spawn.assert_not_called()

    # Cancelled after spawn while waiting for output (engine.cancel never called).
    hanging = tmp_path / "hang_claude.py"
    hanging.write_text("import sys, time\nsys.stdin.readline()\ntime.sleep(30)\n", encoding="utf-8")
    cancelled = threading.Event()
    timer = threading.Timer(0.15, cancelled.set)
    timer.start()
    start = time.monotonic()
    try:
        res2 = eng.run_turn(
            EngineConfig(engine="claude", binary_override=str(hanging)),
            EngineTurnRequest(prompt="hi", is_cancelled=cancelled.is_set),
        )
    finally:
        timer.cancel()
        eng.close()
    assert res2.stopped is True
    assert (time.monotonic() - start) < 3.0


def test_codex_engine_honors_request_is_cancelled_without_cancel_event(tmp_path: Path) -> None:
    eng = CodexEngine(user_codex_home=tmp_path / "no_codex")
    # Pre-cancelled before spawning.
    with mock.patch("nulz.agent.codex_engine.spawn_cli_process") as mock_spawn:
        res = eng.run_turn(
            EngineConfig(engine="codex", binary_override="/nonexistent/codex"),
            EngineTurnRequest(prompt="hi", is_cancelled=lambda: True),
        )
    assert res.stopped is True
    assert res.text == ""
    mock_spawn.assert_not_called()

    # Cancelled after turn/start while waiting for completion.
    marker = tmp_path / "codex_interrupts.log"
    script = tmp_path / "slow_codex.py"
    script.write_text(
        f"""import json, sys
from pathlib import Path
marker = Path({str(marker)!r})
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    mid, m = msg.get("id"), msg.get("method")
    if m == "initialize":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
    elif m == "thread/start":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"thread": {{"id": "thr-c"}}}}}})
    elif m == "turn/start":
        turn_res = {{"turn": {{"id": "turn-c", "status": "running"}}}}
        send({{"jsonrpc": "2.0", "id": mid, "result": turn_res}})
    elif m == "turn/interrupt":
        with marker.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(msg.get("params") or {{}}) + "\\n")
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"ok": True}}}})
""",
        encoding="utf-8",
    )
    cancelled = threading.Event()
    timer = threading.Timer(0.25, cancelled.set)
    timer.start()
    start = time.monotonic()
    try:
        res2 = eng.run_turn(
            EngineConfig(engine="codex", binary_override=str(script)),
            EngineTurnRequest(prompt="hi", is_cancelled=cancelled.is_set),
        )
    finally:
        timer.cancel()
        eng.close()
    assert res2.stopped is True
    assert (time.monotonic() - start) < 3.0
    assert marker.is_file()
    recorded = json.loads(marker.read_text(encoding="utf-8").splitlines()[0])
    assert recorded["threadId"] == "thr-c"
    assert recorded["turnId"] == "turn-c"


def test_acp_engine_honors_request_is_cancelled_without_cancel_event(tmp_path: Path) -> None:
    eng = AcpEngine("antigravity")
    # Pre-cancelled before spawning.
    with mock.patch("nulz.agent.acp_engine.spawn_cli_process") as mock_spawn:
        res = eng.run_turn(
            EngineConfig(engine="antigravity", binary_override="/nonexistent/agy"),
            EngineTurnRequest(prompt="hi", is_cancelled=lambda: True),
        )
    assert res.stopped is True
    assert res.text == ""
    mock_spawn.assert_not_called()

    # Cancelled after session/prompt while waiting for response.
    marker = tmp_path / "acp_cancels.log"
    script = tmp_path / "slow_acp.py"
    script.write_text(
        f"""import json, sys
from pathlib import Path
marker = Path({str(marker)!r})
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()
for raw in sys.stdin:
    msg = json.loads(raw)
    mid, m = msg.get("id"), msg.get("method")
    if m == "initialize":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"protocolVersion": 1}}}})
    elif m == "session/new":
        sess_res = {{"sessionId": "acp-c", "configOptions": []}}
        send({{"jsonrpc": "2.0", "id": mid, "result": sess_res}})
    elif m == "session/cancel":
        with marker.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(msg.get("params") or {{}}) + "\\n")
""",
        encoding="utf-8",
    )
    cancelled = threading.Event()
    timer = threading.Timer(0.25, cancelled.set)
    timer.start()
    start = time.monotonic()
    try:
        res2 = eng.run_turn(
            EngineConfig(engine="antigravity", binary_override=str(script)),
            EngineTurnRequest(prompt="hi", is_cancelled=cancelled.is_set),
        )
        assert res2.stopped is True
        assert (time.monotonic() - start) < 3.0
        deadline = time.monotonic() + 2.0
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.is_file()
    finally:
        timer.cancel()
        eng.close()
    recorded = json.loads(marker.read_text(encoding="utf-8").splitlines()[0])
    assert recorded["sessionId"] == "acp-c"


def test_rpc_wait_with_idle_watchdog_honors_is_cancelled() -> None:
    proc = mock.Mock()
    proc.stdout = None
    proc.stderr = None
    client = StdioJsonRpcClient(proc, name="test-rpc")
    fut: Future[Any] = Future()
    cancelled = threading.Event()
    timer = threading.Timer(0.1, cancelled.set)
    timer.start()
    try:
        with pytest.raises(EngineError, match="Cancelled"):
            client.wait_with_idle_watchdog(fut, idle_timeout_s=10.0, is_cancelled=cancelled.is_set)
    finally:
        timer.cancel()


def test_try_begin_turn_rejects_slash_commands_and_preserves_cancel_state(tmp_path: Path) -> None:
    engine = _RecordingEngine()
    server, _store, agent, _events = _make_agent(tmp_path, engine)
    try:
        assert agent.try_begin_turn("running", "active") is True
        agent.stop()
        assert agent.status == "stopping"
        assert agent.is_cancel_requested is True

        for cmd in ("/compact", "/selfcheck", "/debug status"):
            res = agent.send_message(cmd)
            assert res["accepted"] is False
            assert res["preserve_draft"] is True
            assert "busy" in res["error"].lower()
            assert agent.status == "stopping"
            assert agent.is_cancel_requested is True

        # _launch_background while busy must not clear cancel flag.
        agent.launch_background(lambda: None)
        assert agent.is_cancel_requested is True

        # set_status_if_not_cancelled fails atomically while cancel is set.
        assert agent.set_status_if_not_cancelled("running", "overwrite") is False
        assert agent.status == "stopping"

        # Restore idle, then verify duplicate client_message_id and empty resume_queue reset idle.
        agent.set_status("idle")
        agent.clear_cancel_flag()
        assert agent.set_status_if_not_cancelled("running", "ok") is True
        agent.set_status("idle")

        assert agent._queue.mark_seen("dup-1") is True
        dup = agent.send_message("duplicate", client_message_id="dup-1")
        assert dup == {"accepted": False, "duplicate": True, "client_message_id": "dup-1"}
        assert agent.status == "idle"

        assert agent.resume_queue() is False
        assert agent.status == "idle"
    finally:
        agent.close()
        server.stop()
        server.bridge.controller().close(timeout=5.0)


def test_compact_and_selfcheck_propagate_is_cancelled(tmp_path: Path) -> None:
    from nulz.agent.chat_turn import run_compact_turn, run_selfcheck_turn
    from nulz.agent.selfcheck import run_selfcheck

    seen_compact_cancelled: list[bool] = []

    class _CompactSpyEngine(_RecordingEngine):
        def compact(self, config: EngineConfig, **kwargs: Any):
            is_cancelled = kwargs.get("is_cancelled")
            seen_compact_cancelled.append(bool(is_cancelled is not None and is_cancelled()))
            return super().compact(config, **kwargs)

    # 1. run_compact_turn skips engine.compact if cancelled before status transition.
    eng = _CompactSpyEngine()
    server, store, agent, _events = _make_agent(tmp_path / "c1", eng)
    try:
        meta = agent.active_metadata()
        meta.thread_id = "thr-1"
        store.save_metadata(meta)
        agent.stop()
        res = run_compact_turn(agent, emit_idle_after=True)
        assert res.ok is False
        assert eng.compact_calls == 0
        assert agent.status == "idle"

        # 2. run_compact_turn passes live is_cancelled callback into engine.compact.
        agent.clear_cancel_flag()
        res2 = run_compact_turn(agent, emit_idle_after=True)
        assert res2.ok is True
        assert seen_compact_cancelled == [False]

        # 3. run_compact_turn aborts right before engine.compact if cancelled during endpoint setup.
        orig_ep = agent.build_mcp_endpoints

        def _cancel_on_ep(token: str, *, read_only: bool = False):
            agent.stop()
            return orig_ep(token, read_only=read_only)

        with mock.patch.object(agent, "build_mcp_endpoints", side_effect=_cancel_on_ep):
            res3 = run_compact_turn(agent, emit_idle_after=True)
        assert res3.ok is False
        assert eng.compact_calls == 1
        assert agent.status == "idle"

        # 4. run_selfcheck_turn skips run_selfcheck when already cancelled.
        agent.stop()
        with mock.patch("nulz.agent.chat_turn.run_selfcheck") as mock_sc:
            sc_res = run_selfcheck_turn(agent, emit_idle_after=True)
        assert sc_res.ok is False
        mock_sc.assert_not_called()
        assert agent.status == "idle"

        # 5. run_selfcheck stops before models, readonly turn, and compact when cancelled.
        eng_sc = _CompactSpyEngine()
        flag = {"cancelled": True}
        rep1 = run_selfcheck(
            server,
            engine=eng_sc,
            engine_config=EngineConfig(engine="codex"),
            full=True,
            is_cancelled=lambda: flag["cancelled"],
        )
        assert rep1.ok is False
        assert [s.name for s in rep1.steps][-1] == "cli_models"
        assert eng_sc.run_turn_calls == []

        steps_seen = {"count": 0}

        def _cancel_after_models() -> bool:
            steps_seen["count"] += 1
            return steps_seen["count"] >= 2

        rep2 = run_selfcheck(
            server,
            engine=eng_sc,
            engine_config=EngineConfig(engine="codex"),
            full=True,
            is_cancelled=_cancel_after_models,
        )
        assert rep2.ok is False
        assert [s.name for s in rep2.steps][-1] == "cli_readonly_turn"
        assert eng_sc.run_turn_calls == []

        steps_seen["count"] = 0

        def _cancel_before_compact() -> bool:
            steps_seen["count"] += 1
            return steps_seen["count"] >= 3

        rep3 = run_selfcheck(
            server,
            engine=eng_sc,
            engine_config=EngineConfig(engine="codex"),
            full=True,
            is_cancelled=_cancel_before_compact,
        )
        assert rep3.ok is False
        assert [s.name for s in rep3.steps][-1] == "cli_compact"
        assert len(eng_sc.run_turn_calls) == 1
        assert eng_sc.run_turn_calls[0].is_cancelled is not None
        assert eng_sc.compact_calls == 0
    finally:
        agent.close()
        server.stop()
        server.bridge.controller().close(timeout=5.0)


def test_acp_cursor_and_kimi_compact_abort_on_cancel(tmp_path: Path) -> None:
    from nulz.agent.engine import CompactionResult

    cursor = AcpEngine("cursor")
    calls: list[str] = []

    def _cursor_turn(config, request, callbacks=None):
        calls.append(request.prompt)
        return EngineTurnResult(text="summary", thread_id="cur-1", stopped=True)

    with (
        mock.patch.object(cursor, "run_turn", side_effect=_cursor_turn),
        mock.patch.object(cursor, "_ensure_client") as mock_client,
    ):
        res = cursor.compact(EngineConfig(engine="cursor"), thread_id="cur-1")
    assert res.ok is False
    assert len(calls) == 1
    mock_client.assert_not_called()

    kimi = AcpEngine("kimi")
    kimi_prompts: list[str] = []

    def _kimi_turn(config, request, callbacks=None):
        kimi_prompts.append(request.prompt)
        return EngineTurnResult(text="", thread_id="k-1", stopped=True)

    with mock.patch.object(kimi, "run_turn", side_effect=_kimi_turn):
        res_k = kimi.compact(EngineConfig(engine="kimi"), thread_id="k-1")
    assert res_k.ok is False
    assert kimi_prompts == ["/compact"]
    assert isinstance(res_k, CompactionResult)


def test_codex_compact_cancel_and_turn_id_interrupt_during_start_window(tmp_path: Path) -> None:
    eng = CodexEngine(user_codex_home=tmp_path / "no_codex")
    # 1. Pre-cancelled compact returns ok=False without spawning.
    with mock.patch.object(eng, "_ensure_client") as mock_client:
        res_pre = eng.compact(
            EngineConfig(engine="codex"),
            thread_id="thr-1",
            is_cancelled=lambda: True,
        )
    assert res_pre.ok is False
    mock_client.assert_not_called()

    # 2. Compact polling loop exits promptly when cancelled while waiting for thread/compacted.
    fake_rpc = mock.Mock()
    fake_rpc.alive = True
    fake_rpc.request.return_value = {"status": "running"}
    cancelled = threading.Event()
    timer = threading.Timer(0.15, cancelled.set)
    timer.start()
    t0 = time.monotonic()
    try:
        with mock.patch.object(eng, "_ensure_client", return_value=(fake_rpc, "codex", "path")):
            res_poll = eng.compact(
                EngineConfig(engine="codex"),
                thread_id="thr-1",
                is_cancelled=cancelled.is_set,
            )
    finally:
        timer.cancel()
    assert res_poll.ok is False
    assert (time.monotonic() - t0) < 2.0

    # 3. cancel() during turn/start (no turnId yet) triggers a second turn/interrupt WITH turnId.
    interrupt_params: list[dict[str, Any]] = []
    race_rpc = mock.Mock()
    race_rpc.alive = True

    def _race_request(method: str, params: dict[str, Any], timeout_s: float = 30.0):
        if method == "turn/start":
            # Simulate cancel() arriving while turn/start is in flight before turnId is recorded.
            eng.cancel()
            return {"turn": {"id": "turn-late", "status": "running"}}
        if method == "turn/interrupt":
            interrupt_params.append(dict(params))
            return {"ok": True}
        return {}

    race_rpc.request.side_effect = _race_request
    eng._rpc = race_rpc
    try:
        with (
            mock.patch.object(eng, "_ensure_client", return_value=(race_rpc, "codex", "path")),
            mock.patch.object(eng, "_ensure_codex_thread", return_value="thr-race"),
        ):
            res_race = eng.run_turn(EngineConfig(engine="codex"), EngineTurnRequest(prompt="go"))
    finally:
        eng._rpc = None
    assert res_race.stopped is True
    assert interrupt_params == [
        {"threadId": "thr-race"},
        {"threadId": "thr-race", "turnId": "turn-late"},
    ]


def test_claude_real_cancel_and_broken_pipe_return_stopped(tmp_path: Path) -> None:
    hanging = tmp_path / "hang_claude_real.py"
    hanging.write_text("import sys, time\nsys.stdin.readline()\ntime.sleep(30)\n", encoding="utf-8")

    for delay_s in (0.08, 0.15, 0.25):
        eng = ClaudeEngine()
        timer = threading.Timer(delay_s, eng.cancel)
        timer.start()
        try:
            res = eng.run_turn(
                EngineConfig(engine="claude", binary_override=str(hanging)),
                EngineTurnRequest(prompt="hi"),
            )
        finally:
            timer.cancel()
            eng.close()
        assert res.stopped is True

    # BrokenPipeError on write_json when cancelled returns stopped=True instead of raising.
    eng2 = ClaudeEngine()
    fake_proc = mock.Mock()
    fake_proc.stdin = None
    fake_proc.stdout = None
    fake_proc.stderr = None
    fake_proc.returncode = -15
    calls = {"n": 0}

    def _cancel_on_write() -> bool:
        calls["n"] += 1
        return calls["n"] >= 4

    with (
        mock.patch("nulz.agent.claude_engine.resolve_engine_binary", return_value="/bin/echo"),
        mock.patch("nulz.agent.claude_engine.spawn_cli_process", return_value=fake_proc),
        mock.patch("nulz.agent.claude_engine.terminate_process_tree"),
        mock.patch.object(eng2, "_start_turn_readers"),
        mock.patch.object(
            eng2, "_write_json", side_effect=BrokenPipeError("pipe closed")
        ) as mock_write,
    ):
        res2 = eng2.run_turn(
            EngineConfig(engine="claude", binary_override=str(hanging)),
            EngineTurnRequest(prompt="hi", is_cancelled=_cancel_on_write),
        )
    mock_write.assert_called_once()
    assert res2.stopped is True

    # error_msg emitted concurrently with cancellation does not turn into EngineError.
    def _set_error_and_cancel(_proc, _cfg, _req, state, _stderr):
        state.error_msg = "interrupted by SIGTERM"
        state.done.set()
        eng2._cancel_event.set()

    with (
        mock.patch("nulz.agent.claude_engine.resolve_engine_binary", return_value="/bin/echo"),
        mock.patch("nulz.agent.claude_engine.spawn_cli_process", return_value=fake_proc),
        mock.patch("nulz.agent.claude_engine.terminate_process_tree"),
        mock.patch.object(eng2, "_start_turn_readers", side_effect=_set_error_and_cancel),
        mock.patch.object(eng2, "_write_json"),
    ):
        res3 = eng2.run_turn(
            EngineConfig(engine="claude", binary_override=str(hanging)),
            EngineTurnRequest(prompt="hi"),
        )
    assert res3.stopped is True


def test_acp_await_prompt_always_sends_cancel_even_if_event_already_set() -> None:
    eng = AcpEngine("antigravity")
    eng._cancel_event.set()
    fake_rpc = mock.Mock()
    with mock.patch.object(eng, "cancel") as mock_cancel:
        resp, stopped = eng._await_prompt_response(
            fake_rpc, EngineTurnRequest(prompt="hi"), Future()
        )
    assert stopped is True
    assert resp == {}
    mock_cancel.assert_called_once_with()

    # Also when wait_with_idle_watchdog raises EngineError after cancel_event was set.
    fake_rpc.wait_with_idle_watchdog.side_effect = EngineError("boom")
    eng2 = AcpEngine("antigravity")
    with (
        mock.patch.object(eng2, "_is_cancelled", side_effect=[False, True]),
        mock.patch.object(eng2, "cancel") as mock_cancel2,
    ):
        resp2, stopped2 = eng2._await_prompt_response(
            fake_rpc, EngineTurnRequest(prompt="hi"), Future()
        )
    assert stopped2 is True
    assert resp2 == {}
    mock_cancel2.assert_called_once_with()
