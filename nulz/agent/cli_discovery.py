"""Cross-platform CLI binary resolution, PATH augmentation, and process-tree lifecycle."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
from typing import Mapping, Sequence

# Environment variable overrides per engine.
ENGINE_ENV_VARS: dict[str, str] = {
    "codex": "CODEX_BIN",
    "claude": "CLAUDE_BIN",
    "antigravity": "ANTIGRAVITY_BIN",
    "cursor": "CURSOR_BIN",
    "opencode": "OPENCODE_BIN",
    "kimi": "KIMI_BIN",
}

# Candidate executable names per engine (checked in order).
ENGINE_BINARIES: dict[str, tuple[str, ...]] = {
    "codex": ("codex",),
    "claude": ("claude",),
    "antigravity": ("agy",),
    "cursor": ("cursor-agent", "agent"),
    "opencode": ("opencode", "opencode-cli"),
    "kimi": ("kimi",),
}


def _windows_engine_candidates(
    engine: str, env: Mapping[str, str]
) -> tuple[Path, ...]:
    """Known Windows desktop/standalone CLI locations when not on PATH."""
    local_app = env.get("LOCALAPPDATA", "").strip()
    app_data = env.get("APPDATA", "").strip()
    user_profile = env.get("USERPROFILE", "").strip()
    home = Path(user_profile) if user_profile else Path.home()
    out: list[Path] = []
    if engine == "antigravity":
        if local_app:
            out.append(Path(local_app) / "agy" / "bin" / "agy.exe")
            out.append(Path(local_app) / "Programs" / "Antigravity" / "bin" / "agy.cmd")
            out.append(Path(local_app) / "Programs" / "Antigravity" / "bin" / "agy.exe")
    elif engine == "opencode":
        if local_app:
            out.append(
                Path(local_app) / "Programs" / "ai.opencode.desktop" / "resources" / "opencode-cli.exe"
            )
            out.append(
                Path(local_app) / "Programs" / "OpenCode" / "resources" / "opencode-cli.exe"
            )
        if app_data:
            cli_root = Path(app_data) / "ai.opencode.desktop" / "cli"
            if cli_root.is_dir():
                for child in sorted(cli_root.iterdir(), reverse=True):
                    out.append(child / "opencode-cli.exe")
        out.append(home / ".opencode" / "bin" / "opencode.exe")
    elif engine == "codex":
        if local_app:
            out.append(Path(local_app) / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe")
            out.append(Path(local_app) / "Programs" / "Codex" / "bin" / "codex.exe")
        if app_data:
            out.append(Path(app_data) / "npm" / "codex.cmd")
    elif engine == "claude":
        out.append(home / ".local" / "bin" / "claude.exe")
        if local_app:
            out.append(Path(local_app) / "Programs" / "claude-code" / "claude.exe")
        if app_data:
            out.append(Path(app_data) / "npm" / "claude.cmd")
    elif engine == "cursor":
        if local_app:
            out.append(
                Path(local_app) / "Programs" / "cursor" / "resources" / "app" / "bin" / "cursor-agent.cmd"
            )
            out.append(Path(local_app) / "cursor-agent" / "cursor-agent.exe")
    elif engine == "kimi":
        out.append(home / ".local" / "bin" / "kimi.exe")
        if local_app:
            out.append(Path(local_app) / "Programs" / "kimi" / "kimi.exe")
    return tuple(out)


def win32_no_window_kwargs(*, new_process_group: bool = False) -> dict[str, object]:
    """Subprocess kwargs that prevent console windows flashing on Windows."""
    if sys.platform != "win32":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if new_process_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    kwargs: dict[str, object] = {"creationflags": flags}
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_cls is not None:
        si = startupinfo_cls()
        si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = si
    return kwargs

_LOGIN_PATH_LOCK = threading.Lock()
_LOGIN_PATH_CACHE: str | None = None
_LOGIN_PATH_LOADED: bool = False


def _read_macos_login_path() -> str:
    """One-shot login-shell PATH lookup for macOS .app bundles (2s timeout)."""
    global _LOGIN_PATH_CACHE, _LOGIN_PATH_LOADED
    if sys.platform != "darwin":
        return ""
    with _LOGIN_PATH_LOCK:
        if _LOGIN_PATH_LOADED:
            return _LOGIN_PATH_CACHE or ""
        _LOGIN_PATH_LOADED = True
        shell = os.environ.get("SHELL") or "/bin/zsh"
        try:
            proc = subprocess.run(
                [shell, "-lc", 'printf "%s" "$PATH"'],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                _LOGIN_PATH_CACHE = proc.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            _LOGIN_PATH_CACHE = ""
        return _LOGIN_PATH_CACHE or ""


def augmented_path(base_env: Mapping[str, str] | None = None) -> str:
    """Build an augmented PATH suitable for GUI-launched macOS .app and Windows .exe builds."""
    env = os.environ if base_env is None else base_env
    existing = env.get("PATH", "")
    parts: list[str] = [p for p in existing.split(os.pathsep) if p]
    seen: set[str] = set(parts)

    def _add(path_str: str) -> None:
        if path_str and path_str not in seen and Path(path_str).is_dir():
            seen.add(path_str)
            parts.append(path_str)

    user_profile = env.get("USERPROFILE", "").strip()
    home = Path(user_profile) if (sys.platform == "win32" and user_profile) else Path.home()
    if sys.platform == "win32":
        local_app = env.get("LOCALAPPDATA", "").strip()
        app_data = env.get("APPDATA", "").strip()
        prog_files = env.get("ProgramFiles", "").strip()
        if app_data:
            _add(str(Path(app_data) / "npm"))
        if local_app:
            _add(str(Path(local_app) / "agy" / "bin"))
            _add(str(Path(local_app) / "Programs" / "OpenAI" / "Codex" / "bin"))
            _add(str(Path(local_app) / "Programs" / "ai.opencode.desktop" / "resources"))
            _add(str(Path(local_app) / "Programs" / "Antigravity" / "bin"))
            _add(str(Path(local_app) / "Programs" / "cursor" / "resources" / "app" / "bin"))
            _add(str(Path(local_app) / "Programs"))
            _add(str(Path(local_app) / "Microsoft" / "WinGet" / "Links"))
        if prog_files:
            _add(str(Path(prog_files) / "nodejs"))
        _add(str(home / ".local" / "bin"))
        _add(str(home / ".cargo" / "bin"))
        _add(str(home / ".bun" / "bin"))
        _add(str(home / ".opencode" / "bin"))
        _add(str(home / "scoop" / "shims"))
    else:
        login_path = _read_macos_login_path()
        if login_path:
            for item in login_path.split(os.pathsep):
                _add(item)
        for candidate in (
            str(home / ".local" / "bin"),
            str(home / ".cargo" / "bin"),
            str(home / ".bun" / "bin"),
            str(home / ".opencode" / "bin"),
            str(home / ".npm-global" / "bin"),
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
        ):
            _add(candidate)
        nvm_versions = home / ".nvm" / "versions" / "node"
        if nvm_versions.is_dir():
            for child in sorted(nvm_versions.iterdir(), reverse=True):
                _add(str(child / "bin"))

    return os.pathsep.join(parts)


def resolve_engine_binary(
    engine: str,
    *,
    configured_path: str = "",
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve an explicit or PATH-located CLI binary for ``engine``.

    Never scans on dashboard startup; call only when the user selects an engine
    or launches a turn/model query.
    """
    source_env = os.environ if env is None else env
    candidates: list[str] = []
    if configured_path.strip():
        candidates.append(configured_path.strip())
    env_var = ENGINE_ENV_VARS.get(engine)
    if env_var and source_env.get(env_var, "").strip():
        candidates.append(source_env[env_var].strip())

    search_path = augmented_path(source_env)
    for explicit in candidates:
        expanded = Path(explicit).expanduser()
        if expanded.is_file():
            return str(expanded.resolve())
        found = shutil.which(explicit, path=search_path)
        if found:
            return found

    for name in ENGINE_BINARIES.get(engine, (engine,)):
        found = shutil.which(name, path=search_path)
        if found:
            return found
        if sys.platform == "win32":
            for ext in (".exe", ".cmd", ".bat"):
                found_ext = shutil.which(name + ext, path=search_path)
                if found_ext:
                    return found_ext
    if sys.platform == "win32":
        for candidate_path in _windows_engine_candidates(engine, source_env):
            if candidate_path.is_file():
                return str(candidate_path)
    return None


