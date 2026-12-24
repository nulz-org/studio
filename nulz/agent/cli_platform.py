"""Platform-specific path, environment, and directory search helpers for CLI discovery."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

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
    "codex": ("Codex.app", "OpenAI Codex.app", "ChatGPT.app"),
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
    "windows_package": "Windows desktop package",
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
_WIN_ENV_VAR_RE = re.compile(r"%([^%]+)%")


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
    return "/" in raw or (platform == "win32" and ("\\" in raw or ":" in raw))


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
        entries = [entry.name for entry in path.parent.iterdir()]
    except OSError:
        return False
    return path.name in entries


def _exact_case_windows_stem(path: Path) -> Path | None:
    """Verify ``path`` exists with an exact-case stem on Windows (allows ``.EXE``/``.CMD``)."""
    if not _safe_is_file(path):
        return None
    try:
        entries = list(path.parent.iterdir())
    except OSError:
        return None
    target_stem = path.stem
    target_suffix = path.suffix.lower()
    for entry in entries:
        if entry.stem == target_stem and entry.suffix.lower() == target_suffix:
            return entry
    return None


def _match_windows_file(
    base: Path,
    pathext: tuple[str, ...],
    *,
    exact_case: bool = False,
) -> Path | None:
    """Match an executable file on Windows using supported PATHEXT order."""
    suffix = base.suffix.lower()
    if suffix and _safe_is_file(base) and (suffix in _SUPPORTED_WINDOWS_PATHEXT or suffix == ".py"):
        return _exact_case_windows_stem(base) if exact_case else base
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
    valid_dirs = [Path(d) for d in dirs if d and _safe_is_dir(Path(d))]
    for name in names:
        for directory in valid_dirs:
            found = _match_windows_file(directory / name, pathext, exact_case=exact_case)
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
        text = text[1:end_quote].strip() if end_quote > 1 else text.strip('"').strip()
    # Remove trailing icon index like `C:\App\foo.exe,0` (including inside MSI quotes).
    text = re.sub(r",\s*-?\d+\s*$", "", text).strip()
    if not was_quoted:
        match = re.match(r"^(.+?\.(?:exe|cmd|bat|com))(?:\s+.*)?$", text, re.IGNORECASE)
        if match:
            text = str(match.group(1)).strip()
    return text


def _windows_display_icon_parent(icon_clean: str) -> str:
    """Extract parent directory from a cleaned Windows ``DisplayIcon`` value."""
    if not icon_clean:
        return ""
    if icon_clean.startswith("%"):
        sep_idx = max(icon_clean.rfind("\\"), icon_clean.rfind("/"))
        return icon_clean[:sep_idx] if sep_idx > 0 else ""
    icon_path = Path(icon_clean)
    if icon_path.is_absolute():
        return str(icon_path.parent)
    return ""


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


def _windows_engine_candidates(engine: str, env: Mapping[str, str]) -> tuple[Path, ...]:
    """Known Windows desktop/standalone CLI locations when not on PATH."""
    local_app = _env_get(env, "LOCALAPPDATA", platform="win32")
    app_data = _env_get(env, "APPDATA", platform="win32")
    home = _effective_home(env, platform="win32")
    la = Path(local_app) if local_app else None
    ad = Path(app_data) if app_data else None
    return _windows_candidates_for_engine(engine, home, la, ad)


def _windows_candidates_for_engine(
    engine: str,
    home: Path,
    la: Path | None,
    ad: Path | None,
) -> tuple[Path, ...]:
    static_local: dict[str, tuple[Path, ...]] = {
        "antigravity": (
            Path("agy/bin/agy.exe"),
            Path("Programs/Antigravity/bin/agy.cmd"),
            Path("Programs/Antigravity/bin/agy.exe"),
            Path("Programs/Antigravity/resources/app/bin/agy.cmd"),
        ),
        "opencode": (
            Path("Programs/ai.opencode.desktop/resources/opencode-cli.exe"),
            Path("Programs/OpenCode/resources/opencode-cli.exe"),
        ),
        "codex": (
            Path("Programs/OpenAI/Codex/bin/codex.exe"),
            Path("Programs/Codex/bin/codex.exe"),
        ),
        "claude": (Path("Programs/claude-code/claude.exe"),),
        "cursor": (
            Path("Programs/cursor/resources/app/bin/cursor-agent.cmd"),
            Path("cursor-agent/cursor-agent.exe"),
            Path("cursor-agent/cursor-agent.cmd"),
            Path("cursor-agent/agent.cmd"),
        ),
        "kimi": (Path("Programs/kimi/kimi.exe"),),
    }
    out: list[Path] = []
    if engine == "claude":
        out.append(home / ".local" / "bin" / "claude.exe")
    elif engine == "kimi":
        out.append(home / ".local" / "bin" / "kimi.exe")
    if la is not None:
        out.extend(la / rel for rel in static_local.get(engine, ()))
    if ad is not None:
        if engine == "opencode":
            out.extend(
                child / "opencode-cli.exe"
                for child in _safe_sorted_subdirs(ad / "ai.opencode.desktop" / "cli")
            )
        elif engine == "codex":
            out.append(ad / "npm" / "codex.cmd")
        elif engine == "claude":
            out.extend(
                child / "claude.exe"
                for child in _safe_sorted_subdirs(ad / "Claude" / "claude-code")
            )
            out.append(ad / "npm" / "claude.cmd")
    if engine == "opencode":
        out.append(home / ".opencode" / "bin" / "opencode.exe")
    return tuple(out)


def _discover_macos_bundles(engine: str, roots: tuple[Path, ...]) -> list[Path]:
    app_names = _MACOS_APP_NAMES.get(engine, ())
    bundles = [root / name for root in roots for name in app_names]
    keywords = tuple(kw.lower() for kw in _ENGINE_APP_KEYWORDS.get(engine, (engine,)))
    for root in roots:
        try:
            with os.scandir(root) as entries:
                for child in sorted(entries, key=lambda e: e.name):
                    if child.name.lower().endswith(".app"):
                        if any(kw in child.name.lower() for kw in keywords):
                            bundles.append(Path(child.path))
                    elif not child.name.startswith(".") and child.is_dir(follow_symlinks=False):
                        bundles.extend(Path(child.path) / name for name in app_names)
        except OSError:
            continue
    return [bundle for bundle in dict.fromkeys(bundles) if _safe_is_dir(bundle)]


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
    dirs: list[Path] = []
    for bundle in _discover_macos_bundles(engine, roots):
        contents = bundle / "Contents"
        dirs.extend(
            [
                contents / "Resources" / "app" / "bin",
                contents / "Resources" / "bin",
                contents / "Resources",
                contents / "MacOS",
            ]
        )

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
    dirs.extend(
        child / "bin" for child in _safe_sorted_subdirs(home / ".nvm" / "versions" / "node")
    )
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

    for rel in (
        Path(".linuxbrew/bin"),
        Path(".cargo/bin"),
        Path(".bun/bin"),
        Path(".opencode/bin"),
        Path(".npm-global/bin"),
        Path(".volta/bin"),
        Path(".asdf/shims"),
        Path(".mise/shims"),
    ):
        _add(home / rel)

    for child in _safe_sorted_subdirs(home / ".nvm" / "versions" / "node"):
        _add(child / "bin")
    return tuple(dirs)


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
