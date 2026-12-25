"""External plugin directory/archive discovery and bundled ROM definition resolution."""

from __future__ import annotations

import importlib.metadata
import logging
import os
import tomllib
import zipfile
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk.api import validate_plugin_id
from nulz_studio_sdk.host_context import PluginRecord, UiPluginContext, _ScopedOwnership
from nulz_studio_sdk.host_loader import (
    _MAX_MANIFEST_BYTES,
    _assert_no_symlinks_in_dir,
    _load_entrypoint_from_dir,
    _load_entrypoint_from_zip,
    _load_pkg_init_module,
    _load_py_file,
    _parse_entrypoint,
    _read_zip_manifest_bytes,
    _unique_mod_name,
    _validate_manifest_toml,
    _validate_zip_members,
)
from nulz_studio_sdk.rom_supersession import PluginRomDefSource

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from nulz_studio_sdk.api import PluginManifest, RomFormatRegistry
    from nulz_studio_sdk.host import PluginHost

_logger = logging.getLogger(__name__)


def extract_raw_plugin_id(raw: dict[str, Any], default_id: str) -> str:
    raw_table = raw.get("plugin")
    if isinstance(raw_table, dict) and raw_table.get("id"):
        with suppress(ValueError):
            return validate_plugin_id(str(raw_table.get("id")))
    return default_id


def read_dir_manifest(
    manifest_path: Path,
    *,
    source: str,
    default_fail_id: str,
) -> tuple[PluginManifest, str, str]:
    if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
        raise ValueError("plugin.toml exceeds maximum manifest size")
    with manifest_path.open("rb") as fh:
        raw_bytes = fh.read(_MAX_MANIFEST_BYTES + 1)
    if len(raw_bytes) > _MAX_MANIFEST_BYTES:
        raise ValueError("plugin.toml exceeds maximum manifest size")
    raw = tomllib.loads(raw_bytes.decode("utf-8"))
    fail_id = extract_raw_plugin_id(raw, default_fail_id)
    manifest, entrypoint = _validate_manifest_toml(raw, source=source)
    return manifest, entrypoint, fail_id


def read_zip_manifest(
    zip_path: Path,
    *,
    source: str,
    default_fail_id: str,
) -> tuple[PluginManifest, str, str]:
    with zipfile.ZipFile(zip_path, "r") as archive:
        _validate_zip_members(archive)
        raw = tomllib.loads(_read_zip_manifest_bytes(archive).decode("utf-8"))
        fail_id = extract_raw_plugin_id(raw, default_fail_id)
        manifest, entrypoint = _validate_manifest_toml(raw, source=source)
    return manifest, entrypoint, fail_id


def load_entry_point_plugins(
    host: PluginHost,
    entry_point_group: str,
    disabled: frozenset[str],
    enabled: frozenset[str],
) -> list[PluginRecord]:
    try:
        eps = importlib.metadata.entry_points(group=entry_point_group)
    except Exception:
        _logger.debug("Failed to enumerate entry points for %r", entry_point_group, exc_info=True)
        eps = ()
    return [
        host.load_core_entry(
            ep.load,
            source=f"entrypoint:{ep.name}",
            fallback_id=f"ep:{ep.name}",
            disabled_ids=disabled,
            enabled_ids=enabled,
            origin=f"entrypoint:{ep.name}:{ep.value}",
        )
        for ep in sorted(eps, key=lambda item: (item.name, item.value))
    ]


def _extract_dir_fail_id(manifest_path: Path, default_fail_id: str) -> str:
    if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
        return default_fail_id
    with manifest_path.open("rb") as fh:
        raw_bytes = fh.read(_MAX_MANIFEST_BYTES + 1)
    if len(raw_bytes) > _MAX_MANIFEST_BYTES:
        return default_fail_id
    return extract_raw_plugin_id(tomllib.loads(raw_bytes.decode("utf-8")), default_fail_id)


def load_dir_manifest_plugin(  # noqa: PLR0913
    host: PluginHost,
    plugin_dir: Path,
    manifest_path: Path,
    *,
    source: str,
    resolved_dir: str,
    disabled: frozenset[str],
    enabled: frozenset[str],
) -> PluginRecord:
    fail_id = f"dir:{plugin_dir.name}"
    try:
        manifest, entrypoint, fail_id = read_dir_manifest(
            manifest_path, source=source, default_fail_id=fail_id
        )
    except Exception as exc:  # noqa: BLE001
        with suppress(Exception):
            fail_id = _extract_dir_fail_id(manifest_path, fail_id)
        return host.record_manifest_error(
            fail_id,
            source=source,
            source_path=resolved_dir,
            error=str(exc),
        )
    _, ep_rel_parts, _ = _parse_entrypoint(entrypoint)
    dir_mod_prefix = _unique_mod_name(ep_rel_parts[0], f"{resolved_dir}::{ep_rel_parts[0]}")
    return host.load_core_entry(
        lambda d=plugin_dir, ep=entrypoint: _load_entrypoint_from_dir(d, ep),
        source=source,
        fallback_id=manifest.plugin_id,
        pre_manifest=manifest,
        disabled_ids=disabled,
        enabled_ids=enabled,
        origin=f"dir:{resolved_dir}",
        source_path=resolved_dir,
        mod_prefix=dir_mod_prefix,
    )


