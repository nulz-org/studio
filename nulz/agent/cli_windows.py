"""Windows package, Registry and where.exe discovery helpers for agent CLI binaries."""

from __future__ import annotations

import os
import re
import sys
from contextlib import suppress
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

from nulz.agent.cli_platform import (
    _ENGINE_APP_KEYWORDS,
    _GENERIC_APP_PATH_NAMES,
    ResolvedBinary,
    WindowsRegistryHint,
    WindowsWhereRunner,
    _clean_windows_registry_path,
    _env_get,
    _expand_windows_vars,
    _match_windows_file,
    _natural_version_key,
    _safe_is_file,
    _safe_resolve,
    _safe_sorted_subdirs,
    _search_dirs_windows,
    _split_path_entries,
    _windows_display_icon_parent,
    _windows_known_bin_dirs,
    _windows_pathext,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


# Package family names are stable across Store updates and CPU architectures.
_DESKTOP_HELPERS = {
    "codex": (
        "OpenAI.Codex_2p2nqsd0c76g0",
        ("Codex", "OpenAI/Codex"),
        "resources/codex.exe",
    ),
}
_ERROR_INSUFFICIENT_BUFFER = 122


def _package_roots(family: str) -> list[Path]:
    """Ask AppModel for the current user's installations without listing WindowsApps."""
    if sys.platform != "win32":
        return []
    import ctypes  # noqa: PLC0415

    try:
        kernel = ctypes.windll.kernel32
        packages = kernel.GetPackagesByPackageFamily
        get_path = kernel.GetPackagePathByFullName
        count, size = ctypes.c_uint32(), ctypes.c_uint32()
        args = (family, ctypes.byref(count))
        if packages(*args, None, ctypes.byref(size), None) != _ERROR_INSUFFICIENT_BUFFER:
            return []
        names = (ctypes.c_wchar_p * count.value)()
        buffer = ctypes.create_unicode_buffer(size.value)
        if packages(*args, names, ctypes.byref(size), buffer):
            return []
        roots = []
        for name in sorted(filter(None, names), key=_natural_version_key, reverse=True):
            length = ctypes.c_uint32()
            if get_path(name, ctypes.byref(length), None) != _ERROR_INSUFFICIENT_BUFFER:
                continue
            path = ctypes.create_unicode_buffer(length.value)
            if get_path(name, ctypes.byref(length), path) == 0:
                roots.append(Path(path.value))
    except (AttributeError, OSError):
        return []
    return roots


def _user_installed_helper(engine: str, local: Path) -> Path | None:
    if engine == "claude":
        # MSIX redirects the desktop app's roaming data into its per-user cache.
        versions = local / "Packages/Claude_pzs8sxrjxfjjc/LocalCache/Roaming/Claude/claude-code"
        for version in _safe_sorted_subdirs(versions):
            if all(part.isdecimal() for part in version.name.split(".")) and _safe_is_file(
                version / "claude.exe"
            ):
                return version / "claude.exe"
    return None


def resolve_desktop_helper(
    engine: str, env: Mapping[str, str], registry_roots: Sequence[Path]
) -> ResolvedBinary | None:
    """Check exact helper paths only after standalone CLI discovery has failed."""
    local = _env_get(env, "LOCALAPPDATA", platform="win32")
    local_root = Path(local) if local and Path(local).is_absolute() else None
    user_helper = _user_installed_helper(engine, local_root) if local_root else None
    if user_helper is not None:
        return ResolvedBinary(path=str(user_helper), source="windows_known_dir")
    spec = _DESKTOP_HELPERS.get(engine)
    if spec is None:
        return None
    family, apps, relative = spec
    registered = _installed_helper(registry_roots, relative)
    if registered is not None:
        return ResolvedBinary(path=str(registered), source="windows_registry")
    program_files = _env_get(env, "ProgramFiles", platform="win32")
    roots = [local_root / "Programs"] if local_root else []
    if program_files:
        roots.append(Path(program_files))
    candidate = _installed_helper([root / app for root in roots for app in apps], relative)
    if candidate is not None:
        return ResolvedBinary(path=str(candidate), source="windows_known_dir")
    for root in _package_roots(family):
        if root.is_absolute() and _safe_is_file(root / "app" / relative):
            return ResolvedBinary(path=str(root / "app" / relative), source="windows_package")
    return None


def _installed_helper(roots: Sequence[Path], relative: str) -> Path | None:
    for root in roots:
        if root.is_absolute():
            for path in (root / relative, root / "app" / relative):
                if _safe_is_file(path):
                    return path
    return None


def _query_app_paths(
    winreg_mod: Any,  # noqa: ANN401
    hives: tuple[Any, ...],
    names: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    files: list[str] = []
    dirs: list[str] = []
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
                with winreg_mod.OpenKey(hive, subkey) as handle:
                    with suppress(OSError):
                        val, _ = winreg_mod.QueryValueEx(handle, "")
                        if isinstance(val, str):
                            cleaned = _clean_windows_registry_path(val)
                            if cleaned:
                                files.append(cleaned)
                    with suppress(OSError):
                        path_val, _ = winreg_mod.QueryValueEx(handle, "Path")
                        if isinstance(path_val, str):
                            dirs.extend(_split_path_entries(path_val, platform="win32"))
            except OSError:
                continue
    return files, dirs


def _read_uninstall_item_dirs(
    winreg_mod: Any,  # noqa: ANN401
    root_key: Any,  # noqa: ANN401
    sub_name: str,
    keywords: tuple[str, ...],
) -> list[str]:
    dirs: list[str] = []
    try:
        with winreg_mod.OpenKey(root_key, sub_name) as item_key:
            display_name = ""
            with suppress(OSError):
                dn_val, _ = winreg_mod.QueryValueEx(item_key, "DisplayName")
                if isinstance(dn_val, str):
                    display_name = dn_val
            haystack = f"{sub_name} {display_name}".lower()
            if not any(kw in haystack for kw in keywords):
                return dirs
            with suppress(OSError):
                loc_val, _ = winreg_mod.QueryValueEx(item_key, "InstallLocation")
                if isinstance(loc_val, str):
                    loc_clean = loc_val.strip().strip('"')
                    if loc_clean:
                        dirs.append(loc_clean)
            with suppress(OSError):
                icon_val, _ = winreg_mod.QueryValueEx(item_key, "DisplayIcon")
                if isinstance(icon_val, str):
                    parent = _windows_display_icon_parent(_clean_windows_registry_path(icon_val))
                    if parent:
                        dirs.append(parent)
    except OSError:
        return dirs
    return dirs


def _query_uninstall_dirs(
    winreg_mod: Any,  # noqa: ANN401
    hives: tuple[Any, ...],
    engine: str,
    names: tuple[str, ...],
) -> list[str]:
    raw_keywords = _ENGINE_APP_KEYWORDS.get(engine)
    if raw_keywords is None:
        raw_keywords = (engine, *names)
    keywords = tuple(kw.lower() for kw in raw_keywords)
    uninstall_roots = (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    )
    dirs: list[str] = []
    for hive in hives:
        for root_path in uninstall_roots:
            try:
                with winreg_mod.OpenKey(hive, root_path) as root_key:
                    idx = 0
                    while True:
                        try:
                            sub_name = winreg_mod.EnumKey(root_key, idx)
                        except OSError:
                            break
                        idx += 1
                        dirs.extend(
                            _read_uninstall_item_dirs(winreg_mod, root_key, sub_name, keywords)
                        )
            except OSError:
                continue
    return dirs


def _default_windows_registry_reader(
    engine: str,
    names: tuple[str, ...],
) -> WindowsRegistryHint:
    """Query HKCU/HKLM App Paths and Uninstall keys via stdlib ``winreg``."""
    if sys.platform != "win32":
        return WindowsRegistryHint()
    try:
        import winreg  # noqa: PLC0415
    except ImportError:
        return WindowsRegistryHint()

    hives = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)
    files, dirs = _query_app_paths(winreg, hives, names)
    dirs.extend(_query_uninstall_dirs(winreg, hives, engine, names))
    return WindowsRegistryHint(files=tuple(files), dirs=tuple(dirs))


def _expand_registry_dirs(
    raw_dirs: tuple[str, ...],
    env: Mapping[str, str],
) -> tuple[list[Path], list[Path]]:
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
    for raw_dir in raw_dirs:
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
        for child in _safe_sorted_subdirs(base / "cli"):
            key = str(child).lower()
            if key not in seen_nested:
                seen_nested.add(key)
                nested_dirs.append(child)
        root_key = str(base).lower()
        if root_key not in seen_roots:
            seen_roots.add(root_key)
            root_dirs.append(base)
    return nested_dirs, root_dirs


def resolve_registry_cli(
    engine: str, names: tuple[str, ...], env: Mapping[str, str], hint: WindowsRegistryHint
) -> tuple[str | None, list[Path]]:
    """Return a standalone CLI and retain install roots for the desktop fallback."""
    pathext = _windows_pathext(env)
    exact_names = set(names)

    dirs = list(hint.dirs)
    for raw_file in hint.files:
        cleaned = _expand_windows_vars(_clean_windows_registry_path(raw_file), env)
        if not cleaned:
            continue
        cand = Path(cleaned)
        if not cand.is_absolute():
            continue
        if _safe_is_file(cand.parent / "resources/app.asar"):
            # App Paths may register the Electron GUI under the lowercase CLI name.
            dirs.append(str(cand.parent))
            continue
        if cand.stem in exact_names or cand.name in exact_names:
            matched = _match_windows_file(cand, pathext, exact_case=True)
            if matched is not None:
                return str(matched), []

    nested_dirs, root_dirs = _expand_registry_dirs(tuple(dirs), env)
    if engine in _DESKTOP_HELPERS:
        # A registry entry must not promote the bundled helper over a standalone CLI.
        nested_dirs = [d for d in nested_dirs if d.name.lower() != "resources"]
    found = _search_dirs_windows(nested_dirs, names, pathext)
    if found is None:
        cli_roots = [root for root in root_dirs if not _safe_is_file(root / "resources/app.asar")]
        found = _search_dirs_windows(cli_roots, names, pathext, exact_case=True)
    return found, root_dirs


def _resolve_windows_where(
    names: tuple[str, ...],
    env: Mapping[str, str],
    *,
    raw_path_dirs: Sequence[str] = (),
    where_runner: WindowsWhereRunner,
) -> str | None:
    pathext = _windows_pathext(env)
    try:
        cwd_norm = _safe_resolve(Path.cwd()).lower()
    except OSError:
        cwd_norm = ""
    cwd_in_path = any(
        raw_dir in {".", "./", ".\\"}
        or (bool(cwd_norm) and _safe_resolve(Path(raw_dir)).lower() == cwd_norm)
        for raw_dir in raw_path_dirs
    )

    for name in names:
        for raw in where_runner(name, env):
            expanded = _expand_windows_vars(raw.strip().strip('"'), env)
            if not expanded:
                continue
            matched = _match_windows_file(Path(expanded), pathext)
            if matched is None:
                continue
            if cwd_norm and not cwd_in_path and _safe_resolve(matched.parent).lower() == cwd_norm:
                continue
            return str(matched)
    return None


_MAX_CMD_SHIM_BYTES = 16 * 1024
_NODE_SCRIPT_SUFFIXES: frozenset[str] = frozenset({".js", ".cjs", ".mjs"})
_CMD_SHIM_ENDLOCAL_PREFIX_RE = re.compile(
    r"^\s*@?endlocal\s*&\s*goto\s+#_undefined_#\s+2>\s*nul\s*\|\|\s*title\s+%comspec%\s*&\s*",
    re.IGNORECASE,
)
_SET_STMT_RE = re.compile(
    r'^\s*@?set\s+(?:"(?P<qname>[A-Za-z_][A-Za-z0-9_]*)=(?P<qval>[^"]*)"|'
    r"(?P<uname>[A-Za-z_][A-Za-z0-9_]*)=(?P<uval>.*))\s*$",
    re.IGNORECASE,
)
_NODE_PROG_VALUE_RE = re.compile(
    r"^(?:node(?:\.exe)?|(?:%dp0%|%~dp0)[\\/]node\.exe|%~dp0node\.exe)$",
    re.IGNORECASE,
)
_EXEC_LINE_RE = re.compile(
    r'^(?P<prog>"%_prog%"|%_prog%|node(?:\.exe)?|"(?:%dp0%|%~dp0)[\\/]node\.exe"|"%~dp0node\.exe")'
    r'(?P<flags>(?:\s+[^"\s]+)*)'
    r'\s+"(?P<rel>(?:%dp0%[\\/]|%~dp0[\\/]?)(?P<tail>[^"]+))"'
    r"\s+%\*\s*$",
    re.IGNORECASE,
)
_SAFE_NODE_FLAG_RE = re.compile(r'^-[^%!&|<>^"\'\s]+$')
_IF_EXIST_NODE_RE = re.compile(
    r'^@?if\s+exist\s+"(?:%dp0%|%~dp0)[\\/]node\.exe"\s*\($|^@?if\s+exist\s+"%~dp0node\.exe"\s*\($',
    re.IGNORECASE,
)
_BOILERPLATE_RE = re.compile(
    r"^(?:@?echo\s+off|@?goto\s+:?[A-Za-z0-9_#-]+|:[A-Za-z0-9_#-]+|@?exit\s+/b"
    r"|@?setlocal|@?call\s+:find_dp0|\)\s*else\s*\(|\))$",
    re.IGNORECASE,
)


def _windows_node_search_dirs(env: Mapping[str, str]) -> list[str]:
    """Return Windows PATH entries followed by known bin directories, deduplicated."""
    dirs: list[str] = []
    seen: set[str] = set()
    raw_path = _env_get(env, "PATH", platform="win32")
    for entry in (
        *_split_path_entries(raw_path, platform="win32", env=env),
        *(str(d) for d in _windows_known_bin_dirs(env)),
    ):
        key = entry.lower()
        if entry and key not in seen:
            seen.add(key)
            dirs.append(entry)
    return dirs


def _is_safe_node_flag(token: str) -> bool:
    return bool(_SAFE_NODE_FLAG_RE.match(token)) and not any(
        ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token
    )


def _resolve_shim_script_path(shim_dir: Path, raw_tail: str) -> Path | None:
    if not raw_tail:
        return None
    if any(ch in raw_tail for ch in ("%", "!", '"')) or any(
        ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_tail
    ):
        return None
    rel_norm = raw_tail.replace("\\", "/")
    if (
        not rel_norm
        or rel_norm.startswith("/")
        or PureWindowsPath(rel_norm).is_absolute()
        or (len(rel_norm) >= 2 and rel_norm[1] == ":")
    ):
        return None
    if PurePosixPath(rel_norm).suffix.lower() not in _NODE_SCRIPT_SUFFIXES:
        return None
    candidate = Path(os.path.normpath(shim_dir / rel_norm))
    return candidate if _safe_is_file(candidate) else None


def _parse_shim_set_statement(stripped: str, prog_values: list[str]) -> bool | None:
    """Validate a ``SET`` line; return None if not a SET, True if allowed, False to reject."""
    match = _SET_STMT_RE.match(stripped)
    if match is None:
        return None
    name = (match.group("qname") or match.group("uname") or "").lower()
    raw_val = match.group("qval") if match.group("qname") is not None else match.group("uval")
    val = str(raw_val).strip() if isinstance(raw_val, str) else ""
    if name == "dp0":
        return val.lower() == "%~dp0"
    if name == "pathext":
        return val.lower() == "%pathext:;.js;=;%"
    if name == "_prog":
        if not _NODE_PROG_VALUE_RE.match(val):
            return False
        prog_values.append(val)
        return True
    return False


def _parse_shim_exec_line(stripped: str) -> tuple[bool, tuple[str, ...], str] | None:
    exec_candidate = _CMD_SHIM_ENDLOCAL_PREFIX_RE.sub("", stripped, count=1).lstrip()
    if exec_candidate.startswith("@"):
        exec_candidate = exec_candidate[1:].lstrip()
    exec_match = _EXEC_LINE_RE.match(exec_candidate)
    if exec_match is None:
        return None
    raw_flags = exec_match.group("flags")
    flags = tuple(raw_flags.split()) if isinstance(raw_flags, str) else ()
    if not all(_is_safe_node_flag(tok) for tok in flags):
        return None
    raw_prog = exec_match.group("prog")
    uses_prog = isinstance(raw_prog, str) and raw_prog.lower() in {'"%_prog%"', "%_prog%"}
    raw_tail = exec_match.group("tail")
    if not isinstance(raw_tail, str):
        return None
    return uses_prog, flags, raw_tail


def _parse_node_cmd_shim(shim_text: str) -> tuple[tuple[str, ...], str] | None:
    """Parse a standard npm ``cmd-shim`` or direct Node wrapper into ``(flags, rel_script)``."""
    prog_values: list[str] = []
    parsed_exec: tuple[tuple[str, ...], str] | None = None
    uses_prog = False

    for raw_line in shim_text.splitlines():
        stripped = raw_line.strip()
        lower = stripped.lower()
        if (
            not stripped
            or lower.startswith(("::", "rem "))
            or lower == "rem"
            or _BOILERPLATE_RE.match(stripped)
            or _IF_EXIST_NODE_RE.match(stripped)
        ):
            continue
        set_ok = _parse_shim_set_statement(stripped, prog_values)
        if set_ok is not None:
            if not set_ok:
                return None
            continue
        parsed_line = _parse_shim_exec_line(stripped)
        if parsed_line is None:
            return None
        line_uses_prog, flags, tail = parsed_line
        uses_prog = uses_prog or line_uses_prog
        current = (flags, tail)
        if parsed_exec is not None and parsed_exec != current:
            return None
        parsed_exec = current

    if parsed_exec is None or (uses_prog and not prog_values):
        return None
    return parsed_exec


def _read_cmd_shim_text(shim_path: Path) -> str | None:
    if not _safe_is_file(shim_path):
        return None
    try:
        if shim_path.stat().st_size > _MAX_CMD_SHIM_BYTES:
            return None
        with shim_path.open("rb") as fh:
            raw = fh.read(_MAX_CMD_SHIM_BYTES + 1)
    except OSError:
        return None
    if not raw or len(raw) > _MAX_CMD_SHIM_BYTES or b"\x00" in raw:
        return None
    return raw.decode("utf-8", errors="replace")


def unwrap_windows_node_cmd_shim(
    shim_path: Path,
    *,
    env: Mapping[str, str] | None = None,
    search_dirs: Sequence[Path | str] | None = None,
) -> list[str] | None:
    """Resolve a standard npm or direct Node ``.cmd`` shim to ``[node.exe, *flags, script]``.

    Only wrappers without environment mutations (such as npm's standard ``cmd-shim``) are
    unwrapped; wrappers that mutate variables like ``NODE_PATH`` return ``None``.
    """
    shim_text = _read_cmd_shim_text(shim_path)
    parsed = _parse_node_cmd_shim(shim_text) if shim_text is not None else None
    if parsed is None:
        return None
    node_flags, raw_tail = parsed
    script_path = _resolve_shim_script_path(shim_path.parent, raw_tail)
    if script_path is None:
        return None

    sibling_node = shim_path.parent / "node.exe"
    if _safe_is_file(sibling_node):
        node_exe: str | None = str(sibling_node)
    else:
        eff_env = os.environ if env is None else env
        eff_dirs = _windows_node_search_dirs(eff_env) if search_dirs is None else search_dirs
        node_exe = _search_dirs_windows(eff_dirs, ("node",), (".exe",))
    if node_exe is None:
        return None
    return [node_exe, *node_flags, str(script_path)]