def build_cli_command(binary: str, args: Sequence[str]) -> list[str]:
    """Construct an argv list handling Python scripts and Windows ``.cmd``/``.bat`` shims."""
    path = Path(binary)
    if path.suffix.lower() == ".py":
        return [sys.executable, str(path), *args]
    if sys.platform == "win32" and path.suffix.lower() in {".cmd", ".bat"}:
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/c", str(path), *args]
    return [str(binary), *args]


def build_subprocess_env(
    *,
    extra_env: Mapping[str, str] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build child environment with augmented PATH and optional overrides."""
    env = dict(os.environ if base_env is None else base_env)
    env["PATH"] = augmented_path(env)
    if extra_env:
        for key, value in extra_env.items():
            env[str(key)] = str(value)
    return env


def spawn_cli_process(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    """Spawn a CLI subprocess in its own process group with Windows console suppression."""
    kwargs: dict[str, object] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": str(cwd) if cwd is not None else None,
        "env": dict(env) if env is not None else build_subprocess_env(),
    }
    if sys.platform == "win32":
        kwargs.update(win32_no_window_kwargs(new_process_group=True))
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(list(cmd), **kwargs)  # type: ignore[arg-type]


def terminate_process_tree(
    proc: subprocess.Popen[Any] | None, *, grace_s: float = 1.5
) -> None:
    """Terminate a spawned CLI process and all of its children cleanly."""
    if proc is None:
        return
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=3.0,
                check=False,
                **win32_no_window_kwargs(),  # type: ignore[arg-type]
            )
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=grace_s)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass
