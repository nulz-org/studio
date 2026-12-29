"""Deterministic Qt-free tests for Phase 3 chat agent core and all 6 CLI engine protocols."""

from __future__ import annotations

import base64
import json
import socketserver
import sqlite3
import sys
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from nulz.agent import (
    AcpEngine,
    ChatAgent,
    ClaudeEngine,
    CodexEngine,
    EngineConfig,
    EngineError,
    EngineTurnCallbacks,
    EngineTurnRequest,
    ImageInput,
    McpServerEndpoint,
    SessionStore,
    decode_token_details_proto,
    read_cursor_context_usage,
)
from nulz.controller import DashboardController
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from tests._agent_phase3_helpers import (
    _ACP_FIXTURE_SCRIPT,
    _CLAUDE_FIXTURE_SCRIPT,
    _CODEX_FIXTURE_SCRIPT,
    _proto_bytes_field,
    _proto_varint_field,
    _write_fixture,
)

# ---------------------------------------------------------------------------
# Engine protocol tests (all 6 CLIs)
# ---------------------------------------------------------------------------


def test_codex_engine_protocol_config_merge_policy_and_compact(tmp_path):
    script = _write_fixture(tmp_path, "fake_codex.py", _CODEX_FIXTURE_SCRIPT)
    user_codex = tmp_path / "user_codex"
    user_codex.mkdir()
    (user_codex / "auth.json").write_text('{"token":"demo"}', encoding="utf-8")
    (user_codex / "config.toml").write_text(
        '[mcp_servers.user_srv]\nurl = "http://127.0.0.1:9999/mcp"\n',
        encoding="utf-8",
    )

    engine = CodexEngine(user_codex_home=user_codex)
    try:
        cfg = EngineConfig(
            engine="codex",
            binary_override=str(script),
            model="gpt-5-codex",
            effort="medium",
            mcp_scope="inherit_harness",
            cli_tool_policy="read_only",
            cwd=tmp_path,
        )
        catalog = engine.list_models(cfg)
        assert catalog.engine == "codex"
        assert catalog.models[0].id == "gpt-5-codex"
        assert catalog.models[0].context_window == 272000
        assert catalog.models[0].supports_fast is True

        deltas: list[str] = []
        thoughts: list[str] = []
        res = engine.run_turn(
            cfg,
            EngineTurnRequest(
                prompt="Check knock retard",
                mcp_servers=(
                    McpServerEndpoint("nulz", "http://127.0.0.1:47821/agent-mcp/dashboard", "tok1"),
                    McpServerEndpoint(
                        "acme_kb", "http://127.0.0.1:47821/agent-mcp/acme_kb", "tok_extra"
                    ),
                ),
            ),
            callbacks=EngineTurnCallbacks(
                on_text_delta=deltas.append,
                on_thinking_delta=thoughts.append,
            ),
        )
        assert res.thread_id == "thr-codex-1"
        assert "bash=decline" in res.text
        assert "mcp=accept" in res.text
        assert "has_user=True" in res.text
        assert "has_dash=True" in res.text
        assert "has_extra=True" in res.text
        assert "tok_env=True" in res.text
        assert "extra_tok=True" in res.text
        assert thoughts == ["checking-policy"]
        assert res.context_usage is not None
        assert res.context_usage.used_tokens == 12000

        # Missing thread raises recoverable_thread=True
        with pytest.raises(EngineError) as exc_info:
            engine.run_turn(cfg, EngineTurnRequest(prompt="hi", thread_id="missing-thread"))
        assert exc_info.value.recoverable_thread is True

        # Compaction lowers token count
        comp = engine.compact(cfg, thread_id=res.thread_id, current_usage=res.context_usage)
        assert comp.ok is True
        assert comp.after_usage is not None
        assert comp.after_usage.used_tokens == 3000
    finally:
        engine.close()


def test_claude_engine_protocol_mcp_scope_policy_and_compact(tmp_path):
    script = _write_fixture(tmp_path, "fake_claude.py", _CLAUDE_FIXTURE_SCRIPT)
    engine = ClaudeEngine()
    try:
        cfg_inherit = EngineConfig(
            engine="claude",
            binary_override=str(script),
            model="claude-sonnet-4-5",
            mcp_scope="inherit_harness",
            cli_tool_policy="read_only",
            cwd=tmp_path,
        )
        cat = engine.list_models(cfg_inherit)
        assert cat.models[0].id == "claude-sonnet-4-5"

        res = engine.run_turn(
            cfg_inherit,
            EngineTurnRequest(
                prompt="Inspect ROM",
                mcp_servers=(
                    McpServerEndpoint("nulz", "http://127.0.0.1:47821/agent-mcp/dashboard", "tok2"),
                ),
            ),
        )
        assert res.thread_id == "claude-sess-1"
        assert "strict=False" in res.text
        assert "bash=deny" in res.text
        assert "mcp=allow" in res.text
        assert "Bash" in res.text
        assert res.thinking == "claude-thought"
        assert res.context_usage is not None
        assert res.context_usage.used_tokens == 55000

        # dashboard_only passes --strict-mcp-config
        cfg_strict = replace(cfg_inherit, mcp_scope="dashboard_only")
        res_strict = engine.run_turn(
            cfg_strict,
            EngineTurnRequest(
                prompt="Strict check",
                mcp_servers=(
                    McpServerEndpoint("nulz", "http://127.0.0.1:47821/agent-mcp/dashboard", "tok2"),
                ),
            ),
        )
        assert "strict=True" in res_strict.text

        comp = engine.compact(
            cfg_inherit, thread_id="claude-sess-1", current_usage=res.context_usage
        )
        assert comp.ok is True
        assert comp.after_usage is not None
        assert comp.after_usage.used_tokens == 2500
    finally:
        engine.close()


