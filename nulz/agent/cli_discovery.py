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
    "opencode": ("opencode",),
    "kimi": ("kimi",),
}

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

    home = Path.home()
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        app_data = os.environ.get("APPDATA")
        if app_data:
            _add(str(Path(app_data) / "npm"))
        if local_app:
            _add(str(Path(local_app) / "Programs"))
            _add(str(Path(local_app) / "Microsoft" / "WinGet" / "Links"))
        _add(str(home / ".local" / "bin"))
        _add(str(home / ".cargo" / "bin"))
    else:
        for candidate in (
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
            str(home / ".local" / "bin"),
            str(home / ".cargo" / "bin"),
            str(home / ".bun" / "bin"),
            str(home / ".opencode" / "bin"),
            str(home / ".npm-global" / "bin"),
        ):
            _add(candidate)
        nvm_versions = home / ".nvm" / "versions" / "node"
        if nvm_versions.is_dir():
            for child in sorted(nvm_versions.iterdir(), reverse=True):
                _add(str(child / "bin"))
        login_path = _read_macos_login_path()
        if login_path:
            for item in login_path.split(os.pathsep):
                _add(item)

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
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        kwargs["creationflags"] = creationflags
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
