"""Cross-platform CLI binary resolution, PATH augmentation, and process-tree lifecycle."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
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


def _effective_home(env: Mapping[str, str], *, platform: str) -> Path:
    if platform == "win32":
        user_profile = env.get("USERPROFILE", "").strip()
        if user_profile:
            return Path(user_profile)
    else:
        home_env = env.get("HOME", "").strip()
        if home_env:
            return Path(home_env)
    return Path.home()


def _pathsep_for(platform: str) -> str:
    return ";" if platform == "win32" else ":"


def _windows_pathext(env: Mapping[str, str]) -> tuple[str, ...]:
    raw = env.get("PATHEXT", "").strip()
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
        if item not in seen:
            seen.add(item)
            exts.append(item)
    return tuple(exts) or DEFAULT_WINDOWS_PATHEXT


def _is_posix_executable(path: Path) -> bool:
    if not path.is_file():
        return False
    if path.suffix.lower() == ".py":
        return True
    return os.access(path, os.X_OK)


def _exact_case_file_exists(path: Path) -> bool:
    """Verify ``path`` exists with an exact filename match (protects case-insensitive APFS)."""
    if not path.is_file():
        return False
    try:
        entries = os.listdir(path.parent)
    except OSError:
        return False
    return path.name in entries


def _match_windows_file(base: Path, pathext: tuple[str, ...]) -> Path | None:
    """Match an executable file on Windows using PATHEXT order."""
    suffix = base.suffix.lower()
    if suffix:
        if base.is_file() and (suffix in pathext or suffix == ".py"):
            return base
    for ext in pathext:
        candidate = Path(str(base) + ext)
        if candidate.is_file():
            return candidate
    if not suffix and base.is_file():
        return base
    return None


def _search_dirs_windows(
    dirs: Sequence[Path | str],
    names: Sequence[str],
    pathext: tuple[str, ...],
) -> str | None:
    for raw_dir in dirs:
        if not raw_dir:
            continue
        directory = Path(raw_dir)
        if not directory.is_dir():
            continue
        for name in names:
            found = _match_windows_file(directory / name, pathext)
            if found is not None:
                return str(found)
    return None


def _search_dirs_posix(
    dirs: Sequence[Path | str],
    names: Sequence[str],
    *,
    exact_case: bool = False,
) -> str | None:
    for raw_dir in dirs:
        if not raw_dir:
            continue
        directory = Path(raw_dir)
        if not directory.is_dir():
            continue
        for name in names:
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
    if text.startswith('"'):
        end_quote = text.find('"', 1)
        if end_quote > 1:
            text = text[1:end_quote].strip()
        else:
            text = text.strip('"').strip()
    else:
        # Remove trailing icon index like `C:\App\foo.exe,0`
        text = re.sub(r",\s*-?\d+\s*$", "", text).strip()
        # If a command string includes arguments after `.exe` / `.cmd` / `.bat`, keep up to binary.
        match = re.match(r"^(.+?\.(?:exe|cmd|bat|com))(?:\s+.*)?$", text, re.IGNORECASE)
        if match:
            text = match.group(1).strip()
    return text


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

    # 1. App Paths\<binary>.exe and <binary>
    app_path_keys: list[str] = []
    for name in names:
        app_path_keys.append(f"{name}.exe")
        app_path_keys.append(name)
    for hive in hives:
        for key_name in app_path_keys:
            subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{key_name}"
            try:
                with winreg.OpenKey(hive, subkey) as handle:
                    try:
                        val, _ = winreg.QueryValueEx(handle, "")
                        cleaned = _clean_windows_registry_path(str(val))
                        if cleaned:
                            files.append(cleaned)
                    except OSError:
                        pass
                    try:
                        path_val, _ = winreg.QueryValueEx(handle, "Path")
                        for entry in _split_path_entries(str(path_val), platform="win32"):
                            dirs.append(entry)
                    except OSError:
                        pass
            except OSError:
                continue

    # 2. Uninstall keys (InstallLocation / DisplayIcon)
    keywords = tuple(
        kw.lower()
        for kw in (*_ENGINE_APP_KEYWORDS.get(engine, (engine,)), *names)
    )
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
                                    display_name = str(dn_val)
                                except OSError:
                                    pass
                                haystack = f"{sub_name} {display_name}".lower()
                                if not any(kw in haystack for kw in keywords):
                                    continue
                                try:
                                    loc_val, _ = winreg.QueryValueEx(item_key, "InstallLocation")
                                    loc_clean = str(loc_val).strip().strip('"')
                                    if loc_clean:
                                        dirs.append(loc_clean)
                                except OSError:
                                    pass
                                try:
                                    icon_val, _ = winreg.QueryValueEx(item_key, "DisplayIcon")
                                    icon_clean = _clean_windows_registry_path(str(icon_val))
                                    if icon_clean:
                                        # DisplayIcon typically points at a GUI executable (e.g.
                                        # Claude.exe / OpenCode.exe); search its parent folder
                                        # tree for CLI helpers rather than invoking the GUI.
                                        parent = str(Path(icon_clean).parent)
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
    lower_names = {n.lower() for n in names}

    # Direct file entries first (must match one of the engine binary stems).
    for raw_file in hint.files:
        cleaned = _expand_windows_vars(_clean_windows_registry_path(raw_file), env)
        if not cleaned:
            continue
        cand = Path(cleaned)
        if cand.stem.lower() in lower_names or cand.name.lower() in lower_names:
            matched = _match_windows_file(cand, pathext)
            if matched is not None:
                return str(matched)

    # Expand directory entries into standard nested CLI locations.
    search_dirs: list[Path] = []
    seen_dirs: set[str] = set()
    rel_subdirs = (
        Path("."),
        Path("bin"),
        Path("resources"),
        Path("resources") / "bin",
        Path("resources") / "app" / "bin",
        Path("cli"),
    )
    for raw_dir in hint.dirs:
        cleaned_dir = _expand_windows_vars(raw_dir.strip().strip('"'), env)
        if not cleaned_dir:
            continue
        base = Path(cleaned_dir)
        for rel in rel_subdirs:
            candidate_dir = base if rel == Path(".") else base / rel
            key = str(candidate_dir).lower()
            if key not in seen_dirs:
                seen_dirs.add(key)
                search_dirs.append(candidate_dir)
        # Also include versioned child folders under `cli/` (e.g. OpenCode desktop).
        cli_root = base / "cli"
        if cli_root.is_dir():
            try:
                for child in sorted(cli_root.iterdir(), reverse=True):
                    if child.is_dir():
                        key = str(child).lower()
                        if key not in seen_dirs:
                            seen_dirs.add(key)
                            search_dirs.append(child)
            except OSError:
                pass
    return _search_dirs_windows(search_dirs, names, pathext)


def _run_windows_where(name: str, env: Mapping[str, str]) -> Sequence[str]:
    """Invoke ``where.exe`` without showing a console window."""
    try:
        proc = subprocess.run(
            ["where.exe", name],
            capture_output=True,
            text=True,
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
    local_app = env.get("LOCALAPPDATA", "").strip()
    if not local_app:
        return ()
    return (Path(local_app) / "Microsoft" / "WindowsApps",)


def _windows_known_bin_dirs(env: Mapping[str, str]) -> tuple[Path, ...]:
    local_app = env.get("LOCALAPPDATA", "").strip()
    app_data = env.get("APPDATA", "").strip()
    prog_files = env.get("ProgramFiles", "").strip()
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
                Path(local_app) / "Programs",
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
    local_app = env.get("LOCALAPPDATA", "").strip()
    app_data = env.get("APPDATA", "").strip()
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
            cli_root = Path(app_data) / "ai.opencode.desktop" / "cli"
            if cli_root.is_dir():
                for child in sorted(cli_root.iterdir(), reverse=True):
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
            claude_code_root = Path(app_data) / "Claude" / "claude-code"
            if claude_code_root.is_dir():
                for child in sorted(claude_code_root.iterdir(), reverse=True):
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
        if key not in seen_bundles and bundle.is_dir():
            seen_bundles.add(key)
            bundles.append(bundle)

    for root in roots:
        for app_name in _MACOS_APP_NAMES.get(engine, ()):
            _add_bundle(root / app_name)

    keywords = tuple(kw.lower() for kw in _ENGINE_APP_KEYWORDS.get(engine, (engine,)))
    for root in roots:
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.name.endswith(".app") or not child.is_dir():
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
        cc_root = app_support / "Claude" / "claude-code"
        if cc_root.is_dir():
            for child in sorted(cc_root.iterdir(), reverse=True):
                if child.is_dir():
                    dirs.append(child)
    elif engine == "opencode":
        oc_root = app_support / "ai.opencode.desktop" / "cli"
        if oc_root.is_dir():
            for child in sorted(oc_root.iterdir(), reverse=True):
                if child.is_dir():
                    dirs.append(child)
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
    nvm_versions = home / ".nvm" / "versions" / "node"
    if nvm_versions.is_dir():
        for child in sorted(nvm_versions.iterdir(), reverse=True):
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
    _add(xdg_data / engine / "bin")
    if engine == "opencode":
        _add(xdg_data / "opencode" / "bin")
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

    nvm_versions = home / ".nvm" / "versions" / "node"
    if nvm_versions.is_dir():
        for child in sorted(nvm_versions.iterdir(), reverse=True):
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


def invalidate_discovery_cache(engine: str | None = None) -> None:
    """Invalidate cached CLI binary resolution results (and login-shell PATH on full clear)."""
    global _LOGIN_PATH_CACHE, _LOGIN_PATH_LOADED
    with _DISCOVERY_LOCK:
        if engine is None:
            _DISCOVERY_CACHE.clear()
        else:
            stale = [key for key in _DISCOVERY_CACHE if len(key) > 1 and key[1] == engine]
            for key in stale:
                _DISCOVERY_CACHE.pop(key, None)
    with _LOGIN_PATH_LOCK:
        _LOGIN_PATH_CACHE = None
        _LOGIN_PATH_LOADED = False


def _read_macos_login_path(*, platform: str | None = None) -> str:
    """One-shot login-shell PATH lookup for macOS .app bundles (2s timeout)."""
    global _LOGIN_PATH_CACHE, _LOGIN_PATH_LOADED
    eff_platform = sys.platform if platform is None else platform
    if eff_platform != "darwin":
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


def augmented_path(
    base_env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
) -> str:
    """Build an augmented PATH suitable for GUI-launched macOS .app, Windows .exe, and Linux."""
    eff_platform = sys.platform if platform is None else platform
    env = os.environ if base_env is None else base_env
    existing = env.get("PATH", "")
    parts: list[str] = _split_path_entries(existing, platform=eff_platform, env=env)
    seen: set[str] = set(parts)

    def _add(path_str: str) -> None:
        if path_str and path_str not in seen and Path(path_str).is_dir():
            seen.add(path_str)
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
    expanded = Path(cleaned).expanduser()
    if platform == "win32":
        pathext = _windows_pathext(env)
        matched = _match_windows_file(expanded, pathext)
        if matched is not None:
            return _safe_resolve(matched)
        found_raw = _search_dirs_windows(raw_path_dirs, (cleaned,), pathext)
        if found_raw:
            return found_raw
        search_path = augmented_path(env, platform="win32")
        aug_dirs = _split_path_entries(search_path, platform="win32", env=env)
        return _search_dirs_windows(aug_dirs, (cleaned,), pathext)
    if expanded.is_file():
        return _safe_resolve(expanded)
    found = _search_dirs_posix(raw_path_dirs, (cleaned,))
    if found:
        return found
    search_path = augmented_path(env, platform=platform)
    return shutil.which(cleaned, path=search_path)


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
        env.get(env_var, "").strip() if env_var else "",
        env.get("PATH", ""),
        env.get("PATHEXT", ""),
        env.get("HOME", ""),
        env.get("USERPROFILE", ""),
        env.get("LOCALAPPDATA", ""),
        env.get("APPDATA", ""),
        env.get("XDG_BIN_HOME", ""),
        env.get("XDG_DATA_HOME", ""),
        env.get("XDG_DATA_DIRS", ""),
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
    if use_cache and not has_custom_injectors:
        with _DISCOVERY_LOCK:
            if key in _DISCOVERY_CACHE:
                cached = _DISCOVERY_CACHE[key]
                if cached is None or Path(cached.path).is_file():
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
    raw_path = source_env.get("PATH", "")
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
    if env_var and source_env.get(env_var, "").strip():
        found = _resolve_explicit_candidate(
            source_env[env_var],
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