def load_dir_plugin(
    host: PluginHost,
    plugin_dir: Path,
    *,
    disabled: frozenset[str],
    enabled: frozenset[str] = frozenset(),
) -> PluginRecord:
    source = f"dir:{plugin_dir.name}"
    resolved_dir = str(plugin_dir.resolve())
    try:
        _assert_no_symlinks_in_dir(plugin_dir)
    except Exception as exc:  # noqa: BLE001
        return host.record_status(
            PluginRecord(
                plugin_id=f"dir:{plugin_dir.name}",
                manifest=None,
                state="failed",
                source=source,
                error=str(exc),
                source_path=resolved_dir,
            )
        )

    manifest_path = plugin_dir / "plugin.toml"
    if manifest_path.is_file():
        return load_dir_manifest_plugin(
            host,
            plugin_dir,
            manifest_path,
            source=source,
            resolved_dir=resolved_dir,
            disabled=disabled,
            enabled=enabled,
        )

    init_py = plugin_dir / "__init__.py"
    if init_py.is_file():
        pkg_mod_name = _unique_mod_name(plugin_dir.name, str(init_py.resolve()))
        return host.load_core_entry(
            lambda d=plugin_dir, t=init_py, m=pkg_mod_name: _load_pkg_init_module(d, t, m),
            source=source,
            fallback_id=f"dir:{plugin_dir.name}",
            disabled_ids=disabled,
            enabled_ids=enabled,
            origin=f"dir:{resolved_dir}",
            source_path=resolved_dir,
            mod_prefix=pkg_mod_name,
        )

    return host.record_status(
        PluginRecord(
            plugin_id=f"dir:{plugin_dir.name}",
            manifest=None,
            state="failed",
            source=source,
            error="plugin directory has neither plugin.toml nor __init__.py",
            source_path=resolved_dir,
        )
    )


def load_zip_plugin(
    host: PluginHost,
    zip_path: Path,
    *,
    disabled: frozenset[str],
    enabled: frozenset[str] = frozenset(),
) -> PluginRecord:
    source = f"zip:{zip_path.name}"
    resolved_zip = str(zip_path.resolve())
    fail_id = f"zip:{zip_path.stem}"
    try:
        manifest, entrypoint, fail_id = read_zip_manifest(
            zip_path, source=source, default_fail_id=fail_id
        )
    except Exception as exc:  # noqa: BLE001
        with suppress(Exception), zipfile.ZipFile(zip_path, "r") as archive:
            _validate_zip_members(archive)
            raw = tomllib.loads(_read_zip_manifest_bytes(archive).decode("utf-8"))
            fail_id = extract_raw_plugin_id(raw, fail_id)
        return host.record_manifest_error(
            fail_id,
            source=source,
            source_path=resolved_zip,
            error=str(exc),
        )

    zip_mod_prefix = _unique_mod_name("zip", resolved_zip)
    return host.load_core_entry(
        lambda zp=zip_path, ep=entrypoint: _load_entrypoint_from_zip(zp, ep),
        source=source,
        fallback_id=manifest.plugin_id,
        pre_manifest=manifest,
        disabled_ids=disabled,
        enabled_ids=enabled,
        origin=f"zip:{resolved_zip}",
        source_path=resolved_zip,
        mod_prefix=zip_mod_prefix,
        zip_path=resolved_zip,
    )


def load_plugin_dir_item(
    host: PluginHost,
    item: Path,
    disabled: frozenset[str],
    enabled: frozenset[str],
) -> PluginRecord | None:
    if item.name.startswith((".", "_")):
        return None
    if item.is_symlink():
        return host.record_status(
            PluginRecord(
                plugin_id=f"link:{item.name}",
                manifest=None,
                state="failed",
                source=f"link:{item.name}",
                error=f"unsafe symlink entry in plugin directory: {item.name}",
                source_path=str(item),
            )
        )
    if item.is_file() and item.suffix.lower() == ".py":
        resolved_str = str(item.resolve())
        py_mod = _unique_mod_name(item.stem, resolved_str)
        return host.load_core_entry(
            lambda p=item: _load_py_file(p),
            source=f"file:{item.name}",
            fallback_id=f"file:{item.stem}",
            disabled_ids=disabled,
            enabled_ids=enabled,
            origin=f"file:{resolved_str}",
            source_path=resolved_str,
            mod_prefix=py_mod,
        )
    if item.is_dir():
        return load_dir_plugin(host, item, disabled=disabled, enabled=enabled)
    if item.is_file() and item.suffix.lower() == ".zip":
        return load_zip_plugin(host, item, disabled=disabled, enabled=enabled)
    return None


