"""Safe plugin module, directory, ZIP archive, and manifest loading helpers."""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import os
import re
import stat
import sys
import zipimport
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk.api import (
    PLUGIN_API_VERSION,
    PluginManifest,
    validate_plugin_id,
)

if TYPE_CHECKING:
    import zipfile
    from collections.abc import Iterable

_MAX_MANIFEST_BYTES = 256 * 1024
_MAX_ZIP_MEMBERS = 512
_MAX_ZIP_TOTAL_BYTES = 32 * 1024 * 1024


def _assert_no_symlinks_in_dir(root: Path) -> None:
    if root.is_symlink():
        raise ValueError(f"unsafe symlink plugin directory: {root}")
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry = base / name
            if entry.is_symlink():
                raise ValueError(
                    f"unsafe symlink entry in plugin directory: {entry.relative_to(root)}"
                )


def _snapshot_and_clear_module_prefix(mod_prefix: str) -> list[tuple[str, Any, bool]]:
    if not mod_prefix:
        return []
    dot_prefix = f"{mod_prefix}."
    return [
        (key, sys.modules.pop(key, None), True)
        for key in list(sys.modules)
        if key == mod_prefix or key.startswith(dot_prefix)
    ]


def _clear_module_prefix(mod_prefix: str) -> None:
    _snapshot_and_clear_module_prefix(mod_prefix)


def _clear_zip_import_cache(zip_path: Path | str) -> None:
    cache = getattr(zipimport, "_zip_directory_cache", None)
    if not isinstance(cache, dict):
        return
    raw = str(zip_path)
    resolved = str(Path(zip_path).resolve())
    targets = {raw, resolved}
    for key in list(cache.keys()):
        if any(key == t or key.startswith((f"{t}/", f"{t}\\")) for t in targets):
            cache.pop(key, None)


def _purge_plugin_import_caches(
    mod_prefixes: Iterable[str] = (),
    zip_paths: Iterable[str] = (),
) -> None:
    for prefix in mod_prefixes:
        _clear_module_prefix(prefix)
    for zp in zip_paths:
        _clear_zip_import_cache(zp)
    importlib.invalidate_caches()


def _materialize_plugin(
    obj: Any,  # noqa: ANN401
) -> Any:  # noqa: ANN401
    """Resolve a module, plugin class, factory callable, or plugin instance into a plugin object."""
    if isinstance(obj, type):
        return obj()
    if hasattr(obj, "manifest") and callable(getattr(obj, "register_core", None)):
        return obj
    create_fn = getattr(obj, "create_plugin", None)
    if callable(create_fn):
        return create_fn()
    plugin_attr = getattr(obj, "PLUGIN", None)
    if plugin_attr is not None:
        return _materialize_plugin(plugin_attr)
    if callable(obj):
        return obj()
    raise TypeError(
        "plugin entrypoint must provide a WorkbenchPlugin, create_plugin(), or PLUGIN "
        f"(got {type(obj).__name__})"
    )


def _validate_manifest_toml(raw: dict[str, Any], *, source: str) -> tuple[PluginManifest, str]:
    table = raw.get("plugin")
    if not isinstance(table, dict):
        raise ValueError("plugin.toml must contain a [plugin] table")
    plugin_id = validate_plugin_id(str(table.get("id") or ""))
    name = str(table.get("name") or "").strip()
    version = str(table.get("version") or "").strip()
    api_version = str(table.get("api_version") or PLUGIN_API_VERSION).strip()
    entrypoint = str(table.get("entrypoint") or "").strip()
    if not entrypoint:
        raise ValueError(f"plugin {plugin_id!r}: plugin.toml requires [plugin].entrypoint")
    _parse_entrypoint(entrypoint)
    caps_raw = table.get("capabilities", ())
    caps = tuple(str(c).strip() for c in caps_raw) if isinstance(caps_raw, list) else ()
    default_enabled_raw = table.get("default_enabled", True)
    if not isinstance(default_enabled_raw, bool):
        raise ValueError(f"plugin {plugin_id!r}: default_enabled must be a boolean")
    restart_raw = table.get("requires_restart_on_toggle", False)
    if not isinstance(restart_raw, bool):
        raise ValueError(f"plugin {plugin_id!r}: requires_restart_on_toggle must be a boolean")
    tags_raw = table.get("tags", ())
    tags = (
        tuple(str(t).strip() for t in tags_raw if str(t).strip())
        if isinstance(tags_raw, list)
        else ()
    )
    manifest = PluginManifest(
        plugin_id=plugin_id,
        name=name,
        version=version,
        api_version=api_version,
        description=str(table.get("description") or "").strip(),
        author=str(table.get("author") or "").strip(),
        capabilities=caps,
        builtin=False,
        source=source,
        default_enabled=default_enabled_raw,
        requires_restart_on_toggle=restart_raw,
        homepage=str(table.get("homepage") or "").strip(),
        tags=tags,
    )
    return manifest, entrypoint


