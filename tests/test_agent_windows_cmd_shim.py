"""Tests for Windows Node.js .cmd shim unwrapping and multi-line argument safety."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Any

import pytest

from nulz.agent import (
    BASE_SYSTEM_PROMPT,
    AcpEngine,
    ClaudeEngine,
    CodexEngine,
    EngineConfig,
    EngineError,
    EngineTurnRequest,
    McpServerEndpoint,
    OpenCodeHttpHelper,
    cli_discovery,
    cli_windows,
)

if TYPE_CHECKING:
    from pathlib import Path

_NPM_CLAUDE_CMD_TEMPLATE = (
    "@ECHO off\n"
    "GOTO start\n"
    ":find_dp0\n"
    "SET dp0=%~dp0\n"
    "EXIT /b\n"
    ":start\n"
    "SETLOCAL\n"
    "CALL :find_dp0\n"
    "\n"
    'IF EXIST "%dp0%\\node.exe" (\n'
    '  SET "_prog=%dp0%\\node.exe"\n'
    ") ELSE (\n"
    '  SET "_prog=node"\n'
    "  SET PATHEXT=%PATHEXT:;.JS;=;%\n"
    ")\n"
    "\n"
    "endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "
    '"%_prog%"  "%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\n'
)

_CLASSIC_NPM_CMD_TEMPLATE = """\
@IF EXIST "%~dp0\\node.exe" (
  "%~dp0\\node.exe"  "%~dp0\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*
) ELSE (
  @SETLOCAL
  @SET PATHEXT=%PATHEXT:;.JS;=;%
  node  "%~dp0\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*
)
"""


def _make_npm_claude_layout(root: Path, *, with_sibling_node: bool = False) -> tuple[Path, Path]:
    npm_dir = root / "npm"
    cli_js = npm_dir / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    cli_js.parent.mkdir(parents=True)
    cli_js.write_text("console.log('ok');\n", encoding="utf-8")
    shim = npm_dir / "claude.cmd"
    shim.write_text(_NPM_CLAUDE_CMD_TEMPLATE.replace("\n", "\r\n"), encoding="utf-8")
    if with_sibling_node:
        (npm_dir / "node.exe").write_bytes(b"")
    return shim, cli_js


class _FakeProc:
    def __init__(self, stdout_lines: list[bytes] | None = None, returncode: int = 0) -> None:
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO(b"".join(stdout_lines or []))
        self.stderr = io.BytesIO(b"")
        self.returncode: int | None = returncode
        self.pid = 12345

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return 0 if self.returncode is None else self.returncode


def test_unwrap_standard_npm_cmd_shim_preserves_multiline_prompt(tmp_path):
    shim, cli_js = _make_npm_claude_layout(tmp_path)
    node_dir = tmp_path / "node-bin"
    node_dir.mkdir()
    node_exe = node_dir / "node.exe"
    node_exe.write_bytes(b"")

    env = {"PATH": str(node_dir), "COMSPEC": r"C:\Windows\System32\cmd.exe"}
    args = ["--input-format", "stream-json", "--append-system-prompt", BASE_SYSTEM_PROMPT]
    cmd = cli_discovery.build_cli_command(str(shim), args, env=env, platform="win32")

    assert cmd == [str(node_exe), str(cli_js), *args]
    assert cli_discovery.is_windows_cmd_wrapper_command(cmd, platform="win32") is False
    assert cli_discovery.command_has_cmd_unsafe_args(cmd, platform="win32") is False
    assert cmd[-1] == BASE_SYSTEM_PROMPT


def test_unwrap_classic_npm_cmd_shim(tmp_path):
    npm_dir = tmp_path / "npm"
    cli_js = npm_dir / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    cli_js.parent.mkdir(parents=True)
    cli_js.write_text("", encoding="utf-8")
    shim = npm_dir / "claude.cmd"
    shim.write_text(_CLASSIC_NPM_CMD_TEMPLATE, encoding="utf-8")
    node_exe = npm_dir / "node.exe"
    node_exe.write_bytes(b"")

    unwrapped = cli_windows.unwrap_windows_node_cmd_shim(shim, env={})
    assert unwrapped == [str(node_exe), str(cli_js)]


def test_sibling_node_exe_takes_precedence_over_path(tmp_path):
    shim, cli_js = _make_npm_claude_layout(tmp_path, with_sibling_node=True)
    sibling_node = shim.parent / "node.exe"
    other_bin = tmp_path / "other-bin"
    other_bin.mkdir()
    (other_bin / "node.exe").write_bytes(b"")

    unwrapped = cli_windows.unwrap_windows_node_cmd_shim(
        shim,
        env={"PATH": str(other_bin)},
        search_dirs=[other_bin],
    )
    assert unwrapped == [str(sibling_node), str(cli_js)]


def test_node_exe_resolution_uses_known_program_files_and_ignores_node_cmd(tmp_path):
    shim, cli_js = _make_npm_claude_layout(tmp_path)
    cmd_only_dir = tmp_path / "cmd-only"
    cmd_only_dir.mkdir()
    (cmd_only_dir / "node.cmd").write_text("@echo off\r\n", encoding="utf-8")
    (cmd_only_dir / "node.bat").write_text("@echo off\r\n", encoding="utf-8")

    # With only node.cmd/node.bat on PATH and no ProgramFiles nodejs, unwrap must fail.
    fallback = cli_discovery.build_cli_command(
        str(shim),
        ["--version"],
        env={"PATH": str(cmd_only_dir), "ComSpec": r"C:\Windows\System32\cmd.exe"},
        platform="win32",
    )
    assert fallback == [r"C:\Windows\System32\cmd.exe", "/c", str(shim), "--version"]

    # With ProgramFiles/nodejs/node.exe present, unwrap finds node.exe and ignores node.cmd.
    pf_dir = tmp_path / "Program Files"
    nodejs_dir = pf_dir / "nodejs"
    nodejs_dir.mkdir(parents=True)
    pf_node = nodejs_dir / "node.exe"
    pf_node.write_bytes(b"")

    cmd = cli_discovery.build_cli_command(
        str(shim),
        ["--version"],
        env={"PATH": str(cmd_only_dir), "ProgramFiles": str(pf_dir)},
        platform="win32",
    )
    assert cmd == [str(pf_node), str(cli_js), "--version"]


@pytest.mark.parametrize(
    ("shim_body", "script_name", "expected_flags"),
    [
        ('@echo off\r\nnode "%~dp0\\dist\\cli.mjs" %*\r\n', "dist/cli.mjs", []),
        (
            '@node --no-deprecation --max-old-space-size=4096 "%~dp0\\cli.cjs" %*\r\n',
            "cli.cjs",
            ["--no-deprecation", "--max-old-space-size=4096"],
        ),
        (
            '@"%dp0%\\node.exe" "%dp0%\\my app\\cli.js" %*\r\n',
            "my app/cli.js",
            [],
        ),
        (
            'node.exe -r "%~dp0\\noop.js"\r\n',
            None,
            None,
        ),
    ],
)
def test_direct_node_wrappers_and_safe_flags(tmp_path, shim_body, script_name, expected_flags):
    shim = tmp_path / "tool.cmd"
    shim.write_text(shim_body, encoding="utf-8")
    node_exe = tmp_path / "node.exe"
    node_exe.write_bytes(b"")
    if script_name is not None:
        script_path = tmp_path / script_name
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text("", encoding="utf-8")
        assert cli_windows.unwrap_windows_node_cmd_shim(shim, env={}) == [
            str(node_exe),
            *expected_flags,
            str(script_path),
        ]
    else:
        assert cli_windows.unwrap_windows_node_cmd_shim(shim, env={}) is None


@pytest.mark.parametrize(
    "shim_content",
    [
        # Non-Node _prog binding
        (
            '@ECHO off\r\nSET "_prog=python"\r\n'
            "endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "
            '"%_prog%" "%dp0%\\cli.js" %*\r\n'
        ),
        # Unbound %_prog%
        '@ECHO off\r\n"%_prog%" "%dp0%\\cli.js" %*\r\n',
        # Direct non-Node command
        '@echo off\r\npython "%~dp0\\cli.js" %*\r\n',
        # Missing %*
        '@echo off\r\nnode "%~dp0\\cli.js"\r\n',
        # Extra token after %*
        '@echo off\r\nnode "%~dp0\\cli.js" %* --extra\r\n',
        # Chained command after %*
        '@echo off\r\nnode "%~dp0\\cli.js" %* & echo done\r\n',
        # Chained custom command before node
        '@echo off\r\ncall "%~dp0\\prep.cmd" & node "%~dp0\\cli.js" %*\r\n',
        # %1 instead of %*
        '@echo off\r\nnode "%~dp0\\cli.js" %1\r\n',
        # Missing target script
        '@echo off\r\nnode "%~dp0\\missing.js" %*\r\n',
        # Non-JS extension
        '@echo off\r\nnode "%~dp0\\cli.py" %*\r\n',
        # Unexpanded env var in script path
        '@echo off\r\nnode "%~dp0\\%SUBDIR%\\cli.js" %*\r\n',
        # Absolute script path instead of %dp0%/%~dp0
        '@echo off\r\nnode "C:\\tools\\cli.js" %*\r\n',
        # Unsafe Node flag containing env var or metacharacter
        '@echo off\r\nnode --flag=%FOO% "%~dp0\\cli.js" %*\r\n',
        '@echo off\r\nnode --flag=a&b "%~dp0\\cli.js" %*\r\n',
        '@echo off\r\nnode --require ./preload.js "%~dp0\\cli.js" %*\r\n',
        # Custom SET environment mutation
        '@echo off\r\nSET CUSTOM_VAR=1\r\nnode "%~dp0\\cli.js" %*\r\n',
        # Environment-mutating pnpm-style shim with NODE_PATH
        (
            '@ECHO off\r\nSETLOCAL\r\nSET "NODE_PATH=%~dp0\\node_modules"\r\n'
            'node "%~dp0\\cli.js" %*\r\nexit /b %errorlevel%\r\n'
        ),
        # Mismatched dp0 assignment
        '@echo off\r\nSET dp0=C:\\other\r\nnode "%dp0%\\cli.js" %*\r\n',
        # Mismatched IF/ELSE execution lines
        (
            '@IF EXIST "%~dp0\\node.exe" (\r\n'
            '  "%~dp0\\node.exe" --no-deprecation "%~dp0\\cli.js" %*\r\n'
            ") ELSE (\r\n"
            '  node "%~dp0\\cli.js" %*\r\n'
            ")\r\n"
        ),
        # Oversized shim (> 16 KiB)
        ("@echo off\r\n" + ("REM padding\r\n" * 1600) + 'node "%~dp0\\cli.js" %*\r\n'),
    ],
)
def test_rejects_unsupported_or_unsafe_cmd_shims(tmp_path, shim_content):
    (tmp_path / "cli.js").write_text("", encoding="utf-8")
    (tmp_path / "cli.py").write_text("", encoding="utf-8")
    (tmp_path / "node.exe").write_bytes(b"")
    shim = tmp_path / "wrapper.cmd"
    shim.write_text(shim_content, encoding="utf-8")

    assert cli_windows.unwrap_windows_node_cmd_shim(shim, env={}) is None
    fallback = cli_discovery.build_cli_command(
        str(shim),
        ["--append-system-prompt", "line1\nline2"],
        env={"COMSPEC": r"C:\Windows\System32\cmd.exe"},
        platform="win32",
    )
    assert fallback == [
        r"C:\Windows\System32\cmd.exe",
        "/c",
        str(shim),
        "--append-system-prompt",
        "line1\nline2",
    ]


def test_rejects_binary_and_directory_shim_paths(tmp_path):
    (tmp_path / "node.exe").write_bytes(b"")
    assert cli_windows.unwrap_windows_node_cmd_shim(tmp_path, env={}) is None
    binary_shim = tmp_path / "nul.cmd"
    binary_shim.write_bytes(b'node "%~dp0\\cli.js" %*\x00')
    assert cli_windows.unwrap_windows_node_cmd_shim(binary_shim, env={}) is None


def test_cmd_wrapper_and_unsafe_args_helpers_handle_windows_paths_on_posix():
    wrapped = [
        r"C:\Windows\System32\cmd.exe",
        "/c",
        r"C:\Users\dev\AppData\Roaming\npm\claude.cmd",
        "--append-system-prompt",
        "line1\nline2",
    ]
    assert cli_discovery.is_windows_cmd_wrapper_command(wrapped, platform="win32") is True
    assert cli_discovery.command_has_cmd_unsafe_args(wrapped, platform="win32") is True
    assert cli_discovery.is_windows_cmd_wrapper_command(wrapped, platform="linux") is False
    assert cli_discovery.command_has_cmd_unsafe_args(wrapped, platform="linux") is False

    cr_wrapped = [r"C:\Windows\System32\cmd", "/C", r"C:\npm\claude.cmd", "a\rb"]
    assert cli_discovery.command_has_cmd_unsafe_args(cr_wrapped, platform="win32") is True

    safe_wrapped = [r"C:\Windows\System32\cmd.exe", "/c", r"C:\npm\claude.cmd", "--version"]
    assert cli_discovery.is_windows_cmd_wrapper_command(safe_wrapped, platform="win32") is True
    assert cli_discovery.command_has_cmd_unsafe_args(safe_wrapped, platform="win32") is False

    direct_node = [r"C:\Program Files\nodejs\node.exe", r"C:\npm\cli.js", "line1\nline2"]
    assert cli_discovery.is_windows_cmd_wrapper_command(direct_node, platform="win32") is False
    assert cli_discovery.command_has_cmd_unsafe_args(direct_node, platform="win32") is False

    assert (
        cli_discovery.is_windows_cmd_wrapper_command(
            [r"C:\Windows\System32\cmd.exe", "/k", r"C:\npm\claude.cmd"],
            platform="win32",
        )
        is False
    )


def test_claude_engine_unwraps_npm_cmd_shim_on_simulated_win32(tmp_path, monkeypatch):
    shim, cli_js = _make_npm_claude_layout(tmp_path, with_sibling_node=True)
    sibling_node = shim.parent / "node.exe"
    spawned: list[list[str]] = []

    def _fake_spawn(cmd, *, cwd=None, env=None):
        spawned.append(list(cmd))
        return _FakeProc([b'{"type":"result","result":"ok","session_id":"s-1"}\n'])

    monkeypatch.setattr(cli_discovery.sys, "platform", "win32")
    monkeypatch.setattr(
        "nulz.agent.claude_engine.resolve_engine_binary",
        lambda *_a, **_kw: str(shim),
    )
    monkeypatch.setattr("nulz.agent.claude_engine.spawn_cli_process", _fake_spawn)
    monkeypatch.setattr("nulz.agent.claude_engine.terminate_process_tree", lambda *_a, **_kw: None)

    engine = ClaudeEngine()
    res = engine.run_turn(
        EngineConfig(engine="claude", binary_override=str(shim), cwd=tmp_path),
        EngineTurnRequest(prompt="hello", system_prompt=BASE_SYSTEM_PROMPT),
    )
    assert res.text == "ok"
    assert len(spawned) == 1
    cmd = spawned[0]
    assert cmd[0] == str(sibling_node)
    assert cmd[1] == str(cli_js)
    assert "cmd.exe" not in cmd[0].lower()
    idx = cmd.index("--append-system-prompt")
    assert cmd[idx + 1] == BASE_SYSTEM_PROMPT


def test_claude_engine_fails_fast_and_cleans_mcp_file_for_unwrapped_cmd(tmp_path, monkeypatch):
    shim = tmp_path / "claude.cmd"
    shim.write_text('@echo off\r\n"C:\\custom\\wrapper.exe" %*\r\n', encoding="utf-8")
    spawn_called = False
    created_paths: list[Path] = []
    real_write_mcp = __import__(
        "nulz.agent.claude_engine", fromlist=["_write_mcp_config_file"]
    )._write_mcp_config_file

    def _tracking_write_mcp(servers):
        path, cleanup = real_write_mcp(servers)
        created_paths.append(path)
        return path, cleanup

    def _fake_spawn(cmd, *, cwd=None, env=None):
        nonlocal spawn_called
        spawn_called = True
        return _FakeProc()

    monkeypatch.setattr(cli_discovery.sys, "platform", "win32")
    monkeypatch.setattr(
        "nulz.agent.claude_engine.resolve_engine_binary",
        lambda *_a, **_kw: str(shim),
    )
    monkeypatch.setattr("nulz.agent.claude_engine._write_mcp_config_file", _tracking_write_mcp)
    monkeypatch.setattr("nulz.agent.claude_engine.spawn_cli_process", _fake_spawn)

    engine = ClaudeEngine()
    with pytest.raises(EngineError) as exc_info:
        engine.run_turn(
            EngineConfig(engine="claude", binary_override=str(shim), cwd=tmp_path),
            EngineTurnRequest(
                prompt="hello",
                system_prompt="Line 1\nLine 2",
                mcp_servers=(McpServerEndpoint("nulz", "http://127.0.0.1:4000/mcp", "tok"),),
            ),
        )
    msg = str(exc_info.value)
    assert ".cmd/.bat" in msg
    assert "unsupported" in msg
    assert "claude.exe" in msg
    assert "node.exe" in msg
    assert spawn_called is False
    assert len(created_paths) == 1
    assert not created_paths[0].exists()


def test_claude_engine_allows_unwrapped_cmd_when_system_prompt_is_empty(tmp_path, monkeypatch):
    shim = tmp_path / "claude.cmd"
    shim.write_text('@echo off\r\n"C:\\custom\\wrapper.exe" %*\r\n', encoding="utf-8")
    spawned: list[list[str]] = []

    def _fake_spawn(cmd, *, cwd=None, env=None):
        spawned.append(list(cmd))
        return _FakeProc([b'{"type":"result","result":"title","session_id":"s-2"}\n'])

    monkeypatch.setattr(cli_discovery.sys, "platform", "win32")
    monkeypatch.setattr(
        "nulz.agent.claude_engine.resolve_engine_binary",
        lambda *_a, **_kw: str(shim),
    )
    monkeypatch.setattr("nulz.agent.claude_engine.spawn_cli_process", _fake_spawn)
    monkeypatch.setattr("nulz.agent.claude_engine.terminate_process_tree", lambda *_a, **_kw: None)

    engine = ClaudeEngine()
    res = engine.run_turn(
        EngineConfig(engine="claude", binary_override=str(shim), cwd=tmp_path),
        EngineTurnRequest(prompt="short title request", system_prompt=""),
    )
    assert res.text == "title"
    assert len(spawned) == 1
    assert cli_discovery.is_windows_cmd_wrapper_command(spawned[0], platform="win32") is True


def test_engines_forward_subprocess_env_to_build_cli_command(tmp_path, monkeypatch):
    seen_envs: list[dict[str, str] | None] = []
    marker_env = {"PATH": str(tmp_path), "EXTRA_MARKER": "1"}

    def _fake_build_env(*, extra_env=None, base_env=None):
        return dict(marker_env)

    def _fake_build_cmd(binary, args, *, env=None, platform=None):
        seen_envs.append(dict(env) if env is not None else None)
        return [str(binary), *args]

    class _DummyRpc:
        def __init__(self, proc: Any, *, name: str) -> None:
            self.alive = True

        def request(self, method: str, params: dict[str, Any], timeout_s: float = 20.0) -> Any:
            return {}

        def notify(self, method: str, params: dict[str, Any]) -> None:
            return None

        def close(self) -> None:
            return None

    fake_resolved = cli_discovery.ResolvedBinary(path=str(tmp_path / "cli.cmd"), source="manual")

    # ClaudeEngine.list_models
    monkeypatch.setattr(
        "nulz.agent.claude_engine.resolve_engine_binary_info", lambda *_a, **_kw: fake_resolved
    )
    monkeypatch.setattr("nulz.agent.claude_engine.build_subprocess_env", _fake_build_env)
    monkeypatch.setattr("nulz.agent.claude_engine.build_cli_command", _fake_build_cmd)
    monkeypatch.setattr(
        "nulz.agent.claude_engine.spawn_cli_process", lambda *_a, **_kw: _FakeProc()
    )
    monkeypatch.setattr("nulz.agent.claude_engine.terminate_process_tree", lambda *_a, **_kw: None)
    ClaudeEngine().list_models(EngineConfig(engine="claude", cwd=tmp_path))

    # AcpEngine._ensure_client
    monkeypatch.setattr(
        "nulz.agent.acp_engine.resolve_engine_binary_info", lambda *_a, **_kw: fake_resolved
    )
    monkeypatch.setattr("nulz.agent.acp_engine.build_subprocess_env", _fake_build_env)
    monkeypatch.setattr("nulz.agent.acp_engine.build_cli_command", _fake_build_cmd)
    monkeypatch.setattr("nulz.agent.acp_engine.spawn_cli_process", lambda *_a, **_kw: _FakeProc())
    monkeypatch.setattr("nulz.agent.acp_engine.StdioJsonRpcClient", _DummyRpc)
    acp = AcpEngine("antigravity")
    acp._ensure_client(EngineConfig(engine="antigravity", cwd=tmp_path))
    acp.close()

    # CodexEngine._ensure_client
    monkeypatch.setattr(
        "nulz.agent.codex_engine.resolve_engine_binary_info", lambda *_a, **_kw: fake_resolved
    )
    monkeypatch.setattr("nulz.agent.codex_engine.build_subprocess_env", _fake_build_env)
    monkeypatch.setattr("nulz.agent.codex_engine.build_cli_command", _fake_build_cmd)
    monkeypatch.setattr("nulz.agent.codex_engine.spawn_cli_process", lambda *_a, **_kw: _FakeProc())
    monkeypatch.setattr("nulz.agent.codex_engine.StdioJsonRpcClient", _DummyRpc)
    codex = CodexEngine(user_codex_home=tmp_path)
    codex._ensure_client(EngineConfig(engine="codex", cwd=tmp_path), ())
    codex.close()

    # OpenCodeHttpHelper.ensure_started
    monkeypatch.setattr("nulz.agent.opencode_context.build_subprocess_env", _fake_build_env)
    monkeypatch.setattr("nulz.agent.opencode_context.build_cli_command", _fake_build_cmd)
    monkeypatch.setattr(
        "nulz.agent.opencode_context.spawn_cli_process",
        lambda *_a, **_kw: _FakeProc([b"http://127.0.0.1:41234\n"]),
    )
    monkeypatch.setattr(
        "nulz.agent.opencode_context.terminate_process_tree", lambda *_a, **_kw: None
    )
    helper = OpenCodeHttpHelper()
    assert (
        helper.ensure_started(str(tmp_path / "opencode.cmd"), cwd=tmp_path, timeout_s=2.0)
        == "http://127.0.0.1:41234"
    )
    helper.close()

    assert seen_envs == [marker_env, marker_env, marker_env, marker_env]