def test_acp_antigravity_and_kimi_engines(tmp_path):
    script = _write_fixture(tmp_path, "fake_acp.py", _ACP_FIXTURE_SCRIPT)

    # 1. Antigravity: native image blocks, --include-default-customizations=false in dashboard_only
    agy = AcpEngine("antigravity")
    try:
        cfg = EngineConfig(
            engine="antigravity",
            binary_override=str(script),
            mcp_scope="dashboard_only",
            cli_tool_policy="read_only",
            cwd=tmp_path,
            extra_env={"FAKE_ACP_MODE": "antigravity"},
        )
        cat = agy.list_models(cfg)
        assert cat.models[0].id == "antigravity-default"
        assert cat.models[0].supports_images is True
        assert "high" in cat.models[0].efforts

        img_path = tmp_path / "shot.png"
        img_bytes = b"\x89PNG\r\n\x1a\n1234"
        img_path.write_bytes(img_bytes)
        res = agy.run_turn(
            cfg,
            EngineTurnRequest(
                prompt="Inspect screenshot",
                images=(
                    ImageInput(
                        path=img_path,
                        mime_type="image/png",
                        base64_data=base64.b64encode(img_bytes).decode("ascii"),
                    ),
                ),
            ),
        )
        assert "img=True" in res.text
        assert "shell=opt_reject" in res.text
        assert "mcp=opt_allow" in res.text
        assert "nocust=True" in res.text
        assert res.context_usage is not None
        assert res.context_usage.used_tokens == 32000

        # Follow-up turn on same live session must not duplicate prior turn
        deltas2: list[str] = []
        res2 = agy.run_turn(
            cfg,
            EngineTurnRequest(prompt="Follow-up question", thread_id=res.thread_id),
            callbacks=EngineTurnCallbacks(on_text_delta=deltas2.append),
        )
        assert "REPLAYED_OLD_TURN_DO_NOT_EMIT" not in res2.text
        assert "REPLAYED_OLD_TURN_DO_NOT_EMIT" not in "".join(deltas2)

        # Resume after process restart triggers session/load history replay; it must be suppressed
        agy.close()
        deltas3: list[str] = []
        res3 = agy.run_turn(
            cfg,
            EngineTurnRequest(prompt="After restart", thread_id=res.thread_id),
            callbacks=EngineTurnCallbacks(on_text_delta=deltas3.append),
        )
        assert "REPLAYED_OLD_TURN_DO_NOT_EMIT" not in res3.text
        assert "REPLAYED_OLD_TURN_DO_NOT_EMIT" not in "".join(deltas3)

        comp = agy.compact(cfg, thread_id=res.thread_id, current_usage=res.context_usage)
        assert comp.ok is True
        assert comp.after_usage is not None
        assert comp.after_usage.used_tokens == 4000
    finally:
        agy.close()

    # 2. Kimi Code: sets KIMI_CODE_TRUST_WORKSPACE=1 automatically
    kimi = AcpEngine("kimi")
    try:
        cfg_k = EngineConfig(
            engine="kimi",
            binary_override=str(script),
            cli_tool_policy="read_only",
            cwd=tmp_path,
            extra_env={"FAKE_ACP_MODE": "kimi"},
        )
        cat_k = kimi.list_models(cfg_k)
        assert cat_k.models[0].id == "kimi-default"
        res_k = kimi.run_turn(cfg_k, EngineTurnRequest(prompt="Analyze AFR"))
        assert "trust=1" in res_k.text
        assert res_k.context_usage is not None
        assert res_k.context_usage.used_tokens == 32000
    finally:
        kimi.close()


def test_cursor_engine_sqlite_protobuf_context_and_compaction(tmp_path):
    script = _write_fixture(tmp_path, "fake_cursor.py", _ACP_FIXTURE_SCRIPT)
    cursor_base = tmp_path / "cursor_chats"
    sess_dir = cursor_base / "cursor-sess-1"
    sess_dir.mkdir(parents=True)
    db_path = sess_dir / "store.db"

    # Build a WAL-mode SQLite store.db with a protobuf-encoded TokenDetails message
    # nested inside field 2: input=15000, output=3000, cached=2000, window=200000.
    inner_proto = (
        _proto_varint_field(1, 15000)
        + _proto_varint_field(2, 3000)
        + _proto_varint_field(3, 2000)
        + _proto_varint_field(4, 200000)
    )
    outer_proto = _proto_bytes_field(2, inner_proto)
    decoded = decode_token_details_proto(outer_proto)
    assert decoded is not None
    assert decoded["input_tokens"] == 15000
    assert decoded["window_tokens"] == 200000

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE blobs (id INTEGER PRIMARY KEY, data BLOB)")
    conn.execute("INSERT INTO blobs (data) VALUES (?)", (outer_proto,))
    conn.commit()
    conn.close()

    direct_usage = read_cursor_context_usage(db_path)
    assert direct_usage is not None
    assert direct_usage.used_tokens == 20000
    assert direct_usage.window_tokens == 200000

    cursor = AcpEngine("cursor", cursor_store_base=cursor_base)
    try:
        cfg = EngineConfig(
            engine="cursor",
            binary_override=str(script),
            cli_tool_policy="read_only",
            cwd=tmp_path,
            extra_env={"FAKE_ACP_MODE": "cursor"},
        )
        cat = cursor.list_models(cfg)
        assert cat.models[0].id == "cursor-auto"

        res = cursor.run_turn(cfg, EngineTurnRequest(prompt="Check ignition"))
        assert res.thread_id == "cursor-sess-1"
        assert res.context_usage is not None
        assert res.context_usage.source == "cursor_store_db"
        assert res.context_usage.used_tokens == 20000

        # Cursor compaction creates a fresh session ID via summary handoff!
        comp = cursor.compact(cfg, thread_id=res.thread_id, current_usage=res.context_usage)
        assert comp.ok is True
        assert comp.thread_id is not None
        assert comp.thread_id != res.thread_id
    finally:
        cursor.close()


