"""Discovery of agent helpers bundled with desktop applications."""

from pathlib import Path

import pytest

from nulz.agent import cli_discovery, cli_windows


def _helper(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    path.chmod(0o755)
    return path


def test_windows_store_update_and_overrides(tmp_path, monkeypatch):
    roots = [tmp_path / "OpenAI.Codex_1"]
    monkeypatch.setattr(cli_windows, "_package_roots", lambda family: roots)
    monkeypatch.setattr(cli_discovery, "_run_windows_where", lambda *_: ())
    monkeypatch.setattr(
        cli_discovery,
        "_default_windows_registry_reader",
        lambda *_: cli_discovery.WindowsRegistryHint(),
    )
    env = {"USERPROFILE": str(tmp_path), "PATH": ""}

    def resolve(path=""):
        return cli_discovery.resolve_engine_binary_info(
            "codex", platform="win32", env=env, configured_path=path
        )

    _helper(roots[0] / "app/Codex.exe")
    assert resolve() is None
    first = _helper(roots[0] / "app/resources/codex.exe")
    cli_discovery.invalidate_discovery_cache("codex")
    assert resolve() == cli_discovery.ResolvedBinary(str(first), "windows_package")
    first.unlink()
    roots.insert(0, tmp_path / "OpenAI.Codex_2")
    updated = _helper(roots[0] / "app/resources/codex.exe")
    assert resolve().path == str(updated)
    assert resolve(str(tmp_path / "missing.exe")) is None
    standalone = _helper(tmp_path / "bin/codex.exe")
    env["PATH"] = str(standalone.parent)
    assert resolve().source == "path"
    env["CODEX_BIN"] = str(updated)
    assert resolve().source == "env"
    assert resolve(str(standalone)).source == "manual"
    cli_discovery.invalidate_discovery_cache("codex")


@pytest.mark.parametrize("prefix", ["ProgramFiles", "LOCALAPPDATA"])
def test_windows_desktop_resources(tmp_path, prefix):
    root = tmp_path if prefix == "ProgramFiles" else tmp_path / "Programs"
    helper = _helper(root / "Codex/resources/codex.exe")
    resolved = cli_discovery.resolve_engine_binary_info(
        "codex",
        platform="win32",
        env={prefix: str(tmp_path), "USERPROFILE": str(tmp_path)},
        registry_reader=lambda *_: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda *_: (),
    )
    assert resolved == cli_discovery.ResolvedBinary(str(helper), "windows_known_dir")


@pytest.mark.parametrize(
    ("bundle", "engine", "binary"),
    [
        ("Codex.app", "codex", "codex"),
        ("Developer/OpenAI Codex.app", "codex", "codex"),
        ("ChatGPT.app", "codex", "codex"),
        ("Developer/Cursor.app", "cursor", "cursor-agent"),
    ],
)
def test_macos_desktop_helpers(tmp_path, bundle, engine, binary):
    apps = tmp_path / "Applications"
    contents = apps / bundle / "Contents"
    _helper(contents / "MacOS" / Path(bundle).stem)
    _helper(apps / "Other.app/Codex.app/Contents/Resources/codex")

    def resolve():
        return cli_discovery.resolve_engine_binary_info(
            engine,
            platform="darwin",
            env={"HOME": str(tmp_path), "PATH": ""},
            macos_app_roots=(apps,),
            macos_system_roots=(),
            macos_login_path="",
        )

    assert resolve() is None
    helper = _helper(contents / "Resources" / binary)
    assert resolve() == cli_discovery.ResolvedBinary(str(helper), "macos_app")
    standalone = _helper(tmp_path / ".local/bin" / binary)
    assert resolve() == cli_discovery.ResolvedBinary(str(standalone), "known_dir")


def test_macos_specific_bundle_beats_generic_agent(tmp_path):
    _helper(tmp_path / ".local/bin/agent")
    helper = _helper(tmp_path / "Applications/Cursor.app/Contents/Resources/cursor-agent")
    result = cli_discovery.resolve_engine_binary_info(
        "cursor",
        platform="darwin",
        env={"HOME": str(tmp_path)},
        macos_app_roots=(tmp_path / "Applications",),
        macos_system_roots=(),
        macos_login_path="",
    )
    assert result == cli_discovery.ResolvedBinary(str(helper), "macos_app")


def test_windows_desktop_is_fallback(tmp_path):
    _helper(tmp_path / "Codex/resources/codex.exe")
    standalone = _helper(tmp_path / ".local/bin/codex.exe")
    result = cli_discovery.resolve_engine_binary_info(
        "codex",
        platform="win32",
        env={"ProgramFiles": str(tmp_path), "USERPROFILE": str(tmp_path)},
        registry_reader=lambda *_: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda *_: (),
    )
    assert result == cli_discovery.ResolvedBinary(str(standalone), "windows_known_dir")


def test_windows_registry_does_not_expand_generic_agent(tmp_path):
    _helper(tmp_path / "app/resources/agent.exe")
    result = cli_discovery.resolve_engine_binary_info(
        "cursor",
        platform="win32",
        env={"USERPROFILE": str(tmp_path)},
        registry_reader=lambda *_: cli_discovery.WindowsRegistryHint(dirs=(str(tmp_path),)),
        where_runner=lambda *_: (),
    )
    assert result is None


def _windows_lookup(engine, home):
    return cli_discovery.resolve_engine_binary_info(
        engine,
        platform="win32",
        env={
            "USERPROFILE": str(home),
            "LOCALAPPDATA": str(home / "Local"),
            "APPDATA": str(home / "Roaming"),
        },
        registry_reader=lambda *_: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda *_: (),
    )


def test_claude_msix_versioned_cli_only(tmp_path):
    package = tmp_path / "Local/Packages/Claude_pzs8sxrjxfjjc"
    versions = package / "LocalCache/Roaming/Claude/claude-code"
    _helper(package / "app/claude.exe")
    _helper(versions / "staging/claude.exe")
    assert _windows_lookup("claude", tmp_path) is None
    _helper(versions / "2.1.9/claude.exe")
    latest = _helper(versions / "2.1.10/claude.exe")
    (versions / "2.1.11").mkdir()
    assert _windows_lookup("claude", tmp_path) == cli_discovery.ResolvedBinary(
        str(latest), "windows_known_dir"
    )
    standalone = _helper(tmp_path / ".local/bin/claude.exe")
    assert _windows_lookup("claude", tmp_path) == cli_discovery.ResolvedBinary(
        str(standalone), "windows_known_dir"
    )


@pytest.mark.parametrize(
    ("engine", "relative"),
    [
        ("cursor", "Local/cursor-agent/cursor-agent.cmd"),
        ("cursor", "Local/cursor-agent/agent.cmd"),
        ("antigravity", "Local/agy/bin/agy.exe"),
        ("opencode", "Roaming/ai.opencode.desktop/cli/1.2.3-x64/opencode-cli.exe"),
        ("kimi", ".local/bin/kimi.exe"),
    ],
)
def test_windows_agent_install_without_path(tmp_path, engine, relative):
    helper = _helper(tmp_path / relative)
    assert _windows_lookup(engine, tmp_path) == cli_discovery.ResolvedBinary(
        str(helper), "windows_known_dir"
    )


@pytest.mark.parametrize("layout", ["app/resources", "resources"])
def test_registry_desktop_is_fallback(tmp_path, layout):
    app = tmp_path / "Codex"
    helper = _helper(app / layout / "codex.exe")
    standalone = _helper(tmp_path / ".local/bin/codex.exe")

    def resolve():
        return cli_discovery.resolve_engine_binary_info(
            "codex",
            platform="win32",
            env={"USERPROFILE": str(tmp_path)},
            registry_reader=lambda *_: cli_discovery.WindowsRegistryHint(dirs=(str(app),)),
            where_runner=lambda *_: (),
        )

    assert resolve() == cli_discovery.ResolvedBinary(str(standalone), "windows_known_dir")
    standalone.unlink()
    assert resolve() == cli_discovery.ResolvedBinary(str(helper), "windows_registry")


def test_macos_does_not_search_inside_another_app(tmp_path):
    apps = tmp_path / "Applications"
    _helper(apps / "Other.APP/Codex.app/Contents/Resources/codex")
    assert (
        cli_discovery.resolve_engine_binary_info(
            "codex",
            platform="darwin",
            env={"HOME": str(tmp_path)},
            macos_app_roots=(apps,),
            macos_system_roots=(),
            macos_login_path="",
        )
        is None
    )


def test_cursor_shim_beats_generic_windows_agent(tmp_path):
    _helper(tmp_path / ".local/bin/agent.exe")
    shim = _helper(tmp_path / "Local/cursor-agent/cursor-agent.cmd")
    assert _windows_lookup("cursor", tmp_path) == cli_discovery.ResolvedBinary(
        str(shim), "windows_known_dir"
    )


def test_windows_exact_launcher_never_expands_pathext(tmp_path):
    _helper(tmp_path / "Local/cursor-agent/cursor-agent.exe.cmd")
    assert _windows_lookup("cursor", tmp_path) is None


def test_registry_electron_gui_does_not_shadow_helper(tmp_path):
    app = tmp_path / "Codex"
    gui = _helper(app / "codex.exe")
    _helper(app / "resources/app.asar")
    helper = _helper(app / "resources/codex.exe")
    result = cli_discovery.resolve_engine_binary_info(
        "codex",
        platform="win32",
        env={"USERPROFILE": str(tmp_path)},
        registry_reader=lambda *_: cli_discovery.WindowsRegistryHint(files=(str(gui),)),
        where_runner=lambda *_: (),
    )
    assert result == cli_discovery.ResolvedBinary(str(helper), "windows_registry")