def safe_plugin_rel_path(
    root_resolved: Path,
    base: Path,
    raw_rel: str,
) -> Path | None:
    rel = raw_rel.strip().replace("\\", "/")
    if not rel or "\x00" in rel or rel.startswith("/") or (len(rel) >= 2 and rel[1] == ":"):
        return None
    parts = [seg for seg in rel.split("/") if seg and seg != "."]
    if not parts or any(seg == ".." for seg in parts):
        return None
    cur = base
    for seg in parts:
        cur = cur / seg
        if cur.is_symlink():
            return None
    try:
        resolved = cur.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root_resolved) or not resolved.exists():
        return None
    return resolved


def _discover_pack_toml_rom_def(
    root_resolved: Path,
    rom_formats: RomFormatRegistry,
) -> Path | None:
    pack_toml = root_resolved / "data" / "pack.toml"
    try:
        if (
            not pack_toml.is_file()
            or pack_toml.is_symlink()
            or (root_resolved / "data").is_symlink()
            or pack_toml.stat().st_size > _MAX_MANIFEST_BYTES
        ):
            return None
        raw_doc = tomllib.loads(pack_toml.read_text(encoding="utf-8"))
        pack_tbl = raw_doc.get("pack", raw_doc)
        rom_defs_raw = pack_tbl.get("rom_defs") if isinstance(pack_tbl, dict) else None
        if isinstance(rom_defs_raw, str) and rom_defs_raw.strip():
            cand = safe_plugin_rel_path(root_resolved, pack_toml.parent, rom_defs_raw)
            if cand is not None and rom_formats.provider_for(cand) is not None:
                return cand
    except Exception:
        _logger.debug("Ignoring invalid data/pack.toml under %s", root_resolved, exc_info=True)
    return None


def discover_plugin_bundled_rom_defs(
    source_path: Path,
    rom_formats: RomFormatRegistry,
) -> tuple[Path, ...]:
    """Discover bundled ROM definition packs inside a loaded plugin directory or ``.zip``."""
    try:
        if source_path.is_symlink() or not source_path.exists():
            return ()
        if source_path.is_file():
            is_rom_zip = (
                source_path.suffix.lower() == ".zip"
                and rom_formats.provider_for(source_path) is not None
            )
            return (source_path.resolve(),) if is_rom_zip else ()
        root_resolved = source_path.resolve() if source_path.is_dir() else None
    except OSError:
        return ()

    found: tuple[Path, ...] = ()
    if root_resolved is not None:
        pack_cand = _discover_pack_toml_rom_def(root_resolved, rom_formats)
        if pack_cand is not None:
            found = (pack_cand,)
        else:
            for rel in ("data/rom-defs", "data/rom-defs.json", "rom-defs", "rom-defs.json"):
                cand = safe_plugin_rel_path(root_resolved, root_resolved, rel)
                if cand is not None and rom_formats.provider_for(cand) is not None:
                    found = (cand,)
                    break
    return found


def _append_valid_rom_def_path(
    path: Path,
    rom_formats: RomFormatRegistry,
    found: list[Path],
    seen: set[str],
) -> None:
    try:
        resolved = path.expanduser().resolve()
        if not resolved.exists() or rom_formats.provider_for(resolved) is None:
            return
        key = os.path.normcase(str(resolved))
    except OSError:
        return
    if key not in seen:
        seen.add(key)
        found.append(resolved)


def load_ui_plugins(
    host: PluginHost,
    window: Any,  # noqa: ANN401
) -> tuple[PluginRecord, ...]:
    """Invoke optional ``register_ui(ctx)`` on every core-loaded plugin with isolation."""
    updated: list[PluginRecord] = []
    for pid, plugin, rec in host.iter_ui_load_candidates():
        register_ui = getattr(plugin, "register_ui", None)
        if not callable(register_ui):
            continue
        ui_own = _ScopedOwnership()
        ui_ctx = UiPluginContext(host, pid, window, ui_own)
        try:
            register_ui(ui_ctx)
        except Exception as exc:  # noqa: BLE001
            ui_own.rollback()
            new_rec = host.record_status(
                PluginRecord(
                    plugin_id=rec.plugin_id,
                    manifest=rec.manifest,
                    state=rec.state,
                    source=rec.source,
                    error=rec.error,
                    ui_loaded=False,
                    ui_error=str(exc),
                    owned_capabilities=rec.owned_capabilities,
                    source_path=rec.source_path,
                )
            )
            updated.append(new_rec)
            continue

        merged_caps = dict(rec.owned_capabilities)
        for kind, keys in ui_own.summary().items():
            prev = list(merged_caps.get(kind, ()))
            for k in keys:
                if k not in prev:
                    prev.append(k)
            merged_caps[kind] = tuple(prev)
        new_rec = host.finalize_ui_load(pid, rec, ui_own, merged_caps)
        updated.append(new_rec)
    return tuple(updated)