def test_opencode_engine_acp_and_http_v2_context_compact(tmp_path):
    script = _write_fixture(tmp_path, "fake_opencode.py", _ACP_FIXTURE_SCRIPT)
    compacted_calls: list[str] = []

    class _MockOpenCodeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            del format, args

        def _send(self, code: int, body: Any) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/api/model":
                self._send(
                    200,
                    {
                        "default": "openai/gpt-5",
                        "models": [
                            {"id": "openai/gpt-5", "name": "GPT-5", "contextWindow": 200000}
                        ],
                    },
                )
            elif self.path.endswith("/context"):
                used = 5000 if compacted_calls else 64000
                self._send(200, {"usedTokens": used, "contextWindow": 200000})
            else:
                self._send(404, {})

        def do_POST(self) -> None:
            if self.path.endswith("/compact"):
                compacted_calls.append(self.path)
                self._send(200, {"ok": True})
            elif self.path.endswith("/wait"):
                self._send(200, {"done": True})
            else:
                self._send(404, {})

    class _LoopbackMockServer(ThreadingHTTPServer):
        def server_bind(self) -> None:
            # Avoid HTTPServer.server_bind's blocking reverse DNS lookup on loopback.
            socketserver.TCPServer.server_bind(self)
            host, port = self.server_address[:2]
            self.server_name = str(host)
            self.server_port = int(port)

    httpd = _LoopbackMockServer(("127.0.0.1", 0), _MockOpenCodeHandler)
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    opencode = AcpEngine("opencode", opencode_http_url=f"http://127.0.0.1:{port}")
    try:
        cfg = EngineConfig(
            engine="opencode",
            binary_override=str(script),
            cli_tool_policy="read_only",
            cwd=tmp_path,
            extra_env={"FAKE_ACP_MODE": "opencode"},
        )
        cat = opencode.list_models(cfg)
        assert cat.models[0].id == "openai/gpt-5"

        res = opencode.run_turn(cfg, EngineTurnRequest(prompt="Analyze cam phase"))
        assert res.context_usage is not None
        assert res.context_usage.used_tokens == 64000
        assert res.context_usage.source == "opencode_http_v2"

        comp = opencode.compact(cfg, thread_id=res.thread_id, current_usage=res.context_usage)
        assert comp.ok is True
        assert compacted_calls
        assert comp.after_usage is not None
        assert comp.after_usage.used_tokens == 5000
    finally:
        opencode.close()
        httpd.shutdown()
        httpd.server_close()


def test_cli_discovery_windows_helpers_and_unbounded_permission_wait(tmp_path):
    from nulz.agent import cli_discovery

    assert "opencode-cli" in cli_discovery.ENGINE_BINARIES["opencode"]
    custom_env = {"PATH": "/custom/bin"}
    aug = cli_discovery.augmented_path(custom_env)
    assert "/custom/bin" in aug
    # Non-Windows returns empty kwargs dict.
    if sys.platform != "win32":
        assert cli_discovery.win32_no_window_kwargs() == {}

    # Unbounded permission wait (timeout_s=None) resolves cleanly when cancelled.
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    store = SessionStore(tmp_path / "sessions")
    agent = ChatAgent(server, store=store)
    agent.set_interactive_permissions(True)
    from nulz.agent.engine import ToolPermissionRequest

    results: list[str] = []

    def _waiter() -> None:
        dec = agent.request_tool_permission(
            agent.active_session_id,
            ToolPermissionRequest(
                tool_name="run_command",
                title="Test wait without timeout",
                arguments_preview="echo hi",
            ),
            timeout_s=None,
        )
        results.append(dec.decision)

    t = threading.Thread(target=_waiter, daemon=True)
    t.start()
    time.sleep(0.05)
    assert t.is_alive()
    agent.cancel_all_permissions()
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert results == ["deny"]
    agent.close()