def _validate_single_zip_member(
    info: zipfile.ZipInfo,
    seen_files: set[str],
    seen_dirs: set[str],
) -> int:
    name = info.filename
    if "\x00" in name:
        raise ValueError(f"unsafe zip member name containing NUL: {name!r}")
    mode = info.external_attr >> 16
    if stat.S_ISLNK(mode):
        raise ValueError(f"unsafe symlink entry in plugin archive: {name!r}")
    norm = name.replace("\\", "/")
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
        raise ValueError(f"unsafe absolute path in plugin archive: {name!r}")
    raw_parts = [p for p in norm.split("/") if p]
    if any(p == ".." for p in raw_parts):
        raise ValueError(f"unsafe path traversal in plugin archive: {name!r}")
    parts = [p for p in raw_parts if p != "."]
    is_dir = info.is_dir() or stat.S_ISDIR(mode)
    canonical = "/".join(parts)
    if canonical:
        if is_dir:
            if canonical in seen_files:
                raise ValueError(f"conflicting directory/file member in plugin archive: {name!r}")
            seen_dirs.add(canonical)
        else:
            if canonical in seen_files or canonical in seen_dirs:
                raise ValueError(f"duplicate member in plugin archive: {name!r}")
            seen_files.add(canonical)
    if info.file_size < 0:
        raise ValueError(f"invalid negative size for zip member {name!r}")
    return info.file_size


def _validate_zip_members(archive: zipfile.ZipFile) -> None:
    infos = archive.infolist()
    if len(infos) > _MAX_ZIP_MEMBERS:
        raise ValueError(
            f"plugin archive contains too many entries ({len(infos)} > {_MAX_ZIP_MEMBERS})"
        )
    total_size = 0
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    for info in infos:
        total_size += _validate_single_zip_member(info, seen_files, seen_dirs)
        if total_size > _MAX_ZIP_TOTAL_BYTES:
            raise ValueError(
                f"plugin archive exceeds maximum uncompressed size ({_MAX_ZIP_TOTAL_BYTES} bytes)"
            )


