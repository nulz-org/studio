"""Cross-platform CLI binary resolution, PATH augmentation, and process-tree lifecycle."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
from typing import Any, Callable, Mapping, Sequence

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

# Keywords used to match Windows Uninstall entries and macOS .app bundles.
_ENGINE_APP_KEYWORDS: dict[str, tuple[str, ...]] = {
    "codex": ("codex", "openai codex"),
    "claude": ("claude", "claude code"),
    "antigravity": ("antigravity", "agy"),
    "cursor": ("cursor",),
    "opencode": ("opencode",),
    "kimi": ("kimi",),
}

# Known macOS .app bundle names (checked first before general keyword scan).
_MACOS_APP_NAMES: dict[str, tuple[str, ...]] = {
    "codex": ("Codex.app", "OpenAI Codex.app"),
    "claude": ("Claude.app", "Claude Code.app"),
    "antigravity": ("Antigravity.app", "Google Antigravity.app"),
    "cursor": ("Cursor.app",),
    "opencode": ("OpenCode.app",),
    "kimi": ("Kimi.app", "Kimi Code.app"),
}

DISCOVERY_SOURCE_LABELS: dict[str, str] = {
    "manual": "manual override",
    "env": "environment variable",
    "path": "PATH",
    "login_shell_path": "macOS login shell PATH",
    "macos_app": "macOS .app bundle",
    "windows_registry": "Windows Registry",
    "windows_where": "Windows where.exe",
    "windows_apps": "WindowsApps",
    "windows_known_dir": "Windows app directory",
    "linux_xdg": "Linux XDG / package shim",
    "known_dir": "user / package directory",
}

DEFAULT_WINDOWS_PATHEXT: tuple[str, ...] = (".com", ".exe", ".bat", ".cmd")
_SUPPORTED_WINDOWS_PATHEXT: frozenset[str] = frozenset(DEFAULT_WINDOWS_PATHEXT)
_GENERIC_APP_PATH_NAMES: frozenset[str] = frozenset({"agent"})
_LOGIN_PATH_START = "__NULZ_LOGIN_PATH_START__"
_LOGIN_PATH_END = "__NULZ_LOGIN_PATH_END__"
_NATURAL_NUM_RE = re.compile(r"(\d+)")


@dataclass(frozen=True)
class ResolvedBinary:
    """Resolved CLI executable path paired with the discovery source that matched it."""

    path: str
    source: str

    @property
    def source_label(self) -> str:
        return DISCOVERY_SOURCE_LABELS.get(self.source, self.source)


@dataclass(frozen=True)
class WindowsRegistryHint:
    """Normalized path hints extracted from Windows Registry keys."""

    files: tuple[str, ...] = ()
    dirs: tuple[str, ...] = ()


WindowsRegistryReader = Callable[[str, tuple[str, ...]], WindowsRegistryHint]
WindowsWhereRunner = Callable[[str, Mapping[str, str]], Sequence[str]]


def source_label(source: str) -> str:
    """Return a user-facing label for a discovery source identifier."""
    return DISCOVERY_SOURCE_LABELS.get(source, source)


def _env_get(env: Mapping[str, str], name: str, *, platform: str) -> str:
    """Case-insensitive environment lookup on Windows, exact lookup on POSIX."""
    if platform != "win32":
        return env.get(name, "").strip()
    if name in env:
        return env[name].strip()
    upper = name.upper()
    if upper in env:
        return env[upper].strip()
    target = name.lower()
    for key, value in env.items():
        if key.lower() == target:
            return value.strip()
    return ""


def _natural_version_key(name: str) -> tuple[tuple[int, int | str], ...]:
    """Natural sort key so ``v20.11.0 > v9.0.0`` and ``1.10.0 > 1.9.0``."""
    parts: list[tuple[int, int | str]] = []
    for token in _NATURAL_NUM_RE.split(name):
        if not token:
            continue
        if token.isdigit():
            parts.append((1, int(token)))
        else:
            parts.append((0, token.lower()))
    return tuple(parts)


def _safe_is_dir(path: Path) -> bool:
    """Return True if ``path`` is a directory, treating permission/UNC/reparse errors as False."""
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    """Return True if ``path`` is a file, treating permission/UNC/reparse errors as False."""
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_sorted_subdirs(root: Path) -> tuple[Path, ...]:
    """Return immediate child directories of ``root`` sorted newest-version first."""
    if not _safe_is_dir(root):
        return ()
    try:
        children = [child for child in root.iterdir() if _safe_is_dir(child)]
    except OSError:
        return ()
    children.sort(key=lambda p: _natural_version_key(p.name), reverse=True)
    return tuple(children)


def _effective_home(env: Mapping[str, str], *, platform: str) -> Path:
    if platform == "win32":
        user_profile = _env_get(env, "USERPROFILE", platform="win32")
        if user_profile:
            return Path(user_profile)
    else:
        home_env = _env_get(env, "HOME", platform=platform)
        if home_env:
            return Path(home_env)
    return Path.home()


def _expand_user_path(raw: str, env: Mapping[str, str], *, platform: str) -> Path:
    """Expand leading ``~`` using ``env`` rather than the process global environment."""
    if raw == "~":
        return _effective_home(env, platform=platform)
    if raw.startswith("~/") or (platform == "win32" and raw.startswith("~\\")):
        return _effective_home(env, platform=platform) / raw[2:]
    return Path(raw).expanduser()


def _has_path_separator(raw: str, *, platform: str) -> bool:
    if "/" in raw:
        return True
    if platform == "win32" and ("\\" in raw or ":" in raw):
        return True
    return False


def _pathsep_for(platform: str) -> str:
    return ";" if platform == "win32" else ":"


def _windows_pathext(env: Mapping[str, str]) -> tuple[str, ...]:
    """Return executable extensions supported by ``build_cli_command`` in PATHEXT order."""
    raw = _env_get(env, "PATHEXT", platform="win32")
    if not raw:
        return DEFAULT_WINDOWS_PATHEXT
    exts: list[str] = []
    seen: set[str] = set()
    for part in raw.split(";"):
        item = part.strip().lower()
        if not item:
            continue
        if not item.startswith("."):
            item = "." + item
        if item in _SUPPORTED_WINDOWS_PATHEXT and item not in seen:
            seen.add(item)
            exts.append(item)
    return tuple(exts) or DEFAULT_WINDOWS_PATHEXT


def _is_posix_executable(path: Path) -> bool:
    if not _safe_is_file(path):
        return False
    if path.suffix.lower() == ".py":
        return True
    try:
        return os.access(path, os.X_OK)
    except OSError:
        return False


def _exact_case_file_exists(path: Path) -> bool:
    """Verify ``path`` exists with an exact filename match (protects case-insensitive APFS)."""
    if not _safe_is_file(path):
        return False
    try:
        entries = os.listdir(path.parent)
    except OSError:
        return False
    return path.name in entries


def _exact_case_windows_stem(path: Path) -> Path | None:
    """Verify ``path`` exists with an exact-case stem on Windows (allows ``.EXE``/``.CMD``)."""
    if not _safe_is_file(path):
        return None
    try:
        entries = os.listdir(path.parent)
    except OSError:
        return None
    target_stem = path.stem
    target_suffix = path.suffix.lower()
    for entry in entries:
        ep = Path(entry)
        if ep.stem == target_stem and ep.suffix.lower() == target_suffix:
            return path.parent / entry
    return None


def _match_windows_file(
    base: Path,
    pathext: tuple[str, ...],
    *,
    exact_case: bool = False,
) -> Path | None:
    """Match an executable file on Windows using supported PATHEXT order."""
    suffix = base.suffix.lower()
    if suffix:
        if _safe_is_file(base) and (suffix in _SUPPORTED_WINDOWS_PATHEXT or suffix == ".py"):
            if exact_case:
                return _exact_case_windows_stem(base)
            return base
    for ext in pathext:
        candidate = Path(str(base) + ext)
        if _safe_is_file(candidate):
            if exact_case:
                matched = _exact_case_windows_stem(candidate)
                if matched is not None:
                    return matched
            else:
                return candidate
    return None


def _search_dirs_windows(
    dirs: Sequence[Path | str],
    names: Sequence[str],
    pathext: tuple[str, ...],
    *,
    exact_case: bool = False,
) -> str | None:
    # Iterate ``names`` outer so preferred aliases (e.g. ``cursor-agent``) beat
    # generic fallbacks (e.g. ``agent``) across all search directories.
    valid_dirs = [Path(d) for d in dirs if d and _safe_is_dir(Path(d))]
    for name in names:
        for directory in valid_dirs:
            found = _match_windows_file(
                directory / name, pathext, exact_case=exact_case
            )
            if found is not None:
                return str(found)
    return None


def _search_dirs_posix(
    dirs: Sequence[Path | str],
    names: Sequence[str],
    *,
    exact_case: bool = False,
) -> str | None:
    valid_dirs = [Path(d) for d in dirs if d and _safe_is_dir(Path(d))]
    for name in names:
        for directory in valid_dirs:
            candidate = directory / name
            if not _is_posix_executable(candidate):
                continue
            if exact_case and not _exact_case_file_exists(candidate):
                continue
            return str(candidate)
    return None


_WIN_ENV_VAR_RE = re.compile(r"%([^%]+)%")


def _expand_windows_vars(raw: str, env: Mapping[str, str]) -> str:
    """Expand Windows ``%VAR%`` references against ``env`` (case-insensitive)."""
    if "%" not in raw:
        return raw
    lookup = {k.lower(): v for k, v in env.items()}

    def _replace(match: re.Match[str]) -> str:
        val = lookup.get(match.group(1).lower())
        return val if val is not None else match.group(0)

    return _WIN_ENV_VAR_RE.sub(_replace, raw)


def _safe_resolve(path: Path) -> str:
    """Resolve ``path`` safely without failing on WindowsApps reparse points (WinError 1920)."""
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _split_path_entries(
    path_value: str,
    *,
    platform: str,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    if not path_value:
        return []
    sep = _pathsep_for(platform)
    out: list[str] = []
    for part in path_value.split(sep):
        cleaned = part.strip().strip('"')
        if not cleaned:
            continue
        if platform == "win32" and env is not None:
            cleaned = _expand_windows_vars(cleaned, env)
        out.append(cleaned)
    return out


def _clean_windows_registry_path(raw: str) -> str:
    """Strip surrounding quotes and trailing icon index (e.g. ``,0``) from Registry values."""
    text = (raw or "").strip()
    if not text:
        return ""
    was_quoted = text.startswith('"')
    if was_quoted:
        end_quote = text.find('"', 1)
        if end_quote > 1:
            text = text[1:end_quote].strip()
        else:
            text = text.strip('"').strip()
    # Remove trailing icon index like `C:\App\foo.exe,0` (including inside MSI quotes).
    text = re.sub(r",\s*-?\d+\s*$", "", text).strip()
    if not was_quoted:
        # If a command string includes arguments after `.exe` / `.cmd` / `.bat`, keep up to binary.
        match = re.match(r"^(.+?\.(?:exe|cmd|bat|com))(?:\s+.*)?$", text, re.IGNORECASE)
        if match:
            text = match.group(1).strip()
    return text


def _windows_display_icon_parent(icon_clean: str) -> str:
    """Extract parent directory from a cleaned Windows ``DisplayIcon`` value.

    Accepts absolute paths and unexpanded ``REG_EXPAND_SZ`` paths starting with
    ``%VAR%`` (validated as absolute after expansion in ``_resolve_windows_registry``),
    while rejecting bare filenames such as ``claude.exe`` that would resolve to ``.``.
    """
    if not icon_clean:
        return ""
    if icon_clean.startswith("%"):
        sep_idx = max(icon_clean.rfind("\\"), icon_clean.rfind("/"))
        return icon_clean[:sep_idx] if sep_idx > 0 else ""
    icon_path = Path(icon_clean)
    if icon_path.is_absolute():
        return str(icon_path.parent)
    return ""


def _default_windows_registry_reader(
    engine: str,
    names: tuple[str, ...],
) -> WindowsRegistryHint:
    """Query HKCU/HKLM App Paths and Uninstall keys via stdlib ``winreg``."""
    if sys.platform != "win32":
        return WindowsRegistryHint()
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return WindowsRegistryHint()

    files: list[str] = []
    dirs: list[str] = []
    hives = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)

    # 1. App Paths\<binary>.exe and <binary> (skip generic names such as `agent`)
    app_path_keys: list[str] = []
    for name in names:
        if name.lower() in _GENERIC_APP_PATH_NAMES:
            continue
        app_path_keys.append(f"{name}.exe")
        app_path_keys.append(name)
    for hive in hives:
        for key_name in app_path_keys:
            subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{key_name}"
            try:
                with winreg.OpenKey(hive, subkey) as handle:
                    try:
                        val, _ = winreg.QueryValueEx(handle, "")
                        if isinstance(val, str):
                            cleaned = _clean_windows_registry_path(val)
                            if cleaned:
                                files.append(cleaned)
                    except OSError:
                        pass
                    try:
                        path_val, _ = winreg.QueryValueEx(handle, "Path")
                        if isinstance(path_val, str):
                            for entry in _split_path_entries(path_val, platform="win32"):
                                dirs.append(entry)
                    except OSError:
                        pass
            except OSError:
                continue

    # 2. Uninstall keys (InstallLocation / DisplayIcon)
    raw_keywords = _ENGINE_APP_KEYWORDS.get(engine)
    if raw_keywords is None:
        raw_keywords = (engine, *names)
    keywords = tuple(kw.lower() for kw in raw_keywords)
    uninstall_roots = (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    )
    for hive in hives:
        for root_path in uninstall_roots:
            try:
                with winreg.OpenKey(hive, root_path) as root_key:
                    idx = 0
                    while True:
                        try:
                            sub_name = winreg.EnumKey(root_key, idx)
                        except OSError:
                            break
                        idx += 1
                        try:
                            with winreg.OpenKey(root_key, sub_name) as item_key:
                                display_name = ""
                                try:
                                    dn_val, _ = winreg.QueryValueEx(item_key, "DisplayName")
                                    if isinstance(dn_val, str):
                                        display_name = dn_val
                                except OSError:
                                    pass
                                haystack = f"{sub_name} {display_name}".lower()
                                if not any(kw in haystack for kw in keywords):
                                    continue
                                try:
                                    loc_val, _ = winreg.QueryValueEx(item_key, "InstallLocation")
                                    if isinstance(loc_val, str):
                                        loc_clean = loc_val.strip().strip('"')
                                        if loc_clean:
                                            dirs.append(loc_clean)
                                except OSError:
                                    pass
                                try:
                                    icon_val, _ = winreg.QueryValueEx(item_key, "DisplayIcon")
                                    if isinstance(icon_val, str):
                                        icon_clean = _clean_windows_registry_path(icon_val)
                                        # DisplayIcon typically points at a GUI executable (e.g.
                                        # Claude.exe / OpenCode.exe); search its parent folder
                                        # tree for CLI helpers rather than invoking the GUI.
                                        parent = _windows_display_icon_parent(icon_clean)
                                        if parent:
                                            dirs.append(parent)
                                except OSError:
                                    pass
                        except OSError:
                            continue
            except OSError:
                continue

    return WindowsRegistryHint(files=tuple(files), dirs=tuple(dirs))


def _resolve_windows_registry(
    engine: str,
    names: tuple[str, ...],
    env: Mapping[str, str],
    *,
    registry_reader: WindowsRegistryReader | None = None,
) -> str | None:
    reader = _default_windows_registry_reader if registry_reader is None else registry_reader
    hint = reader(engine, names)
    pathext = _windows_pathext(env)
    exact_names = set(names)

    # Direct file entries first (must be absolute and match exact-case CLI stem so
    # case-insensitive Windows App Paths keys like `Claude.exe` do not invoke GUI apps).
    for raw_file in hint.files:
        cleaned = _expand_windows_vars(_clean_windows_registry_path(raw_file), env)
        if not cleaned:
            continue
        cand = Path(cleaned)
        if not cand.is_absolute():
            continue
        if cand.stem in exact_names or cand.name in exact_names:
            matched = _match_windows_file(cand, pathext, exact_case=True)
            if matched is not None:
                return str(matched)

    # Expand directory entries into standard nested CLI locations first so
    # helper binaries (e.g. `resources/opencode-cli.exe`, `bin/agy.exe`) win
    # over root desktop executables, then check root folders with exact-case
    # matching so capitalized GUI apps (Claude.exe / OpenCode.exe / Codex.exe)
    # are not mistaken for lowercase CLI binaries on case-insensitive NTFS.
    nested_dirs: list[Path] = []
    seen_nested: set[str] = set()
    root_dirs: list[Path] = []
    seen_roots: set[str] = set()
    rel_subdirs = (
        Path("bin"),
        Path("resources") / "app" / "bin",
        Path("resources") / "bin",
        Path("resources"),
        Path("cli"),
    )
    for raw_dir in hint.dirs:
        cleaned_dir = _expand_windows_vars(raw_dir.strip().strip('"'), env)
        if not cleaned_dir:
            continue
        base = Path(cleaned_dir)
        if not base.is_absolute():
            continue
        for rel in rel_subdirs:
            candidate_dir = base / rel
            key = str(candidate_dir).lower()
            if key not in seen_nested:
                seen_nested.add(key)
                nested_dirs.append(candidate_dir)
        # Also include versioned child folders under `cli/` (e.g. OpenCode desktop).
        for child in _safe_sorted_subdirs(base / "cli"):
            key = str(child).lower()
            if key not in seen_nested:
                seen_nested.add(key)
                nested_dirs.append(child)
        root_key = str(base).lower()
        if root_key not in seen_roots:
            seen_roots.add(root_key)
            root_dirs.append(base)

    found_nested = _search_dirs_windows(nested_dirs, names, pathext)
    if found_nested:
        return found_nested
    return _search_dirs_windows(root_dirs, names, pathext, exact_case=True)


def _run_windows_where(name: str, env: Mapping[str, str]) -> Sequence[str]:
    """Invoke ``where.exe`` without showing a console window."""
    encoding = "oem" if sys.platform == "win32" else "utf-8"
    try:
        proc = subprocess.run(
            ["where.exe", name],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding=encoding,
            errors="replace",
            timeout=2.0,
            check=False,
            env=dict(env),
            **win32_no_window_kwargs(),  # type: ignore[arg-type]
        )
    except (OSError, subprocess.TimeoutExpired):
        return ()
    if proc.returncode != 0 or not proc.stdout:
        return ()
    return tuple(line.strip() for line in proc.stdout.splitlines() if line.strip())


def _resolve_windows_where(
    names: tuple[str, ...],
    env: Mapping[str, str],
    *,
    raw_path_dirs: Sequence[str] = (),
    where_runner: WindowsWhereRunner | None = None,
) -> str | None:
    runner = _run_windows_where if where_runner is None else where_runner
    pathext = _windows_pathext(env)
    try:
        cwd_norm = _safe_resolve(Path.cwd()).lower()
    except OSError:
        cwd_norm = ""
    cwd_in_path = False
    for raw_dir in raw_path_dirs:
        if raw_dir in {".", "./", ".\\"}:
            cwd_in_path = True
            break
        if cwd_norm and _safe_resolve(Path(raw_dir)).lower() == cwd_norm:
            cwd_in_path = True
            break

    for name in names:
        for raw in runner(name, env):
            expanded = _expand_windows_vars(raw.strip().strip('"'), env)
            if not expanded:
                continue
            cand = Path(expanded)
            matched = _match_windows_file(cand, pathext)
            if matched is None:
                continue
            if cwd_norm and not cwd_in_path:
                if _safe_resolve(matched.parent).lower() == cwd_norm:
                    continue
            return str(matched)
    return None


def _windows_apps_dirs(env: Mapping[str, str]) -> tuple[Path, ...]:
    local_app = _env_get(env, "LOCALAPPDATA", platform="win32")
    if not local_app:
        return ()
    return (Path(local_app) / "Microsoft" / "WindowsApps",)


def _windows_known_bin_dirs(env: Mapping[str, str]) -> tuple[Path, ...]:
    local_app = _env_get(env, "LOCALAPPDATA", platform="win32")
    app_data = _env_get(env, "APPDATA", platform="win32")
    prog_files = _env_get(env, "ProgramFiles", platform="win32")
    home = _effective_home(env, platform="win32")
    dirs: list[Path] = []
    if app_data:
        dirs.append(Path(app_data) / "npm")
    if local_app:
        dirs.extend(
            [
                Path(local_app) / "agy" / "bin",
                Path(local_app) / "Programs" / "OpenAI" / "Codex" / "bin",
                Path(local_app) / "Programs" / "ai.opencode.desktop" / "resources",
                Path(local_app) / "Programs" / "Antigravity" / "bin",
                Path(local_app) / "Programs" / "cursor" / "resources" / "app" / "bin",
                Path(local_app) / "Microsoft" / "WinGet" / "Links",
            ]
        )
    if prog_files:
        dirs.append(Path(prog_files) / "nodejs")
    dirs.extend(
        [
            home / ".local" / "bin",
            home / ".cargo" / "bin",
            home / ".bun" / "bin",
            home / ".opencode" / "bin",
            home / "scoop" / "shims",
        ]
    )
    return tuple(dirs)


def _windows_engine_candidates(
    engine: str, env: Mapping[str, str]
) -> tuple[Path, ...]:
    """Known Windows desktop/standalone CLI locations when not on PATH."""
    local_app = _env_get(env, "LOCALAPPDATA", platform="win32")
    app_data = _env_get(env, "APPDATA", platform="win32")
    home = _effective_home(env, platform="win32")
    out: list[Path] = []
    if engine == "antigravity":
        if local_app:
            out.append(Path(local_app) / "agy" / "bin" / "agy.exe")
            out.append(Path(local_app) / "Programs" / "Antigravity" / "bin" / "agy.cmd")
            out.append(Path(local_app) / "Programs" / "Antigravity" / "bin" / "agy.exe")
            out.append(
                Path(local_app)
                / "Programs"
                / "Antigravity"
                / "resources"
                / "app"
                / "bin"
                / "agy.cmd"
            )
    elif engine == "opencode":
        if local_app:
            out.append(
                Path(local_app)
                / "Programs"
                / "ai.opencode.desktop"
                / "resources"
                / "opencode-cli.exe"
            )
            out.append(
                Path(local_app) / "Programs" / "OpenCode" / "resources" / "opencode-cli.exe"
            )
        if app_data:
            for child in _safe_sorted_subdirs(
                Path(app_data) / "ai.opencode.desktop" / "cli"
            ):
                out.append(child / "opencode-cli.exe")
        out.append(home / ".opencode" / "bin" / "opencode.exe")
    elif engine == "codex":
        if local_app:
            out.append(Path(local_app) / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe")
            out.append(Path(local_app) / "Programs" / "Codex" / "bin" / "codex.exe")
            out.append(
                Path(local_app) / "Programs" / "OpenAI" / "Codex" / "resources" / "codex.exe"
            )
        if app_data:
            out.append(Path(app_data) / "npm" / "codex.cmd")
    elif engine == "claude":
        out.append(home / ".local" / "bin" / "claude.exe")
        if local_app:
            out.append(Path(local_app) / "Programs" / "claude-code" / "claude.exe")
        if app_data:
            for child in _safe_sorted_subdirs(Path(app_data) / "Claude" / "claude-code"):
                out.append(child / "claude.exe")
            out.append(Path(app_data) / "npm" / "claude.cmd")
    elif engine == "cursor":
        if local_app:
            out.append(
                Path(local_app)
                / "Programs"
                / "cursor"
                / "resources"
                / "app"
                / "bin"
                / "cursor-agent.cmd"
            )
            out.append(Path(local_app) / "cursor-agent" / "cursor-agent.exe")
    elif engine == "kimi":
        out.append(home / ".local" / "bin" / "kimi.exe")
        if local_app:
            out.append(Path(local_app) / "Programs" / "kimi" / "kimi.exe")
    return tuple(out)


def _macos_app_bundle_dirs(
    engine: str,
    env: Mapping[str, str],
    *,
    app_roots: Sequence[Path] | None = None,
) -> tuple[Path, ...]:
    """Candidate embedded CLI helper directories inside macOS ``.app`` bundles."""
    home = _effective_home(env, platform="darwin")
    roots = (
        tuple(app_roots)
        if app_roots is not None
        else (Path("/Applications"), home / "Applications")
    )
    bundles: list[Path] = []
    seen_bundles: set[str] = set()

    def _add_bundle(bundle: Path) -> None:
        key = str(bundle)
        if key not in seen_bundles and _safe_is_dir(bundle):
            seen_bundles.add(key)
            bundles.append(bundle)

    for root in roots:
        for app_name in _MACOS_APP_NAMES.get(engine, ()):
            _add_bundle(root / app_name)

    keywords = tuple(kw.lower() for kw in _ENGINE_APP_KEYWORDS.get(engine, (engine,)))
    for root in roots:
        if not _safe_is_dir(root):
            continue
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.name.endswith(".app") or not _safe_is_dir(child):
                continue
            stem_lower = child.stem.lower()
            if any(kw in stem_lower for kw in keywords):
                _add_bundle(child)

    dirs: list[Path] = []
    for bundle in bundles:
        contents = bundle / "Contents"
        dirs.extend(
            [
                contents / "Resources" / "app" / "bin",
                contents / "Resources" / "bin",
                contents / "Resources",
                contents / "MacOS",
            ]
        )

    # Desktop-managed CLI binaries in ~/Library/Application Support.
    app_support = home / "Library" / "Application Support"
    if engine == "claude":
        dirs.extend(_safe_sorted_subdirs(app_support / "Claude" / "claude-code"))
    elif engine == "opencode":
        dirs.extend(_safe_sorted_subdirs(app_support / "ai.opencode.desktop" / "cli"))
    return tuple(dirs)


def _macos_known_bin_dirs(
    env: Mapping[str, str],
    *,
    system_roots: Sequence[Path] | None = None,
) -> tuple[Path, ...]:
    home = _effective_home(env, platform="darwin")
    sys_dirs = (
        tuple(system_roots)
        if system_roots is not None
        else (
            Path("/opt/homebrew/bin"),
            Path("/opt/homebrew/sbin"),
            Path("/usr/local/bin"),
        )
    )
    dirs: list[Path] = [
        home / ".local" / "bin",
        home / ".cargo" / "bin",
        home / ".bun" / "bin",
        home / ".opencode" / "bin",
        home / ".npm-global" / "bin",
        home / ".volta" / "bin",
        home / ".asdf" / "shims",
        home / ".mise" / "shims",
        *sys_dirs,
    ]
    for child in _safe_sorted_subdirs(home / ".nvm" / "versions" / "node"):
        dirs.append(child / "bin")
    return tuple(dirs)


def _linux_xdg_and_shim_dirs(
    engine: str,
    env: Mapping[str, str],
    *,
    system_roots: Sequence[Path] | None = None,
) -> tuple[Path, ...]:
    """XDG data/bin paths, Snap/Flatpak/Homebrew-Linux shims, and user profile bins."""
    home = _effective_home(env, platform="linux")
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        key = str(p)
        if key not in seen:
            seen.add(key)
            dirs.append(p)

    xdg_bin = env.get("XDG_BIN_HOME", "").strip()
    if xdg_bin:
        _add(Path(xdg_bin))
    _add(home / ".local" / "bin")

    xdg_data_raw = env.get("XDG_DATA_HOME", "").strip()
    xdg_data = Path(xdg_data_raw) if xdg_data_raw else (home / ".local" / "share")
    _add(xdg_data.parent / "bin")
    if engine:
        _add(xdg_data / engine / "bin")
    _add(xdg_data / "fnm" / "aliases" / "default" / "bin")
    _add(xdg_data / "flatpak" / "exports" / "bin")

    xdg_data_dirs_raw = env.get("XDG_DATA_DIRS", "").strip()
    for raw_dir in (
        xdg_data_dirs_raw.split(":") if xdg_data_dirs_raw else ["/usr/local/share", "/usr/share"]
    ):
        cleaned = raw_dir.strip()
        if cleaned:
            _add(Path(cleaned) / "flatpak" / "exports" / "bin")

    # Snap, Flatpak, and Homebrew-Linux shims
    sys_dirs = (
        tuple(system_roots)
        if system_roots is not None
        else (
            Path("/snap/bin"),
            Path("/var/lib/flatpak/exports/bin"),
            Path("/home/linuxbrew/.linuxbrew/bin"),
            Path("/home/linuxbrew/.linuxbrew/sbin"),
            Path("/usr/local/bin"),
        )
    )
    for p in sys_dirs:
        _add(p)

    _add(home / ".linuxbrew" / "bin")
    _add(home / ".cargo" / "bin")
    _add(home / ".bun" / "bin")
    _add(home / ".opencode" / "bin")
    _add(home / ".npm-global" / "bin")
    _add(home / ".volta" / "bin")
    _add(home / ".asdf" / "shims")
    _add(home / ".mise" / "shims")

    for child in _safe_sorted_subdirs(home / ".nvm" / "versions" / "node"):
        _add(child / "bin")
    return tuple(dirs)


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

_DISCOVERY_LOCK = threading.Lock()
_DISCOVERY_CACHE: dict[tuple[str, ...], ResolvedBinary | None] = {}
_DISCOVERY_GEN: int = 0


def invalidate_discovery_cache(engine: str | None = None) -> None:
    """Invalidate cached CLI binary resolution results and the macOS login-shell PATH cache."""
    global _LOGIN_PATH_CACHE, _LOGIN_PATH_LOADED, _DISCOVERY_GEN
    with _DISCOVERY_LOCK:
        _DISCOVERY_GEN += 1
        if engine is None:
            _DISCOVERY_CACHE.clear()
        else:
            stale = [key for key in _DISCOVERY_CACHE if len(key) > 1 and key[1] == engine]
            for key in stale:
                _DISCOVERY_CACHE.pop(key, None)
    with _LOGIN_PATH_LOCK:
        _LOGIN_PATH_CACHE = None
        _LOGIN_PATH_LOADED = False


def _extract_login_path_output(stdout: str) -> str:
    """Extract the sentinel-delimited PATH payload from login-shell stdout."""
    start = stdout.find(_LOGIN_PATH_START)
    if start < 0:
        return ""
    start += len(_LOGIN_PATH_START)
    end = stdout.find(_LOGIN_PATH_END, start)
    if end < 0:
        return ""
    return stdout[start:end].strip()


def _macos_login_path_command(shell: str) -> list[str]:
    """Build a login-shell command that prints ``$PATH`` delimited by sentinel markers."""
    shell_name = Path(shell).name.lower()
    if shell_name == "fish":
        return [
            shell,
            "-lc",
            f'printf "{_LOGIN_PATH_START}%s{_LOGIN_PATH_END}" (string join : $PATH)',
        ]
    if shell_name in {"nu", "xonsh", "pwsh", "powershell"}:
        shell = "/bin/zsh"
    return [shell, "-lc", f'printf "{_LOGIN_PATH_START}%s{_LOGIN_PATH_END}" "$PATH"']


def _run_macos_login_shell(shell: str) -> str:
    try:
        proc = subprocess.run(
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
    global _LOGIN_PATH_CACHE, _LOGIN_PATH_LOADED
    eff_platform = sys.platform if platform is None else platform
    if sys.platform != "darwin" or eff_platform != "darwin":
        return ""
    with _LOGIN_PATH_LOCK:
        if _LOGIN_PATH_LOADED:
            return _LOGIN_PATH_CACHE or ""
        _LOGIN_PATH_LOADED = True
        shell = os.environ.get("SHELL") or "/bin/zsh"
        found = _run_macos_login_shell(shell)
        if not found and shell != "/bin/zsh":
            found = _run_macos_login_shell("/bin/zsh")
        _LOGIN_PATH_CACHE = found
        return _LOGIN_PATH_CACHE or ""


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
    is_path_spec = _has_path_separator(cleaned, platform=platform)
    if is_path_spec:
        expanded = _expand_user_path(cleaned, env, platform=platform)
        # Preserve symlinks (use abspath, not resolve) so argv[0]-sensitive shims
        # such as Snap (/snap/bin/<tool> -> /usr/bin/snap) and Volta stay intact.
        if platform == "win32":
            pathext = _windows_pathext(env)
            matched = _match_windows_file(expanded, pathext)
            return os.path.abspath(str(matched)) if matched is not None else None
        if _is_posix_executable(expanded):
            return os.path.abspath(str(expanded))
        return None
    # Bare command name: search PATH and augmented_path only (never hijack via CWD).
    if platform == "win32":
        pathext = _windows_pathext(env)
        found_raw = _search_dirs_windows(raw_path_dirs, (cleaned,), pathext)
        if found_raw:
            return found_raw
        search_path = augmented_path(env, platform="win32")
        aug_dirs = _split_path_entries(search_path, platform="win32", env=env)
        return _search_dirs_windows(aug_dirs, (cleaned,), pathext)
    found = _search_dirs_posix(raw_path_dirs, (cleaned,))
    if found:
        return found
    search_path = augmented_path(env, platform=platform)
    aug_dirs = _split_path_entries(search_path, platform=platform)
    return _search_dirs_posix(aug_dirs, (cleaned,))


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


def resolve_engine_binary_info(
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
    """Resolve a CLI binary for ``engine`` along with the discovery source that matched it.

    Resolution priority:
    1. Manual override (``configured_path``)
    2. Environment variable override (``ENGINE_ENV_VARS``)
    3. Current ``PATH``
    4. OS-native discovery (Windows Registry / ``where.exe`` / WindowsApps / app dirs;
       macOS login-shell ``PATH`` / ``.app`` bundles / Homebrew & user shims;
       Linux XDG / Snap / Flatpak / Linuxbrew / user profile bins)

    Never scans on dashboard startup; call only when the user opens/refreshes
    Agent Settings, selects an engine, or launches a turn/model query.
    """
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
        cache_gen = _DISCOVERY_GEN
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
            if _DISCOVERY_GEN == cache_gen:
                _DISCOVERY_CACHE[key] = result
    return result


def _resolve_engine_binary_uncached(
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
        if found:
            return ResolvedBinary(path=found, source="manual")
        return None

    # 2. Environment variable override
    env_var = ENGINE_ENV_VARS.get(engine)
    env_override = _env_get(source_env, env_var, platform=platform) if env_var else ""
    if env_override:
        found = _resolve_explicit_candidate(
            env_override,
            raw_path_dirs=raw_path_dirs,
            env=source_env,
            platform=platform,
        )
        if found:
            return ResolvedBinary(path=found, source="env")

    # 3. Current PATH
    if platform == "win32":
        pathext = _windows_pathext(source_env)
        found = _search_dirs_windows(raw_path_dirs, names, pathext)
        if found:
            return ResolvedBinary(path=found, source="path")
    else:
        found = _search_dirs_posix(raw_path_dirs, names)
        if found:
            return ResolvedBinary(path=found, source="path")

    # 4. OS-native discovery
    if platform == "win32":
        pathext = _windows_pathext(source_env)
        found_where = _resolve_windows_where(
            names,
            source_env,
            raw_path_dirs=raw_path_dirs,
            where_runner=where_runner,
        )
        if found_where:
            return ResolvedBinary(path=found_where, source="windows_where")

        found_reg = _resolve_windows_registry(
            engine, names, source_env, registry_reader=registry_reader
        )
        if found_reg:
            return ResolvedBinary(path=found_reg, source="windows_registry")

        found_apps = _search_dirs_windows(_windows_apps_dirs(source_env), names, pathext)
        if found_apps:
            return ResolvedBinary(path=found_apps, source="windows_apps")

        for candidate_path in _windows_engine_candidates(engine, source_env):
            matched = _match_windows_file(candidate_path, pathext)
            if matched is not None:
                return ResolvedBinary(path=str(matched), source="windows_known_dir")

        found_known = _search_dirs_windows(_windows_known_bin_dirs(source_env), names, pathext)
        if found_known:
            return ResolvedBinary(path=found_known, source="windows_known_dir")
        return None

    if platform == "darwin":
        login_path = (
            _read_macos_login_path(platform="darwin")
            if macos_login_path is None
            else macos_login_path
        )
        if login_path:
            login_dirs = _split_path_entries(login_path, platform="darwin")
            found_login = _search_dirs_posix(login_dirs, names)
            if found_login:
                return ResolvedBinary(path=found_login, source="login_shell_path")

        app_dirs = _macos_app_bundle_dirs(engine, source_env, app_roots=macos_app_roots)
        found_app = _search_dirs_posix(app_dirs, names, exact_case=True)
        if found_app:
            return ResolvedBinary(path=found_app, source="macos_app")

        found_known = _search_dirs_posix(
            _macos_known_bin_dirs(source_env, system_roots=macos_system_roots), names
        )
        if found_known:
            return ResolvedBinary(path=found_known, source="known_dir")
        return None

    # Linux and other POSIX platforms
    linux_dirs = _linux_xdg_and_shim_dirs(
        engine, source_env, system_roots=linux_system_roots
    )
    found_linux = _search_dirs_posix(linux_dirs, names)
    if found_linux:
        return ResolvedBinary(path=found_linux, source="linux_xdg")
    return None


def resolve_engine_binary(
    engine: str,
    *,
    configured_path: str = "",
    env: Mapping[str, str] | None = None,
    use_cache: bool = True,
) -> str | None:
    """Resolve an explicit, PATH, or OS-native CLI binary path for ``engine``.

    Never scans on dashboard startup; call only when the user selects an engine
    or launches a turn/model query.
    """
    info = resolve_engine_binary_info(
        engine,
        configured_path=configured_path,
        env=env,
        use_cache=use_cache,
    )
    return info.path if info is not None else None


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
    aug = augmented_path(env)
    if sys.platform == "win32":
        for existing_key in [k for k in env if k.lower() == "path" and k != "PATH"]:
            env.pop(existing_key, None)
    env["PATH"] = aug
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
