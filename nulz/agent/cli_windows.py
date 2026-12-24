"""Windows package, Registry and where.exe discovery helpers for agent CLI binaries."""

from __future__ import annotations

import sys
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.agent.cli_platform import (
    _ENGINE_APP_KEYWORDS,
    _GENERIC_APP_PATH_NAMES,
    ResolvedBinary,
    WindowsRegistryHint,
    WindowsRegistryReader,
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


def resolve_desktop_helper(engine: str, env: Mapping[str, str]) -> ResolvedBinary | None:
    """Check exact helper paths only after standalone CLI discovery has failed."""
    spec = _DESKTOP_HELPERS.get(engine)
    if spec is None:
        return None
    family, apps, relative = spec
    local = _env_get(env, "LOCALAPPDATA", platform="win32")
    program_files = _env_get(env, "ProgramFiles", platform="win32")
    roots = [Path(local) / "Programs"] if local else []
    if program_files:
        roots.append(Path(program_files))
    for root in roots:
        if not root.is_absolute():
            continue
        for app in apps:
            for subpath in (Path(relative), Path("app") / relative):
                candidate = root / app / subpath
                if _safe_is_file(candidate):
                    return ResolvedBinary(path=str(candidate), source="windows_known_dir")
    for root in _package_roots(family):
        if root.is_absolute() and _safe_is_file(root / "app" / relative):
            return ResolvedBinary(path=str(root / "app" / relative), source="windows_package")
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

    nested_dirs, root_dirs = _expand_registry_dirs(hint.dirs, env)
    found_nested = _search_dirs_windows(nested_dirs, names, pathext)
    if found_nested is not None and found_nested:
        return found_nested
    spec = _DESKTOP_HELPERS.get(engine)
    if spec is not None:
        _, _, relative = spec
        for root in root_dirs:
            helper = root / "app" / relative
            if _safe_is_file(helper):
                return str(helper)
    return _search_dirs_windows(root_dirs, names, pathext, exact_case=True)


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