def _read_zip_manifest_bytes(archive: zipfile.ZipFile) -> bytes:
    """Read top-level ``plugin.toml`` with a hard byte cap independent of ZIP headers."""
    if "plugin.toml/" in archive.namelist():
        raise ValueError("plugin.toml in zip archive must be a file, not a directory")
    if "plugin.toml" not in archive.namelist():
        raise ValueError("plugin zip archive is missing top-level plugin.toml")
    info = archive.getinfo("plugin.toml")
    if info.is_dir() or stat.S_ISDIR(info.external_attr >> 16):
        raise ValueError("plugin.toml in zip archive must be a file, not a directory")
    if info.file_size > _MAX_MANIFEST_BYTES:
        raise ValueError("plugin.toml exceeds maximum manifest size")
    chunks: list[bytes] = []
    total = 0
    with archive.open(info, "r") as fh:
        while True:
            chunk = fh.read(min(16384, _MAX_MANIFEST_BYTES + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_MANIFEST_BYTES:
                raise ValueError("plugin.toml exceeds maximum manifest size")
            chunks.append(chunk)
    return b"".join(chunks)


def _unique_mod_name(prefix: str, key: str) -> str:
    safe_prefix = re.sub(r"[^A-Za-z0-9_]", "_", prefix).strip("_")[:32] or "mod"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return f"_nulz_plugin_{safe_prefix}_{digest}"


def _exec_module_from_file(
    mod_name: str,
    target: Path,
    *,
    submodule_search_locations: list[str] | None = None,
    package_name: str | None = None,
) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        mod_name,
        str(target),
        submodule_search_locations=submodule_search_locations,
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load Python module from {target}")
    module = importlib.util.module_from_spec(spec)
    if package_name is not None:
        module.__package__ = package_name
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _load_py_file(path: Path) -> Any:  # noqa: ANN401
    mod_name = _unique_mod_name(path.stem, str(path.resolve()))
    saved = _snapshot_and_clear_module_prefix(mod_name)
    try:
        if not any(k == mod_name for k, _, _ in saved):
            saved.append((mod_name, None, False))
        return _exec_module_from_file(mod_name, path)
    except BaseException:
        _clear_module_prefix(mod_name)
        _restore_sys_modules(saved)
        raise


def _load_pkg_init_module(
    plugin_dir: Path,
    target: Path,
    mod_name: str,
) -> Any:  # noqa: ANN401
    saved = _snapshot_and_clear_module_prefix(mod_name)
    try:
        if not any(k == mod_name for k, _, _ in saved):
            saved.append((mod_name, None, False))
        return _exec_module_from_file(
            mod_name,
            target,
            submodule_search_locations=[str(plugin_dir)],
        )
    except BaseException:
        _clear_module_prefix(mod_name)
        _restore_sys_modules(saved)
        raise


def _parse_entrypoint(entrypoint: str) -> tuple[str, list[str], list[str]]:
    mod_part, sep, attr_part = entrypoint.partition(":")
    mod_part = mod_part.strip()
    attr_part = attr_part.strip()
    if not mod_part:
        raise ValueError(f"invalid plugin entrypoint {entrypoint!r}")
    rel_parts = mod_part.split(".")
    if any(not p.isidentifier() for p in rel_parts):
        raise ValueError(f"unsafe module path in plugin entrypoint {entrypoint!r}")
    attr_parts: list[str] = []
    if sep:
        if not attr_part:
            raise ValueError(f"invalid plugin entrypoint {entrypoint!r}: empty attribute")
        attr_parts = attr_part.split(".")
        if any(not part.isidentifier() for part in attr_parts):
            raise ValueError(
                f"invalid attribute path {attr_part!r} in plugin entrypoint {entrypoint!r}"
            )
    return mod_part, rel_parts, attr_parts


def _restore_sys_modules(saved: list[tuple[str, Any, bool]]) -> None:
    for key, prev_mod, existed in reversed(saved):
        if existed:
            sys.modules[key] = prev_mod
        else:
            sys.modules.pop(key, None)


def _resolve_attr_path(
    module: Any,  # noqa: ANN401
    attr_parts: list[str],
) -> Any:  # noqa: ANN401
    obj: Any = module
    for attr in attr_parts:
        obj = getattr(obj, attr)
    return obj


def _load_dir_intermediate_package(
    plugin_dir: Path,
    cur_parts: list[str],
    mod_name: str,
) -> None:
    pkg_dir = plugin_dir.joinpath(*cur_parts)
    init_py = pkg_dir / "__init__.py"
    if init_py.is_file():
        _exec_module_from_file(
            mod_name,
            init_py,
            submodule_search_locations=[str(pkg_dir)],
            package_name=mod_name,
        )
        return
    if pkg_dir.is_dir():
        ns_mod = ModuleType(mod_name)
        ns_mod.__path__ = [str(pkg_dir)]
        ns_mod.__package__ = mod_name
        sys.modules[mod_name] = ns_mod
        return
    raise FileNotFoundError(
        f"entrypoint package {'.'.join(cur_parts)!r} not found under {plugin_dir}"
    )


def _load_dir_leaf_module(
    plugin_dir: Path,
    cur_parts: list[str],
    mod_part: str,
    mod_name: str,
    parent_pkg: str,
) -> ModuleType:
    file_cand = plugin_dir.joinpath(*cur_parts).with_suffix(".py")
    pkg_cand = plugin_dir.joinpath(*cur_parts, "__init__.py")
    if file_cand.is_file():
        target = file_cand
        sub_locations = None
        pkg_val = parent_pkg
    elif pkg_cand.is_file():
        target = pkg_cand
        sub_locations = [str(target.parent)]
        pkg_val = mod_name
    else:
        raise FileNotFoundError(f"entrypoint module {mod_part!r} not found under {plugin_dir}")
    return _exec_module_from_file(
        mod_name,
        target,
        submodule_search_locations=sub_locations,
        package_name=pkg_val,
    )


def _load_entrypoint_from_dir(
    plugin_dir: Path,
    entrypoint: str,
) -> Any:  # noqa: ANN401
    mod_part, rel_parts, attr_parts = _parse_entrypoint(entrypoint)
    root_mod = _unique_mod_name(rel_parts[0], f"{plugin_dir.resolve()}::{rel_parts[0]}")
    saved_mods = _snapshot_and_clear_module_prefix(root_mod)
    module: Any = None
    try:
        for idx in range(len(rel_parts)):
            cur_parts = rel_parts[: idx + 1]
            mod_name = ".".join([root_mod, *rel_parts[1 : idx + 1]])
            if idx < len(rel_parts) - 1:
                _load_dir_intermediate_package(plugin_dir, cur_parts, mod_name)
            else:
                parent_pkg = ".".join([root_mod, *rel_parts[1:idx]]) if idx > 0 else ""
                module = _load_dir_leaf_module(
                    plugin_dir, cur_parts, mod_part, mod_name, parent_pkg
                )
        result = _resolve_attr_path(module, attr_parts) if attr_parts else module
    except BaseException:
        _clear_module_prefix(root_mod)
        _restore_sys_modules(saved_mods)
        raise
    else:
        return result


def _exec_zip_module_part(
    resolved_zip: Path,
    mod_part: str,
    root_mod: str,
    rel_parts: list[str],
    idx: int,
) -> ModuleType:
    part = rel_parts[idx]
    prefix = "/".join(rel_parts[:idx])
    imp_path = f"{resolved_zip}/{prefix}" if prefix else str(resolved_zip)
    importer = zipimport.zipimporter(imp_path)
    spec = importer.find_spec(part)
    if spec is None or spec.loader is None:
        raise ImportError(f"entrypoint module {mod_part!r} not found in {resolved_zip.name}")
    mod_name = ".".join([root_mod, *rel_parts[: idx + 1]])
    spec.name = mod_name
    module = importlib.util.module_from_spec(spec)
    is_pkg = spec.submodule_search_locations is not None
    module.__package__ = (
        mod_name if is_pkg else (".".join([root_mod, *rel_parts[:idx]]) if idx > 0 else root_mod)
    )
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _load_entrypoint_from_zip(
    zip_path: Path,
    entrypoint: str,
) -> Any:  # noqa: ANN401
    mod_part, rel_parts, attr_parts = _parse_entrypoint(entrypoint)
    resolved_zip = zip_path.resolve()
    root_mod = _unique_mod_name("zip", str(resolved_zip))
    saved_mods = _snapshot_and_clear_module_prefix(root_mod)
    _clear_zip_import_cache(resolved_zip)
    module: Any = None
    try:
        ns_root = ModuleType(root_mod)
        ns_root.__path__ = [str(resolved_zip)]
        ns_root.__package__ = root_mod
        sys.modules[root_mod] = ns_root
        for idx in range(len(rel_parts)):
            module = _exec_zip_module_part(resolved_zip, mod_part, root_mod, rel_parts, idx)
        result = _resolve_attr_path(module, attr_parts) if attr_parts else module
    except BaseException:
        _clear_module_prefix(root_mod)
        _restore_sys_modules(saved_mods)
        raise
    else:
        return result


__all__ = [
    "_MAX_MANIFEST_BYTES",
    "_MAX_ZIP_MEMBERS",
    "_MAX_ZIP_TOTAL_BYTES",
    "_assert_no_symlinks_in_dir",
    "_clear_module_prefix",
    "_clear_zip_import_cache",
    "_load_entrypoint_from_dir",
    "_load_entrypoint_from_zip",
    "_load_pkg_init_module",
    "_load_py_file",
    "_materialize_plugin",
    "_parse_entrypoint",
    "_purge_plugin_import_caches",
    "_read_zip_manifest_bytes",
    "_restore_sys_modules",
    "_snapshot_and_clear_module_prefix",
    "_unique_mod_name",
    "_validate_manifest_toml",
    "_validate_zip_members",
]