def collect_bundled_rom_definition_paths(
    record_order: Iterable[str],
    records: Mapping[str, PluginRecord],
    loaded_ids: set[str],
    rom_definition_sources: Iterable[tuple[int, str, Path]],
    rom_formats: RomFormatRegistry,
) -> tuple[Path, ...]:
    explicit_by_plugin: dict[str, list[Path]] = {}
    for _eid, pid, path in rom_definition_sources:
        explicit_by_plugin.setdefault(pid, []).append(path)

    found: list[Path] = []
    seen: set[str] = set()
    for pid in record_order:
        rec = records.get(pid)
        if rec is None or rec.state != "loaded" or pid not in loaded_ids:
            continue
        candidates: Iterable[Path]
        if pid in explicit_by_plugin:
            candidates = explicit_by_plugin[pid]
        elif rec.source_path:
            candidates = discover_plugin_bundled_rom_defs(Path(rec.source_path), rom_formats)
        else:
            candidates = ()
        for path in candidates:
            _append_valid_rom_def_path(path, rom_formats, found, seen)
    return tuple(found)


def _resolve_plugin_root(source_path: str) -> Path | None:
    if not source_path:
        return None
    raw_root = Path(source_path)
    if not raw_root.is_dir():
        return None
    with suppress(OSError):
        return raw_root.resolve()
    return None


def _append_plugin_rom_def_sources(
    rec: PluginRecord,
    *,
    candidates: Iterable[Path],
    plugin_root: Path | None,
    rom_sources: list[PluginRomDefSource],
    seen: set[tuple[str, str]],
) -> None:
    manifest = rec.manifest
    plugin_name = manifest.name if manifest is not None else rec.plugin_id
    plugin_version = manifest.version if manifest is not None else ""
    is_builtin = bool(
        (manifest.builtin if manifest is not None else False) or rec.source == "builtin"
    )
    added = False
    for path in candidates:
        try:
            resolved = path.expanduser().resolve()
            if not resolved.exists():
                continue
            key = (rec.plugin_id, os.path.normcase(str(resolved)))
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        added = True
        rom_sources.append(
            PluginRomDefSource(
                path=resolved,
                plugin_id=rec.plugin_id,
                plugin_name=plugin_name,
                plugin_version=plugin_version,
                builtin=is_builtin,
                plugin_root=plugin_root,
            )
        )
    if not added and plugin_root is not None:
        key = (rec.plugin_id, os.path.normcase(str(plugin_root)))
        if key not in seen:
            seen.add(key)
            rom_sources.append(
                PluginRomDefSource(
                    path=plugin_root,
                    plugin_id=rec.plugin_id,
                    plugin_name=plugin_name,
                    plugin_version=plugin_version,
                    builtin=is_builtin,
                    plugin_root=plugin_root,
                )
            )


def collect_bundled_rom_definition_sources(
    record_order: Iterable[str],
    records: Mapping[str, PluginRecord],
    loaded_ids: set[str],
    rom_definition_sources: Iterable[tuple[int, str, Path]],
    rom_formats: RomFormatRegistry,
) -> tuple[PluginRomDefSource, ...]:
    """Collect ownership metadata for plugin-provided and plugin-bundled ROM definition paths."""
    explicit_by_plugin: dict[str, list[Path]] = {}
    for _eid, pid, path in rom_definition_sources:
        explicit_by_plugin.setdefault(pid, []).append(path)

    sources: list[PluginRomDefSource] = []
    seen: set[tuple[str, str]] = set()
    for pid in record_order:
        rec = records.get(pid)
        if rec is None:
            continue
        candidates: list[Path] = []
        if pid in loaded_ids and pid in explicit_by_plugin:
            candidates.extend(explicit_by_plugin[pid])
        elif rec.source_path:
            candidates.extend(discover_plugin_bundled_rom_defs(Path(rec.source_path), rom_formats))
        _append_plugin_rom_def_sources(
            rec,
            candidates=candidates,
            plugin_root=_resolve_plugin_root(rec.source_path),
            rom_sources=sources,
            seen=seen,
        )
    return tuple(sources)
