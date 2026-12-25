"""Cross-platform CLI binary resolution, PATH augmentation, and process-tree lifecycle."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any

from nulz.agent.cli_platform import (
    _ENGINE_APP_KEYWORDS,  # noqa: F401
    _GENERIC_APP_PATH_NAMES,
    _LOGIN_PATH_END,  # noqa: F401
    _LOGIN_PATH_START,  # noqa: F401
    _MACOS_APP_NAMES,  # noqa: F401
    _SUPPORTED_WINDOWS_PATHEXT,  # noqa: F401
    DEFAULT_WINDOWS_PATHEXT,
    DISCOVERY_SOURCE_LABELS,
    ENGINE_BINARIES,
    ENGINE_ENV_VARS,
    ResolvedBinary,
    WindowsRegistryHint,
    WindowsRegistryReader,
    WindowsWhereRunner,
    _clean_windows_registry_path,  # noqa: F401
    _effective_home,  # noqa: F401
    _env_get,
    _exact_case_file_exists,  # noqa: F401
    _exact_case_windows_stem,  # noqa: F401
    _expand_user_path,
    _expand_windows_vars,
    _extract_login_path_output,
    _has_path_separator,
    _is_posix_executable,
    _linux_xdg_and_shim_dirs,
    _macos_app_bundle_dirs,
    _macos_known_bin_dirs,
    _macos_login_path_command,
    _match_windows_file,
    _natural_version_key,  # noqa: F401
    _pathsep_for,
    _safe_is_dir,
    _safe_is_file,
    _safe_resolve,  # noqa: F401
    _safe_sorted_subdirs,  # noqa: F401
    _search_dirs_posix,
    _search_dirs_windows,
    _split_path_entries,
    _windows_apps_dirs,
    _windows_display_icon_parent,  # noqa: F401
    _windows_engine_candidates,
    _windows_known_bin_dirs,
    _windows_pathext,
    source_label,
)
from nulz.agent.cli_windows import (
    _default_windows_registry_reader,
    _windows_node_search_dirs,
    resolve_desktop_helper,
    resolve_registry_cli,
    unwrap_windows_node_cmd_shim,
)
from nulz.agent.cli_windows import _resolve_windows_where as _resolve_windows_where_impl

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def win32_no_window_kwargs(*, new_process_group: bool = False) -> dict[str, Any]:
    """Subprocess kwargs that prevent console windows flashing on Windows."""
    if sys.platform != "win32":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if new_process_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    kwargs: dict[str, Any] = {"creationflags": flags}
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_cls is not None:
        si = startupinfo_cls()
        si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = si
    return kwargs


def _run_windows_where(name: str, env: Mapping[str, str]) -> Sequence[str]:
    """Invoke ``where.exe`` without showing a console window."""
    encoding = "oem" if sys.platform == "win32" else "utf-8"
    win_kw = win32_no_window_kwargs()
    try:
        if win_kw:
            proc = subprocess.run(  # noqa: S603
                ["where.exe", name],  # noqa: S607
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding=encoding,
                errors="replace",
                timeout=2.0,
                check=False,
                env=dict(env),
                **win_kw,
            )
        else:
            proc = subprocess.run(  # noqa: S603
                ["where.exe", name],  # noqa: S607
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding=encoding,
                errors="replace",
                timeout=2.0,
                check=False,
                env=dict(env),
            )
    except (OSError, subprocess.TimeoutExpired):
        return ()
    if proc.returncode != 0 or not proc.stdout:
        return ()
    return tuple(str(line).strip() for line in proc.stdout.splitlines() if str(line).strip())


def _resolve_windows_where(
    names: tuple[str, ...],
    env: Mapping[str, str],
    *,
    raw_path_dirs: Sequence[str] = (),
    where_runner: WindowsWhereRunner | None = None,
) -> str | None:
    runner = _run_windows_where if where_runner is None else where_runner
    return _resolve_windows_where_impl(
        names,
        env,
        raw_path_dirs=raw_path_dirs,
        where_runner=runner,
    )


@dataclass
class _DiscoveryState:
    login_path_cache: str | None = None
    login_path_loaded: bool = False
    discovery_gen: int = 0


_LOGIN_PATH_LOCK = threading.Lock()
_DISCOVERY_LOCK = threading.Lock()
_DISCOVERY_CACHE: dict[tuple[str, ...], ResolvedBinary | None] = {}
_STATE = _DiscoveryState()


def invalidate_discovery_cache(engine: str | None = None) -> None:
    """Invalidate cached CLI binary resolution results and the macOS login-shell PATH cache."""
    with _DISCOVERY_LOCK:
        _STATE.discovery_gen += 1
        if engine is None:
            _DISCOVERY_CACHE.clear()
        else:
            stale = [key for key in _DISCOVERY_CACHE if len(key) > 1 and key[1] == engine]
            for key in stale:
                _DISCOVERY_CACHE.pop(key, None)
    with _LOGIN_PATH_LOCK:
        _STATE.login_path_cache = None
        _STATE.login_path_loaded = False


def _run_macos_login_shell(shell: str) -> str:
    try:
        proc = subprocess.run(  # noqa: S603
            _macos_login_path_command(shell),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0 or not proc.stdout:
        return ""
    return _extract_login_path_output(proc.stdout)


def _read_macos_login_path(*, platform: str | None = None) -> str:
    """One-shot login-shell PATH lookup for macOS .app bundles (2s timeout)."""
    eff_platform = sys.platform if platform is None else platform
    if sys.platform != "darwin" or eff_platform != "darwin":
        return ""
    with _LOGIN_PATH_LOCK:
        if _STATE.login_path_loaded:
            return _STATE.login_path_cache or ""
        _STATE.login_path_loaded = True
        shell = os.environ.get("SHELL") or "/bin/zsh"
        found = _run_macos_login_shell(shell)
        if not found and shell != "/bin/zsh":
            found = _run_macos_login_shell("/bin/zsh")
        _STATE.login_path_cache = found
        return _STATE.login_path_cache or ""


def augmented_path(
    base_env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
) -> str:
    """Build an augmented PATH suitable for GUI-launched macOS .app, Windows .exe, and Linux."""
    eff_platform = sys.platform if platform is None else platform
    env = os.environ if base_env is None else base_env
    existing = _env_get(env, "PATH", platform=eff_platform)
    parts: list[str] = _split_path_entries(existing, platform=eff_platform, env=env)
    seen: set[str] = {p.lower() if eff_platform == "win32" else p for p in parts}

    def _add(path_str: str) -> None:
        key = path_str.lower() if eff_platform == "win32" else path_str
        if path_str and key not in seen and _safe_is_dir(Path(path_str)):
            seen.add(key)
            parts.append(path_str)

    if eff_platform == "win32":
        for d in (*_windows_apps_dirs(env), *_windows_known_bin_dirs(env)):
            _add(str(d))
    elif eff_platform == "darwin":
        login_path = _read_macos_login_path(platform=eff_platform)
        if login_path:
            for item in _split_path_entries(login_path, platform=eff_platform):
                _add(item)
        for d in _macos_known_bin_dirs(env):
            _add(str(d))
    else:
        for d in _linux_xdg_and_shim_dirs("", env):
            _add(str(d))

    return _pathsep_for(eff_platform).join(parts)


def _resolve_explicit_candidate(
    explicit: str,
    *,
    raw_path_dirs: Sequence[str],
    env: Mapping[str, str],
    platform: str,
) -> str | None:
    cleaned = explicit.strip().strip('"')
    if not cleaned:
        return None
    if platform == "win32":
        cleaned = _expand_windows_vars(cleaned, env)
    if _has_path_separator(cleaned, platform=platform):
        expanded = _expand_user_path(cleaned, env, platform=platform)
        # Preserve symlinks (use abspath, not resolve) so argv[0]-sensitive shims
        # such as Snap (/snap/bin/<tool> -> /usr/bin/snap) and Volta stay intact.
        if platform == "win32":
            matched = _match_windows_file(expanded, _windows_pathext(env))
            return os.path.abspath(str(matched)) if matched is not None else None  # noqa: PTH100
        return os.path.abspath(str(expanded)) if _is_posix_executable(expanded) else None  # noqa: PTH100
    # Bare command name: search PATH and augmented_path only (never hijack via CWD).
    if platform == "win32":
        pathext = _windows_pathext(env)
        found = _search_dirs_windows(raw_path_dirs, (cleaned,), pathext)
        if found is None:
            search_path = augmented_path(env, platform="win32")
            aug_dirs = _split_path_entries(search_path, platform="win32", env=env)
            found = _search_dirs_windows(aug_dirs, (cleaned,), pathext)
        return found
    found = _search_dirs_posix(raw_path_dirs, (cleaned,))
    if found is None:
        search_path = augmented_path(env, platform=platform)
        aug_dirs = _split_path_entries(search_path, platform=platform)
        found = _search_dirs_posix(aug_dirs, (cleaned,))
    return found


def _cache_key(
    platform: str,
    engine: str,
    configured_path: str,
    env: Mapping[str, str],
) -> tuple[str, ...]:
    env_var = ENGINE_ENV_VARS.get(engine, "")
    return (
        platform,
        engine,
        configured_path.strip(),
        _env_get(env, env_var, platform=platform) if env_var else "",
        _env_get(env, "PATH", platform=platform),
        _env_get(env, "PATHEXT", platform=platform),
        _env_get(env, "HOME", platform=platform),
        _env_get(env, "USERPROFILE", platform=platform),
        _env_get(env, "LOCALAPPDATA", platform=platform),
        _env_get(env, "APPDATA", platform=platform),
        _env_get(env, "ProgramFiles", platform=platform),
        _env_get(env, "XDG_BIN_HOME", platform=platform),
        _env_get(env, "XDG_DATA_HOME", platform=platform),
        _env_get(env, "XDG_DATA_DIRS", platform=platform),
    )


def resolve_engine_binary_info(  # noqa: PLR0913
    engine: str,
    *,
    configured_path: str = "",
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    use_cache: bool = True,
    registry_reader: WindowsRegistryReader | None = None,
    where_runner: WindowsWhereRunner | None = None,
    macos_app_roots: Sequence[Path] | None = None,
    macos_system_roots: Sequence[Path] | None = None,
    linux_system_roots: Sequence[Path] | None = None,
    macos_login_path: str | None = None,
) -> ResolvedBinary | None:
    """Resolve a CLI binary for ``engine`` along with the discovery source that matched it."""
    eff_platform = sys.platform if platform is None else platform
    source_env = os.environ if env is None else env
    has_custom_injectors = any(
        x is not None
        for x in (
            registry_reader,
            where_runner,
            macos_app_roots,
            macos_system_roots,
            linux_system_roots,
            macos_login_path,
        )
    )
    key = _cache_key(eff_platform, engine, configured_path, source_env)
    with _DISCOVERY_LOCK:
        cache_gen = _STATE.discovery_gen
        if use_cache and not has_custom_injectors and key in _DISCOVERY_CACHE:
            cached = _DISCOVERY_CACHE[key]
            if cached is None:
                return None
            cached_path = Path(cached.path)
            is_valid = (
                _safe_is_file(cached_path)
                if eff_platform == "win32"
                else _is_posix_executable(cached_path)
            )
            if is_valid:
                return cached

    result = _resolve_engine_binary_uncached(
        engine,
        configured_path=configured_path,
        source_env=source_env,
        platform=eff_platform,
        registry_reader=registry_reader,
        where_runner=where_runner,
        macos_app_roots=macos_app_roots,
        macos_system_roots=macos_system_roots,
        linux_system_roots=linux_system_roots,
        macos_login_path=macos_login_path,
    )
    if use_cache and not has_custom_injectors:
        with _DISCOVERY_LOCK:
            if cache_gen == _STATE.discovery_gen:
                _DISCOVERY_CACHE[key] = result
    return result


def _resolve_windows_native(  # noqa: PLR0913
    engine: str,
    names: tuple[str, ...],
    source_env: Mapping[str, str],
    raw_path_dirs: Sequence[str],
    *,
    registry_reader: WindowsRegistryReader | None,
    where_runner: WindowsWhereRunner | None,
) -> ResolvedBinary | None:
    pathext = _windows_pathext(source_env)
    found_where = _resolve_windows_where(
        names, source_env, raw_path_dirs=raw_path_dirs, where_runner=where_runner
    )
    if found_where is not None:
        return ResolvedBinary(path=found_where, source="windows_where")

    reader = _default_windows_registry_reader if registry_reader is None else registry_reader
    found_reg, roots = resolve_registry_cli(engine, names, source_env, reader(engine, names))
    if found_reg is not None:
        return ResolvedBinary(path=found_reg, source="windows_registry")

    found_apps = _search_dirs_windows(_windows_apps_dirs(source_env), names, pathext)
    if found_apps is not None:
        return ResolvedBinary(path=found_apps, source="windows_apps")

    for candidate_path in _windows_engine_candidates(engine, source_env):
        # These are complete filenames. PATHEXT applies only to bare commands.
        if candidate_path.is_absolute() and _safe_is_file(candidate_path):
            return ResolvedBinary(path=str(candidate_path), source="windows_known_dir")

    found_known = _search_dirs_windows(_windows_known_bin_dirs(source_env), names, pathext)
    if found_known is not None:
        return ResolvedBinary(path=found_known, source="windows_known_dir")
    return resolve_desktop_helper(engine, source_env, roots)


def _resolve_macos_native(  # noqa: PLR0913
    engine: str,
    names: tuple[str, ...],
    source_env: Mapping[str, str],
    *,
    macos_app_roots: Sequence[Path] | None,
    macos_system_roots: Sequence[Path] | None,
    macos_login_path: str | None,
) -> ResolvedBinary | None:
    login_path = (
        _read_macos_login_path(platform="darwin") if macos_login_path is None else macos_login_path
    )
    if login_path:
        login_dirs = _split_path_entries(login_path, platform="darwin")
        found_login = _search_dirs_posix(login_dirs, names)
        if found_login is not None:
            return ResolvedBinary(path=found_login, source="login_shell_path")

    # An ambiguous alias such as "agent" must not shadow a bundled cursor-agent.
    known_dirs = _macos_known_bin_dirs(source_env, system_roots=macos_system_roots)
    found_known = _search_dirs_posix(known_dirs, names)
    if found_known is not None and Path(found_known).name not in _GENERIC_APP_PATH_NAMES:
        return ResolvedBinary(path=found_known, source="known_dir")
    app_dirs = _macos_app_bundle_dirs(engine, source_env, app_roots=macos_app_roots)
    found_app = _search_dirs_posix(app_dirs, names, exact_case=True)
    if found_app is not None:
        return ResolvedBinary(path=found_app, source="macos_app")
    return ResolvedBinary(path=found_known, source="known_dir") if found_known is not None else None


def _resolve_engine_binary_uncached(  # noqa: PLR0913
    engine: str,
    *,
    configured_path: str,
    source_env: Mapping[str, str],
    platform: str,
    registry_reader: WindowsRegistryReader | None,
    where_runner: WindowsWhereRunner | None,
    macos_app_roots: Sequence[Path] | None,
    macos_system_roots: Sequence[Path] | None,
    linux_system_roots: Sequence[Path] | None,
    macos_login_path: str | None,
) -> ResolvedBinary | None:
    raw_path = _env_get(source_env, "PATH", platform=platform)
    raw_path_dirs = _split_path_entries(raw_path, platform=platform, env=source_env)
    names = ENGINE_BINARIES.get(engine, (engine,))

    # 1. Manual override (strict: do not silently fall back when an explicit path is invalid)
    if configured_path.strip():
        found = _resolve_explicit_candidate(
            configured_path,
            raw_path_dirs=raw_path_dirs,
            env=source_env,
            platform=platform,
        )
        return ResolvedBinary(path=found, source="manual") if found is not None else None

    # 2. Environment variable override
    env_var = ENGINE_ENV_VARS.get(engine)
    env_override = _env_get(source_env, env_var, platform=platform) if env_var is not None else ""
    if env_override:
        found = _resolve_explicit_candidate(
            env_override, raw_path_dirs=raw_path_dirs, env=source_env, platform=platform
        )
        if found is not None:
            return ResolvedBinary(path=found, source="env")

    # 3. Current PATH
    found_path = (
        _search_dirs_windows(raw_path_dirs, names, _windows_pathext(source_env))
        if platform == "win32"
        else _search_dirs_posix(raw_path_dirs, names)
    )
    if found_path is not None:
        return ResolvedBinary(path=found_path, source="path")

    # 4. OS-native discovery
    if platform == "win32":
        return _resolve_windows_native(
            engine,
            names,
            source_env,
            raw_path_dirs,
            registry_reader=registry_reader,
            where_runner=where_runner,
        )
    if platform == "darwin":
        return _resolve_macos_native(
            engine,
            names,
            source_env,
            macos_app_roots=macos_app_roots,
            macos_system_roots=macos_system_roots,
            macos_login_path=macos_login_path,
        )
    linux_dirs = _linux_xdg_and_shim_dirs(engine, source_env, system_roots=linux_system_roots)
    found_linux = _search_dirs_posix(linux_dirs, names)
    return ResolvedBinary(path=found_linux, source="linux_xdg") if found_linux is not None else None


def resolve_engine_binary(
    engine: str,
    *,
    configured_path: str = "",
    env: Mapping[str, str] | None = None,
    use_cache: bool = True,
) -> str | None:
    """Resolve an explicit, PATH, or OS-native CLI binary path for ``engine``."""
    info = resolve_engine_binary_info(
        engine,
        configured_path=configured_path,
        env=env,
        use_cache=use_cache,
    )
    return info.path if info is not None else None


def is_windows_cmd_wrapper_command(
    cmd: Sequence[str],
    *,
    platform: str | None = None,
) -> bool:
    """Return True when ``cmd`` invokes Windows ``cmd.exe /c`` to run a wrapper shim."""
    eff_platform = sys.platform if platform is None else platform
    return (
        eff_platform == "win32"
        and len(cmd) >= 3
        and PureWindowsPath(cmd[0]).name.lower() in {"cmd", "cmd.exe"}
        and cmd[1].lower() == "/c"
    )


def command_has_cmd_unsafe_args(
    cmd: Sequence[str],
    *,
    platform: str | None = None,
) -> bool:
    """Return True when a ``cmd.exe /c`` command passes newline-containing arguments."""
    if not is_windows_cmd_wrapper_command(cmd, platform=platform):
        return False
    return any("\n" in arg or "\r" in arg for arg in cmd[3:])


def build_cli_command(
    binary: str,
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> list[str]:
    """Construct an argv list handling Python scripts and Windows ``.cmd``/``.bat`` shims."""
    eff_platform = sys.platform if platform is None else platform
    path = Path(binary)
    if path.suffix.lower() == ".py":
        return [sys.executable, str(path), *args]
    if eff_platform == "win32" and path.suffix.lower() in {".cmd", ".bat"}:
        eff_env = os.environ if env is None else env
        search_dirs = _windows_node_search_dirs(eff_env)
        unwrapped = unwrap_windows_node_cmd_shim(path, env=eff_env, search_dirs=search_dirs)
        if unwrapped is not None:
            return [*unwrapped, *args]
        comspec = _env_get(eff_env, "COMSPEC", platform="win32") or "cmd.exe"
        return [comspec, "/c", str(path), *args]
    return [str(binary), *args]


def build_subprocess_env(
    *,
    extra_env: Mapping[str, str] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build child environment with augmented PATH and optional overrides."""
    env = dict(os.environ if base_env is None else base_env)
    aug = augmented_path(env)
    if sys.platform == "win32":
        for existing_key in [k for k in env if k.lower() == "path" and k != "PATH"]:
            env.pop(existing_key, None)
    env["PATH"] = aug
    if extra_env is not None:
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
    proc_cwd = str(cwd) if cwd is not None else None
    proc_env = dict(env) if env is not None else build_subprocess_env()
    if sys.platform == "win32":
        win_kw = win32_no_window_kwargs(new_process_group=True)
        return subprocess.Popen(  # noqa: S603
            list(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=proc_cwd,
            env=proc_env,
            creationflags=int(win_kw.get("creationflags", 0)),
            startupinfo=win_kw.get("startupinfo"),
        )
    return subprocess.Popen(  # noqa: S603
        list(cmd),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=proc_cwd,
        env=proc_env,
        start_new_session=True,
    )


def _terminate_windows_process(proc: subprocess.Popen[Any]) -> None:
    try:
        subprocess.run(  # noqa: S603
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],  # noqa: S607
            capture_output=True,
            timeout=3.0,
            check=False,
            **win32_no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        with suppress(OSError):
            proc.kill()


def _terminate_posix_process(proc: subprocess.Popen[Any], grace_s: float) -> bool:
    if sys.platform == "win32":
        return False
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        with suppress(OSError):
            proc.terminate()
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        pass
    else:
        return True
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        with suppress(OSError):
            proc.kill()
    return False


def terminate_process_tree(
    proc: subprocess.Popen[Any] | None,
    *,
    grace_s: float = 1.5,
) -> None:
    """Terminate a spawned CLI process and all of its children cleanly."""
    if proc is None or proc.poll() is not None:
        return
    if sys.platform == "win32":
        _terminate_windows_process(proc)
    elif _terminate_posix_process(proc, grace_s):
        return
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=1.0)


__all__ = [
    "DEFAULT_WINDOWS_PATHEXT",
    "DISCOVERY_SOURCE_LABELS",
    "ENGINE_BINARIES",
    "ENGINE_ENV_VARS",
    "ResolvedBinary",
    "WindowsRegistryHint",
    "WindowsRegistryReader",
    "WindowsWhereRunner",
    "augmented_path",
    "build_cli_command",
    "build_subprocess_env",
    "command_has_cmd_unsafe_args",
    "invalidate_discovery_cache",
    "is_windows_cmd_wrapper_command",
    "resolve_engine_binary",
    "resolve_engine_binary_info",
    "source_label",
    "spawn_cli_process",
    "terminate_process_tree",
    "win32_no_window_kwargs",
]
