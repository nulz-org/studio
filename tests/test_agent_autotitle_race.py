"""Concurrency tests for auto-title workers vs manual rename and session deletion."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any

import pytest

from nulz.agent.chat_agent import ChatAgent
from nulz.agent.chat_queue import AutoTitleContext, run_auto_title_worker
from nulz.agent.engine import (
    CompactionResult,
    EngineConfig,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
    McpServerEndpoint,
)
from nulz.agent.session_store import SessionStore
from nulz.agent.types import ChatMessage, ContextUsage, ModelCatalog
from nulz.controller import DashboardController
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.server import DashboardMcpServer

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


class _GatedAutoTitleEngine:
    """Test engine pausing inside run_turn to sequence concurrent renames deterministically."""

    engine_name = "claude"

    def __init__(
        self,
        *,
        entered: threading.Event,
        release: threading.Event,
        reply_text: str,
    ) -> None:
        self._entered = entered
        self._release = release
        self._reply_text = reply_text

    def list_models(self, config: EngineConfig) -> ModelCatalog:
        del config
        return ModelCatalog(engine="claude", models=())

    def run_turn(
        self,
        config: EngineConfig,
        request: EngineTurnRequest,
        callbacks: EngineTurnCallbacks | None = None,
    ) -> EngineTurnResult:
        del config, request, callbacks
        self._entered.set()
        assert self._release.wait(timeout=5.0), "timed out waiting for test release gate"
        return EngineTurnResult(text=self._reply_text)

    def compact(
        self,
        config: EngineConfig,
        *,
        thread_id: str | None,
        mcp_servers: tuple[McpServerEndpoint, ...] = (),
        system_prompt: str = "",
        current_usage: ContextUsage | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> CompactionResult:
        del config, thread_id, mcp_servers, system_prompt, current_usage, is_cancelled
        return CompactionResult(ok=True)

    def cancel(self) -> None:
        return None

    def close(self) -> None:
        return None


def _make_agent(
    tmp_path: Path,
    engine_factory: Any,
) -> tuple[DashboardMcpServer, SessionStore, ChatAgent]:
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(bridge, port=0, write_runtime_file=False)
    server.start()
    store = SessionStore(tmp_path / "sessions")
    agent = ChatAgent(server, store=store, engine_factory=engine_factory)
    return server, store, agent


def _wait_inflight_clear(agent: ChatAgent, sid: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not agent._auto_title.is_inflight(sid):
            return
        time.sleep(0.01)
    raise AssertionError(f"auto-title worker for {sid} did not finish within {timeout}s")


def _seed_substantive_message(store: SessionStore, sid: str) -> None:
    store.append_message(
        sid,
        ChatMessage(
            id="msg-u1",
            role="user",
            text="Analyze idle AFR stability and short-term fuel trims",
        ),
    )


def test_forced_auto_title_does_not_clobber_concurrent_user_rename(tmp_path: Path) -> None:
    """A manual rename performed while a forced auto-title worker is in flight must win."""
    entered = threading.Event()
    release = threading.Event()
    server, store, agent = _make_agent(
        tmp_path,
        lambda _name: _GatedAutoTitleEngine(
            entered=entered,
            release=release,
            reply_text="Stale Auto Title",
        ),
    )
    try:
        sid = agent.active_session_id
        _seed_substantive_message(store, sid)

        cfg = EngineConfig(engine="claude")
        agent.schedule_auto_title(sid, cfg, allow_refine=True, force=True, target_turns=1)
        assert entered.wait(timeout=5.0)

        agent.rename_session(sid, "Manual Locked Title", source="user")
        release.set()
        _wait_inflight_clear(agent, sid)

        meta = store.load_metadata(sid)
        assert meta.title == "Manual Locked Title"
        assert meta.title_source == "user"
    finally:
        release.set()
        agent.close()
        server.stop()


def test_forced_auto_title_replaces_preexisting_user_title_without_concurrent_rename(
    tmp_path: Path,
) -> None:
    """Explicit forced auto-title replaces an existing user title when no newer rename occurs."""
    entered = threading.Event()
    release = threading.Event()
    release.set()
    server, store, agent = _make_agent(
        tmp_path,
        lambda _name: _GatedAutoTitleEngine(
            entered=entered,
            release=release,
            reply_text="Idle AFR Stability Analysis",
        ),
    )
    try:
        sid = agent.active_session_id
        _seed_substantive_message(store, sid)
        agent.rename_session(sid, "Old User Title", source="user")

        cfg = EngineConfig(engine="claude")
        agent.schedule_auto_title(sid, cfg, allow_refine=True, force=True, target_turns=1)
        assert entered.wait(timeout=5.0)
        _wait_inflight_clear(agent, sid)

        meta = store.load_metadata(sid)
        assert meta.title == "Idle AFR Stability Analysis"
        assert meta.title_source == "auto_model"
    finally:
        agent.close()
        server.stop()


def test_forced_auto_title_aborts_on_concurrent_same_text_user_rename(tmp_path: Path) -> None:
    """Re-confirming the same user title while forced auto-title runs invalidates the worker."""
    entered = threading.Event()
    release = threading.Event()
    server, store, agent = _make_agent(
        tmp_path,
        lambda _name: _GatedAutoTitleEngine(
            entered=entered,
            release=release,
            reply_text="Overwriting Auto Title",
        ),
    )
    try:
        sid = agent.active_session_id
        _seed_substantive_message(store, sid)
        agent.rename_session(sid, "Pinned Title", source="user")

        cfg = EngineConfig(engine="claude")
        agent.schedule_auto_title(sid, cfg, allow_refine=True, force=True, target_turns=1)
        assert entered.wait(timeout=5.0)

        agent.rename_session(sid, "Pinned Title", source="user")
        release.set()
        _wait_inflight_clear(agent, sid)

        meta = store.load_metadata(sid)
        assert meta.title == "Pinned Title"
        assert meta.title_source == "user"
    finally:
        release.set()
        agent.close()
        server.stop()


def test_standalone_forced_worker_guards_concurrent_user_rename(tmp_path: Path) -> None:
    """Standalone run_auto_title_worker without locks still preserves concurrent user rename."""
    store = SessionStore(tmp_path / "sessions")
    created = store.create_session(title="New Session", engine="claude")
    _seed_substantive_message(store, created.id)

    entered = threading.Event()
    release = threading.Event()
    done = threading.Event()
    ctx = AutoTitleContext(
        session_id=created.id,
        cfg=EngineConfig(engine="claude"),
        store=store,
        engine_factory=lambda _name: _GatedAutoTitleEngine(
            entered=entered,
            release=release,
            reply_text="Stale Standalone Title",
        ),
        emit=lambda _sid, _k, _p: None,
        allow_refine=True,
        force=True,
        target_turns=1,
    )
    worker = threading.Thread(target=run_auto_title_worker, args=(ctx, done.set), daemon=True)
    worker.start()
    assert entered.wait(timeout=5.0)

    def _set_user_title(meta: Any) -> bool:
        meta.title = "Manual Standalone Title"
        meta.title_source = "user"
        return True

    store.update_metadata(created.id, _set_user_title)
    release.set()
    assert done.wait(timeout=5.0)

    meta = store.load_metadata(created.id)
    assert meta.title == "Manual Standalone Title"
    assert meta.title_source == "user"


def test_auto_title_worker_does_not_resurrect_deleted_session(tmp_path: Path) -> None:
    """Deleting a session while auto-title is in flight must not recreate its directory."""
    entered = threading.Event()
    release = threading.Event()
    server, store, agent = _make_agent(
        tmp_path,
        lambda _name: _GatedAutoTitleEngine(
            entered=entered,
            release=release,
            reply_text="Ghost Title",
        ),
    )
    try:
        sid = agent.active_session_id
        _seed_substantive_message(store, sid)

        cfg = EngineConfig(engine="claude")
        agent.schedule_auto_title(sid, cfg, allow_refine=True, force=True, target_turns=1)
        assert entered.wait(timeout=5.0)

        assert agent.delete_session(sid) is True
        release.set()
        _wait_inflight_clear(agent, sid)

        assert not store.session_dir(sid).exists()
        with pytest.raises(FileNotFoundError):
            store.load_metadata(sid)
    finally:
        release.set()
        agent.close()
        server.stop()


def test_session_store_update_metadata_atomic_and_missing_guard(tmp_path: Path) -> None:
    """update_metadata skips writes on False and raises FileNotFoundError if deleted."""
    store = SessionStore(tmp_path / "sessions")
    created = store.create_session(title="Initial", engine="claude")
    ts_before = created.updated_at

    unchanged = store.update_metadata(created.id, lambda _m: False)
    assert unchanged.title == "Initial"
    assert unchanged.updated_at == ts_before

    def _rename(meta: Any) -> bool:
        meta.title = "Updated Atomically"
        meta.title_source = "user"
        return True

    updated = store.update_metadata(created.id, _rename)
    assert updated.title == "Updated Atomically"
    assert store.load_metadata(created.id).title_source == "user"

    assert store.delete_session(created.id) is True
    with pytest.raises(FileNotFoundError):
        store.update_metadata(created.id, _rename)


def test_forced_auto_title_queued_while_inflight_runs_after_active_worker(tmp_path: Path) -> None:
    """A force=True auto-title requested during an inflight worker runs right after handoff."""
    entered1 = threading.Event()
    release1 = threading.Event()
    entered2 = threading.Event()
    release2 = threading.Event()
    release2.set()
    calls = 0

    def _factory(_name: str) -> _GatedAutoTitleEngine:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _GatedAutoTitleEngine(
                entered=entered1,
                release=release1,
                reply_text="First Background Title",
            )
        return _GatedAutoTitleEngine(
            entered=entered2,
            release=release2,
            reply_text="Forced Refresh Title",
        )

    server, store, agent = _make_agent(tmp_path, _factory)
    try:
        sid = agent.active_session_id
        _seed_substantive_message(store, sid)

        cfg = EngineConfig(engine="claude")
        agent.schedule_auto_title(sid, cfg, allow_refine=False, force=False, target_turns=1)
        assert entered1.wait(timeout=5.0)

        # User triggers forced auto-title while the first worker is still in flight.
        agent.schedule_auto_title(sid, cfg, allow_refine=True, force=True, target_turns=1)
        release1.set()
        assert entered2.wait(timeout=5.0)
        _wait_inflight_clear(agent, sid)

        assert calls == 2
        meta = store.load_metadata(sid)
        assert meta.title == "Forced Refresh Title"
        assert meta.title_source == "auto_model"
    finally:
        release1.set()
        release2.set()
        agent.close()
        server.stop()


def test_queued_forced_auto_title_aborts_if_user_renames_before_handoff(tmp_path: Path) -> None:
    """A manual rename after queueing force=True cancels the pending handoff without overwrite."""
    entered1 = threading.Event()
    release1 = threading.Event()
    calls = 0

    def _factory(_name: str) -> _GatedAutoTitleEngine:
        nonlocal calls
        calls += 1
        return _GatedAutoTitleEngine(
            entered=entered1,
            release=release1,
            reply_text=f"Auto Title {calls}",
        )

    server, store, agent = _make_agent(tmp_path, _factory)
    try:
        sid = agent.active_session_id
        _seed_substantive_message(store, sid)

        cfg = EngineConfig(engine="claude")
        agent.schedule_auto_title(sid, cfg, allow_refine=False, force=False, target_turns=1)
        assert entered1.wait(timeout=5.0)

        # Queue forced refresh, then rename manually before worker 1 finishes.
        agent.schedule_auto_title(sid, cfg, allow_refine=True, force=True, target_turns=1)
        agent.rename_session(sid, "User Won Handoff", source="user")
        release1.set()
        _wait_inflight_clear(agent, sid)

        assert calls == 1
        meta = store.load_metadata(sid)
        assert meta.title == "User Won Handoff"
        assert meta.title_source == "user"
    finally:
        release1.set()
        agent.close()
        server.stop()


def test_agreements_update_and_delete_skip_write_on_missing_id(tmp_path: Path) -> None:
    """Agreement helpers use update_metadata atomically and avoid touching disk on missing IDs."""
    from nulz.agent.chat_permissions import (
        AgreementPatch,
        create_session_agreement,
        delete_session_agreement,
        update_session_agreement,
    )

    store = SessionStore(tmp_path / "sessions")
    created = store.create_session(title="Session", engine="claude")
    agr, all_agrs = create_session_agreement(store, created.id, "Keep AFR safe", "Target 12.2")
    assert len(all_agrs) == 1
    ts_after_create = store.load_metadata(created.id).updated_at

    missing_upd, _ = update_session_agreement(
        store, created.id, "agr-missing", AgreementPatch(title="Noop")
    )
    assert missing_upd is None
    assert store.load_metadata(created.id).updated_at == ts_after_create

    missing_del, _ = delete_session_agreement(store, created.id, "agr-missing")
    assert missing_del is False
    assert store.load_metadata(created.id).updated_at == ts_after_create

    updated, _ = update_session_agreement(
        store, created.id, agr.id, AgreementPatch(status="revoked")
    )
    assert updated is not None and updated.status == "revoked"
    deleted, remaining = delete_session_agreement(store, created.id, agr.id)
    assert deleted is True and remaining == []