def _make_exec(path: Path, *, chmod_exec: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    if chmod_exec:
        path.chmod(0o755)
    return path


def test_cli_discovery_priority_ordering_and_cache_invalidation(tmp_path, monkeypatch):
    from nulz.agent import cli_discovery

    cli_discovery.invalidate_discovery_cache()

    manual_bin = _make_exec(tmp_path / "manual" / "claude")
    env_bin = _make_exec(tmp_path / "env_dir" / "claude")
    path_dir = tmp_path / "path_dir"
    path_bin = _make_exec(path_dir / "claude")
    xdg_bin_dir = tmp_path / "xdg_bin"
    xdg_bin = _make_exec(xdg_bin_dir / "claude")

    base_env = {
        "HOME": str(tmp_path / "home"),
        "PATH": str(path_dir),
        "XDG_BIN_HOME": str(xdg_bin_dir),
        "CLAUDE_BIN": str(env_bin),
    }

    # 1. Manual override wins over env/PATH/OS discovery without calling augmented_path.
    aug_calls: list[int] = []
    orig_aug = cli_discovery.augmented_path

    def _spy_aug(*args, **kwargs):
        aug_calls.append(1)
        return orig_aug(*args, **kwargs)

    monkeypatch.setattr(cli_discovery, "augmented_path", _spy_aug)
    r_manual = cli_discovery.resolve_engine_binary_info(
        "claude",
        configured_path=str(manual_bin),
        env=base_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_manual is not None
    assert Path(r_manual.path) == Path(manual_bin)
    assert r_manual.source == "manual"
    assert r_manual.source_label == "manual override"
    assert aug_calls == []

    # 1a. Symlink shims (Snap / Volta argv[0] dispatch) must NOT be dereferenced.
    shim_target = _make_exec(tmp_path / "manual" / "volta-shim")
    shim_link = tmp_path / "manual" / "claude-shim"
    shim_link.symlink_to(shim_target)
    r_shim = cli_discovery.resolve_engine_binary_info(
        "claude",
        configured_path=str(shim_link),
        env=base_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_shim is not None
    assert Path(r_shim.path) == shim_link
    assert r_shim.source == "manual"
    monkeypatch.setattr(cli_discovery, "augmented_path", orig_aug)

    # 1b. Explicit invalid manual override must NOT silently fall back to env/PATH
    # and must NOT invoke augmented_path() when a path separator is present.
    aug_calls.clear()
    monkeypatch.setattr(cli_discovery, "augmented_path", _spy_aug)
    r_bad_manual = cli_discovery.resolve_engine_binary_info(
        "claude",
        configured_path=str(tmp_path / "missing" / "claude"),
        env=base_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_bad_manual is None
    assert aug_calls == []

    # 1c. Non-executable file passed as manual override on POSIX is rejected.
    non_exec_file = _make_exec(tmp_path / "manual" / "claude_noexec", chmod_exec=False)
    non_exec_file.chmod(0o644)
    r_non_exec = cli_discovery.resolve_engine_binary_info(
        "claude",
        configured_path=str(non_exec_file),
        env=base_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_non_exec is None
    assert aug_calls == []
    monkeypatch.setattr(cli_discovery, "augmented_path", orig_aug)

    # 2. Env override wins over PATH and OS-native discovery.
    r_env = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_env is not None
    assert Path(r_env.path) == Path(env_bin)
    assert r_env.source == "env"

    # 2b. Bare command name in env/manual override must search PATH, never hijack via CWD.
    cwd_hijack_dir = tmp_path / "cwd_hijack"
    _make_exec(cwd_hijack_dir / "claude")
    monkeypatch.chdir(cwd_hijack_dir)
    r_bare_env = cli_discovery.resolve_engine_binary_info(
        "claude",
        env={**base_env, "CLAUDE_BIN": "claude"},
        platform="linux",
        linux_system_roots=(),
    )
    assert r_bare_env is not None
    assert Path(r_bare_env.path) == path_bin
    assert r_bare_env.source == "env"

    # 3b. Engine binary alias priority beats directory order (cursor-agent in later PATH dir
    # wins over generic 'agent' in earlier PATH dir).
    early_dir = tmp_path / "early_path"
    late_dir = tmp_path / "late_path"
    _make_exec(early_dir / "agent")
    late_cursor = _make_exec(late_dir / "cursor-agent")
    r_cursor_alias = cli_discovery.resolve_engine_binary_info(
        "cursor",
        env={"HOME": str(tmp_path / "home"), "PATH": f"{early_dir}:{late_dir}"},
        platform="linux",
        linux_system_roots=(),
    )
    assert r_cursor_alias is not None
    assert Path(r_cursor_alias.path) == late_cursor
    assert r_cursor_alias.source == "path"

    # 3. PATH wins over OS-native discovery when manual/env are unset.
    no_env_override = dict(base_env)
    no_env_override.pop("CLAUDE_BIN")
    r_path = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=no_env_override,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_path is not None
    assert Path(r_path.path) == path_bin
    assert r_path.source == "path"

    # 3c. Unreadable PATH entries raising PermissionError on stat must be skipped safely.
    unreadable_dir = tmp_path / "no_perm_dir"
    unreadable_dir.mkdir()
    orig_path_is_dir = Path.is_dir

    def _flaky_is_dir(self: Path) -> bool:
        if self == unreadable_dir:
            raise PermissionError("Access denied")
        return orig_path_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", _flaky_is_dir)
    r_after_perm = cli_discovery.resolve_engine_binary_info(
        "claude",
        env={**no_env_override, "PATH": f"{unreadable_dir}:{path_dir}"},
        platform="linux",
        linux_system_roots=(),
    )
    monkeypatch.setattr(Path, "is_dir", orig_path_is_dir)
    assert r_after_perm is not None
    assert Path(r_after_perm.path) == path_bin
    assert r_after_perm.source == "path"

    # 4. OS-native discovery resolves when PATH has no match.
    empty_path_env = dict(no_env_override, PATH="")
    r_xdg = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=empty_path_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_xdg is not None
    assert Path(r_xdg.path) == xdg_bin
    assert r_xdg.source == "linux_xdg"

    # 5. Deterministic cache + invalidation check using an isolated synthetic binary name.
    fresh_bin_dir = tmp_path / "fresh_path"
    fresh_bin_dir.mkdir()
    cache_env = {"HOME": str(tmp_path / "empty_home"), "PATH": str(fresh_bin_dir)}
    synth_engine = "vq_test_cached_cli"
    cli_discovery.invalidate_discovery_cache(synth_engine)
    first = cli_discovery.resolve_engine_binary_info(
        synth_engine,
        env=cache_env,
        platform="linux",
        use_cache=True,
    )
    assert first is None
    created = _make_exec(fresh_bin_dir / synth_engine)
    still_cached = cli_discovery.resolve_engine_binary_info(
        synth_engine,
        env=cache_env,
        platform="linux",
        use_cache=True,
    )
    assert still_cached is None
    cli_discovery.invalidate_discovery_cache(synth_engine)
    after_invalidate = cli_discovery.resolve_engine_binary_info(
        synth_engine,
        env=cache_env,
        platform="linux",
        use_cache=True,
    )
    assert after_invalidate is not None
    assert Path(after_invalidate.path) == created
    assert after_invalidate.source == "path"

    # 6. Concurrent invalidate_discovery_cache during an in-flight scan avoids stale poisoning.
    race_engine = "vq_test_race_cli"
    cli_discovery.invalidate_discovery_cache(race_engine)
    orig_uncached = cli_discovery._resolve_engine_binary_uncached
    calls = {"n": 0}

    def _stale_scan(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            cli_discovery.invalidate_discovery_cache(race_engine)
            return None
        return cli_discovery.ResolvedBinary(path=str(created), source="path")

    monkeypatch.setattr(cli_discovery, "_resolve_engine_binary_uncached", _stale_scan)
    assert (
        cli_discovery.resolve_engine_binary_info(
            race_engine, env=cache_env, platform="linux", use_cache=True
        )
        is None
    )
    fresh_after_race = cli_discovery.resolve_engine_binary_info(
        race_engine, env=cache_env, platform="linux", use_cache=True
    )
    monkeypatch.setattr(cli_discovery, "_resolve_engine_binary_uncached", orig_uncached)
    assert fresh_after_race is not None
    assert Path(fresh_after_race.path) == created
    cli_discovery.invalidate_discovery_cache()


def test_cli_discovery_windows_registry_where_pathext_and_apps(tmp_path, monkeypatch):
    from nulz.agent import cli_discovery

    local_app = tmp_path / "LocalAppData"
    app_data = tmp_path / "AppData"
    home = tmp_path / "Users" / "dev"
    base_env = {
        "PATH": "",
        "PATHEXT": ".CMD;.EXE;.BAT",
        "LOCALAPPDATA": str(local_app),
        "APPDATA": str(app_data),
        "USERPROFILE": str(home),
    }

    # 1. PATHEXT order respected in PATH (.CMD before .EXE when PATHEXT puts .CMD first).
    win_path_dir = tmp_path / "win_path"
    codex_cmd = _make_exec(win_path_dir / "codex.cmd", chmod_exec=False)
    _make_exec(win_path_dir / "codex.exe", chmod_exec=False)
    r_pathext = cli_discovery.resolve_engine_binary_info(
        "codex",
        env={**base_env, "PATH": str(win_path_dir)},
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_pathext is not None
    assert Path(r_pathext.path) == codex_cmd
    assert r_pathext.source == "path"

    # 2. Windows Registry App Paths / Uninstall with REG_EXPAND_SZ %LOCALAPPDATA% expansion.
    reg_agy_dir = local_app / "AntigravityInstall"
    reg_agy_exe = _make_exec(reg_agy_dir / "bin" / "agy.exe", chmod_exec=False)
    r_reg_dir = cli_discovery.resolve_engine_binary_info(
        "antigravity",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(
            dirs=("%LOCALAPPDATA%/AntigravityInstall",)
        ),
        where_runner=lambda _n, _e: (),
    )
    assert r_reg_dir is not None
    assert Path(r_reg_dir.path) == reg_agy_exe
    assert r_reg_dir.source == "windows_registry"

    # 2a. App Paths rejects capitalized GUI Claude.exe and relative paths, but accepts
    # lowercase stem with uppercase extension (claude.EXE).
    app_paths_dir = tmp_path / "AppPathsBin"
    _make_exec(app_paths_dir / "Claude.exe", chmod_exec=False)
    r_app_paths_gui = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(
            files=(str(app_paths_dir / "Claude.exe"), "claude.exe"),
            dirs=(".",),
        ),
        where_runner=lambda _n, _e: (),
    )
    assert r_app_paths_gui is None

    upper_ext_dir = tmp_path / "UpperExtBin"
    upper_claude = _make_exec(upper_ext_dir / "claude.EXE", chmod_exec=False)
    r_upper_ext = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(
            files=(str(upper_claude),)
        ),
        where_runner=lambda _n, _e: (),
    )
    assert r_upper_ext is not None
    assert Path(r_upper_ext.path) == upper_claude
    assert r_upper_ext.source == "windows_registry"

    # Explicit .cmd manual override succeeds even if PATHEXT only lists .EXE.
    explicit_cmd = _make_exec(tmp_path / "explicit_cmd" / "kimi.cmd", chmod_exec=False)
    r_explicit_cmd = cli_discovery.resolve_engine_binary_info(
        "kimi",
        configured_path=str(explicit_cmd),
        env={**base_env, "PATHEXT": ".EXE"},
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_explicit_cmd is not None
    assert Path(r_explicit_cmd.path) == explicit_cmd
    assert r_explicit_cmd.source == "manual"

    # 2b. Claude Desktop GUI folder (AnthropicClaude\claude.exe) is NOT treated as CLI,
    # Registry Uninstall root with capitalized Claude.exe is rejected by exact-case matching,
    # nested resources/opencode-cli.exe beats root OpenCode.exe, and Claude Desktop managed
    # CLI under APPDATA\Claude\claude-code\* uses natural version sorting (1.10.0 > 1.9.0).
    _make_exec(local_app / "AnthropicClaude" / "claude.exe", chmod_exec=False)
    reg_gui_claude_dir = tmp_path / "AnthropicClaudeApp"
    _make_exec(reg_gui_claude_dir / "Claude.exe", chmod_exec=False)
    r_claude_gui_ignored = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(
            dirs=(str(reg_gui_claude_dir),)
        ),
        where_runner=lambda _n, _e: (),
    )
    assert r_claude_gui_ignored is None

    reg_oc_dir = tmp_path / "OpenCodeInstall"
    _make_exec(reg_oc_dir / "OpenCode.exe", chmod_exec=False)
    reg_oc_cli = _make_exec(reg_oc_dir / "resources" / "opencode-cli.exe", chmod_exec=False)
    r_reg_oc = cli_discovery.resolve_engine_binary_info(
        "opencode",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(dirs=(str(reg_oc_dir),)),
        where_runner=lambda _n, _e: (),
    )
    assert r_reg_oc is not None
    assert Path(r_reg_oc.path) == reg_oc_cli
    assert r_reg_oc.source == "windows_registry"

    _make_exec(app_data / "Claude" / "claude-code" / "1.9.0" / "claude.exe", chmod_exec=False)
    managed_claude = _make_exec(
        app_data / "Claude" / "claude-code" / "1.10.0" / "claude.exe", chmod_exec=False
    )
    r_claude_managed = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_claude_managed is not None
    assert Path(r_claude_managed.path) == managed_claude
    assert r_claude_managed.source == "windows_known_dir"

    # 2c. Windows PATHEXT ignores non-CreateProcess scripts (.js/.vbs) and suffixless shims;
    # _clean_windows_registry_path strips MSI icon indexes; PROGRAMFILES matches case-insensitively.
    js_only_dir = tmp_path / "win_js_only"
    _make_exec(js_only_dir / "kimi.js", chmod_exec=False)
    _make_exec(js_only_dir / "kimi", chmod_exec=False)
    r_win_nonexec = cli_discovery.resolve_engine_binary_info(
        "kimi",
        env={**base_env, "PATH": str(js_only_dir), "PATHEXT": ".JS;.VBS;.CMD;.EXE"},
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_win_nonexec is None
    assert cli_discovery._clean_windows_registry_path('"C:\\App\\foo.exe,0"') == "C:\\App\\foo.exe"
    assert (
        cli_discovery._windows_display_icon_parent(
            "%LOCALAPPDATA%\\Programs\\OpenCode\\OpenCode.exe"
        )
        == "%LOCALAPPDATA%\\Programs\\OpenCode"
    )
    assert cli_discovery._windows_display_icon_parent("claude.exe") == ""
    assert cli_discovery._windows_display_icon_parent("%LOCALAPPDATA%") == ""
    pf_dir = tmp_path / "ProgFiles"
    pf_codex = _make_exec(pf_dir / "nodejs" / "codex.cmd", chmod_exec=False)
    r_pf = cli_discovery.resolve_engine_binary_info(
        "codex",
        env={**base_env, "PROGRAMFILES": str(pf_dir)},
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_pf is not None
    assert Path(r_pf.path) == pf_codex
    assert r_pf.source == "windows_known_dir"

    # 3. Windows where.exe ignores cwd matches when cwd is not on PATH, and uses no-window kwargs.
    cwd_fake_dir = tmp_path / "cwd_fake"
    cwd_fake_oc = _make_exec(cwd_fake_dir / "opencode.exe", chmod_exec=False)
    monkeypatch.chdir(cwd_fake_dir)
    r_where_cwd_ignored = cli_discovery.resolve_engine_binary_info(
        "opencode",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda name, _e: (str(cwd_fake_oc),) if name == "opencode" else (),
    )
    assert r_where_cwd_ignored is None

    where_bin = _make_exec(tmp_path / "where_dir" / "opencode.exe", chmod_exec=False)
    r_where = cli_discovery.resolve_engine_binary_info(
        "opencode",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda name, _e: (str(where_bin),) if name == "opencode" else (),
    )
    assert r_where is not None
    assert Path(r_where.path) == where_bin
    assert r_where.source == "windows_where"

    captured_kwargs: dict[str, object] = {}

    class _FakeCompleted:
        returncode = 0
        stdout = f"{where_bin}\n"

    def _fake_run(cmd, **kwargs):
        captured_kwargs["cmd"] = cmd
        captured_kwargs.update(kwargs)
        return _FakeCompleted()

    monkeypatch.setattr(cli_discovery.subprocess, "run", _fake_run)
    monkeypatch.setattr(
        cli_discovery,
        "win32_no_window_kwargs",
        lambda **_kw: {"creationflags": 0x08000000},
    )
    found_lines = cli_discovery._run_windows_where("opencode", base_env)
    assert found_lines == (str(where_bin),)
    assert captured_kwargs["cmd"] == ["where.exe", "opencode"]
    assert captured_kwargs["creationflags"] == 0x08000000
    assert captured_kwargs["errors"] == "replace"
    assert captured_kwargs["stdin"] is cli_discovery.subprocess.DEVNULL

    # 4. %LOCALAPPDATA%\Microsoft\WindowsApps resolution.
    winapps_claude = _make_exec(
        local_app / "Microsoft" / "WindowsApps" / "claude.exe", chmod_exec=False
    )
    r_winapps = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_winapps is not None
    assert Path(r_winapps.path) == winapps_claude
    assert r_winapps.source == "windows_apps"

    # 5. Desktop resource directory fallback (OpenCode desktop resources).
    desktop_oc = _make_exec(
        local_app / "Programs" / "ai.opencode.desktop" / "resources" / "opencode-cli.exe",
        chmod_exec=False,
    )
    r_desktop = cli_discovery.resolve_engine_binary_info(
        "opencode",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_desktop is not None
    assert Path(r_desktop.path) == desktop_oc
    assert r_desktop.source == "windows_known_dir"

    # 6. Negative fallback when missing everywhere on Windows.
    r_missing = cli_discovery.resolve_engine_binary_info(
        "kimi",
        configured_path=str(tmp_path / "does-not-exist" / "kimi.exe"),
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_missing is None


def test_cli_discovery_macos_app_bundles_login_shell_and_linux_xdg(tmp_path):
    from nulz.agent import cli_discovery

    # --- macOS ---
    mac_home = tmp_path / "mac_home"
    apps_dir = tmp_path / "Applications"
    agy_bundle_bin = _make_exec(
        apps_dir / "Antigravity.app" / "Contents" / "Resources" / "app" / "bin" / "agy"
    )
    oc_bundle_bin = _make_exec(apps_dir / "OpenCode.app" / "Contents" / "MacOS" / "opencode-cli")
    # GUI binary with capital C must NOT match lowercase `claude` even on case-insensitive APFS.
    _make_exec(apps_dir / "Claude.app" / "Contents" / "MacOS" / "Claude")

    mac_env = {"HOME": str(mac_home), "PATH": ""}
    r_agy = cli_discovery.resolve_engine_binary_info(
        "antigravity",
        env=mac_env,
        platform="darwin",
        macos_app_roots=(apps_dir,),
        macos_system_roots=(),
        macos_login_path="",
    )
    assert r_agy is not None
    assert Path(r_agy.path) == agy_bundle_bin
    assert r_agy.source == "macos_app"

    r_oc = cli_discovery.resolve_engine_binary_info(
        "opencode",
        env=mac_env,
        platform="darwin",
        macos_app_roots=(apps_dir,),
        macos_system_roots=(),
        macos_login_path="",
    )
    assert r_oc is not None
    assert Path(r_oc.path) == oc_bundle_bin
    assert r_oc.source == "macos_app"

    # Capitalized GUI binary in Claude.app/Contents/MacOS/Claude must be rejected.
    r_claude_gui_only = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=mac_env,
        platform="darwin",
        macos_app_roots=(apps_dir,),
        macos_system_roots=(),
        macos_login_path="",
    )
    assert r_claude_gui_only is None

    # Login-shell PATH snapshot wins over .app bundle on macOS.
    login_dir = tmp_path / "mac_login_bin"
    login_codex = _make_exec(login_dir / "codex")
    r_login = cli_discovery.resolve_engine_binary_info(
        "codex",
        env=mac_env,
        platform="darwin",
        macos_app_roots=(apps_dir,),
        macos_system_roots=(),
        macos_login_path=str(login_dir),
    )
    assert r_login is not None
    assert Path(r_login.path) == login_codex
    assert r_login.source == "login_shell_path"

    # Login-shell output extraction ignores noisy profile banners; fish shell joins $PATH with ':'.
    noisy = (
        "Welcome banner\n"
        f"{cli_discovery._LOGIN_PATH_START}/opt/homebrew/bin:/usr/bin{cli_discovery._LOGIN_PATH_END}\n"
        "trailing\n"
    )
    assert cli_discovery._extract_login_path_output(noisy) == "/opt/homebrew/bin:/usr/bin"
    fish_cmd = cli_discovery._macos_login_path_command("/opt/homebrew/bin/fish")
    assert fish_cmd[0].endswith("fish") and "string join :" in fish_cmd[-1]
    assert cli_discovery._macos_login_path_command("/opt/homebrew/bin/nu")[0] == "/bin/zsh"

    # --- Linux XDG / Snap / Flatpak / Linuxbrew ---
    lin_home = tmp_path / "lin_home"
    snap_bin = tmp_path / "snap_bin"
    flatpak_bin = tmp_path / "flatpak_bin"
    brew_bin = tmp_path / "linuxbrew_bin"
    xdg_data = tmp_path / "xdg_data"
    oc_xdg = _make_exec(xdg_data / "opencode" / "bin" / "opencode")
    codex_snap = _make_exec(snap_bin / "codex")
    agy_brew = _make_exec(brew_bin / "agy")

    lin_env = {
        "HOME": str(lin_home),
        "PATH": "",
        "XDG_DATA_HOME": str(xdg_data),
        "XDG_DATA_DIRS": "",
    }
    sys_roots = (snap_bin, flatpak_bin, brew_bin)

    r_lin_oc = cli_discovery.resolve_engine_binary_info(
        "opencode", env=lin_env, platform="linux", linux_system_roots=sys_roots
    )
    assert r_lin_oc is not None
    assert Path(r_lin_oc.path) == oc_xdg
    assert r_lin_oc.source == "linux_xdg"

    r_lin_codex = cli_discovery.resolve_engine_binary_info(
        "codex", env=lin_env, platform="linux", linux_system_roots=sys_roots
    )
    assert r_lin_codex is not None
    assert Path(r_lin_codex.path) == codex_snap
    assert r_lin_codex.source == "linux_xdg"

    r_lin_agy = cli_discovery.resolve_engine_binary_info(
        "antigravity", env=lin_env, platform="linux", linux_system_roots=sys_roots
    )
    assert r_lin_agy is not None
    assert Path(r_lin_agy.path) == agy_brew
    assert r_lin_agy.source == "linux_xdg"

    # Negative fallback on Linux.
    r_lin_missing = cli_discovery.resolve_engine_binary_info(
        "kimi", env=lin_env, platform="linux", linux_system_roots=sys_roots
    )
    assert r_lin_missing is None
    # Empty engine name must not synthesize `<XDG_DATA_HOME>/bin`.
    empty_eng_dirs = cli_discovery._linux_xdg_and_shim_dirs("", lin_env, system_roots=sys_roots)
    assert (xdg_data / "bin") not in empty_eng_dirs


def test_chat_agent_load_models_cache_isolated_by_binary_override(tmp_path):
    from nulz.agent.types import ModelCatalog, ModelOption

    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    store = SessionStore(tmp_path / "sessions")
    calls: list[str] = []

    class _ProbeEngine:
        def __init__(self, engine_name: str) -> None:
            self.engine_name = engine_name
            self.closed = False

        def list_models(self, config):
            calls.append(config.binary_override)
            tag = config.binary_override or "default"
            return ModelCatalog(
                engine=self.engine_name,
                models=(ModelOption(id=f"m-{tag}", name=f"Model {tag}"),),
                default_model=f"m-{tag}",
                binary_path=tag,
                binary_source="manual" if config.binary_override else "path",
            )

        def run_turn(self, config, request, callbacks=None):
            del config, request, callbacks
            raise NotImplementedError

        def compact(
            self,
            config,
            *,
            thread_id,
            mcp_servers=(),
            system_prompt="",
            current_usage=None,
            is_cancelled=None,
        ):
            del config, thread_id, mcp_servers, system_prompt, current_usage, is_cancelled
            raise NotImplementedError

        def cancel(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    agent = ChatAgent(server, store=store, engine_factory=_ProbeEngine)
    try:
        c_def = agent.load_models(engine_name="codex", force=False)
        assert c_def.default_model == "m-default"

        # Previewing an alternate binary_override must NOT poison the default cache entry.
        c_alt = agent.load_models(engine_name="codex", binary_override="/alt/v2/codex", force=True)
        assert c_alt.default_model == "m-/alt/v2/codex"

        c_def_again = agent.load_models(engine_name="codex", force=False)
        assert c_def_again.default_model == "m-default"

        # Distinct binary overrides resolve independently even when force=False.
        c_v3 = agent.load_models(engine_name="codex", binary_override="/alt/v3/codex", force=False)
        assert c_v3.default_model == "m-/alt/v3/codex"
        assert calls == ["", "/alt/v2/codex", "/alt/v3/codex"]
    finally:
        agent.close()
        server.stop()


def test_base_system_prompt_encodes_diagnostic_and_mcp_first_guidance() -> None:
    from nulz.agent.system_prompt import BASE_SYSTEM_PROMPT, build_system_prompt

    prompt = build_system_prompt(prompt_fragments=())
    assert BASE_SYSTEM_PROMPT.strip() in prompt
    low = prompt.lower()

    # Rely on inline confirmation card instead of redundant text confirmations for read-only probes.
    assert "send_can_frames" in prompt
    assert "inline confirmation card" in low
    assert "redundant plain-text confirmation" in low

    # Do not interleave slow web searches with send_can_frames / monitor_can_bus capture.
    assert "monitor_can_bus" in prompt
    assert "expect_response" in prompt
    assert "web search" in low
    assert "ring-buffer eviction" in low

    # Explicitly tag unverified / cross-model diagnostic identifiers.
    assert "iolid" in low
    assert "unverified" in low
    assert "cross-model" in low or "cross-platform" in low

    # Prefer native Studio MCP tools over ad-hoc shell/script fallbacks.
    assert "prefer native" in low
    assert "shell" in low
    assert "script" in low
