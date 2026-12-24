"""Toolkit-free display name and origin resolution for ROM definition sources."""

from __future__ import annotations

import json
import os
import tomllib
import zipfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from nulz.rom.def_sharded import MAX_DEF_ZIP_ENTRIES, safe_read_zip_member
from nulz.rom.models import DEFAULT_INDEX_NAME, DEFAULT_PACK_NAME

if TYPE_CHECKING:
    from collections.abc import Sequence

_MAX_META_BYTES = 2 * 1024 * 1024
_MAX_TOTAL_META_BYTES = 4 * _MAX_META_BYTES
_GENERIC_PACK_NAMES: frozenset[str] = frozenset(
    {"rom-defs", "rom_defs", "defs", "rom-defs.json", "index.json"}
)
_LOCAL_FILE_SUFFIXES: frozenset[str] = frozenset({".xml", ".json", ".zip"})


@dataclass(frozen=True)
class PluginRomDefSource:
    """Ownership metadata linking a ROM definition path to its providing plugin."""

    path: Path
    plugin_id: str
    plugin_name: str
    plugin_version: str = ""
    builtin: bool = False
    plugin_root: Path | None = None


@dataclass(frozen=True)
class DefinitionSourceDisplayInfo:
    """Resolved human-readable display name, origin label, and full path for a source."""

    display_name: str
    origin: str
    resolved_path: str


def _norm_key(path: Path | str) -> str:
    raw = str(path).strip()
    if not raw:
        return ""
    try:
        return os.path.normcase(str(Path(raw).expanduser().resolve()))
    except OSError:
        return os.path.normcase(raw)


def _safe_resolve(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except OSError:
        return path.expanduser()


def _extract_name_from_mapping(doc: Mapping[str, object]) -> str:
    for key in ("rom_defs_name", "name", "pack_name", "title", "display_name"):
        val = doc.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    nested = doc.get("pack")
    if isinstance(nested, Mapping):
        for key in ("rom_defs_name", "name", "pack_name", "title", "display_name"):
            val: object = nested.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _read_bounded_bytes(path: Path) -> bytes | None:
    try:
        if not path.is_file() or path.is_symlink():
            return None
        if path.stat().st_size > _MAX_META_BYTES:
            return None
        with path.open("rb") as fh:
            data = fh.read(_MAX_META_BYTES + 1)
    except OSError:
        return None
    return data if len(data) <= _MAX_META_BYTES else None


def _read_toml_pack_name(pack_toml: Path, *, expected_target: Path | None = None) -> str:
    raw = _read_bounded_bytes(pack_toml)
    if raw is None:
        return ""
    try:
        doc = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        return ""
    pack_tbl = doc.get("pack", doc)
    if not isinstance(pack_tbl, dict):
        return ""
    if expected_target is not None:
        rel_raw = pack_tbl.get("rom_defs")
        if isinstance(rel_raw, str) and rel_raw.strip():
            rel_target = _safe_resolve(pack_toml.parent / rel_raw.strip())
            if _norm_key(rel_target) != _norm_key(expected_target):
                return ""
        else:
            return ""
    return _extract_name_from_mapping(pack_tbl)


def _read_pack_toml_name(src: Path) -> str:
    if src.is_dir():
        in_dir = _read_toml_pack_name(src / "pack.toml")
        if in_dir:
            return in_dir
    parent_toml = src.parent / "pack.toml"
    if parent_toml.is_file():
        return _read_toml_pack_name(parent_toml, expected_target=src)
    return ""


def _read_json_file_pack_name(json_path: Path) -> str:
    raw = _read_bounded_bytes(json_path)
    if raw is None:
        return ""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return ""
    return _extract_name_from_mapping(doc) if isinstance(doc, dict) else ""


def _read_zip_member_bytes(
    zf: zipfile.ZipFile,
    member: str,
    budget: list[int],
) -> bytes | None:
    if budget[0] <= 0:
        return None
    try:
        raw = safe_read_zip_member(
            zf,
            member,
            max_file_bytes=_MAX_META_BYTES,
            remaining_total_bytes=budget[0],
        )
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return None
    budget[0] -= len(raw)
    return raw


def _is_ignored_zip_member(member: str) -> bool:
    norm = member.replace("\\", "/")
    if norm.endswith("/"):
        return True
    if norm.startswith("__MACOSX/") or "/__MACOSX/" in norm:
        return True
    return norm.rsplit("/", 1)[-1].startswith("._")


def _read_zip_json_name(
    zf: zipfile.ZipFile,
    names: Sequence[str],
    budget: list[int],
) -> str:
    candidates: list[tuple[int, int, str]] = []
    for member in names:
        norm = member.replace("\\", "/")
        basename = norm.rsplit("/", 1)[-1]
        if basename == DEFAULT_INDEX_NAME:
            kind_rank = 0
        elif basename == DEFAULT_PACK_NAME:
            kind_rank = 1
        else:
            continue
        candidates.append((norm.count("/"), kind_rank, member))
    candidates.sort()

    for _depth, _rank, member in candidates:
        if budget[0] <= 0:
            return ""
        raw = _read_zip_member_bytes(zf, member, budget)
        if raw is None:
            continue
        with suppress(UnicodeError, json.JSONDecodeError):
            doc = json.loads(raw.decode("utf-8"))
            if isinstance(doc, dict):
                found = _extract_name_from_mapping(doc)
                if found:
                    return found
    return ""


def _read_zip_toml_name(
    zf: zipfile.ZipFile,
    names: Sequence[str],
    budget: list[int],
) -> str:
    for member in names:
        if budget[0] <= 0:
            return ""
        norm = member.replace("\\", "/")
        if norm != "pack.toml" and not norm.endswith("/pack.toml"):
            continue
        raw = _read_zip_member_bytes(zf, member, budget)
        if raw is None:
            continue
        with suppress(UnicodeError, tomllib.TOMLDecodeError):
            doc = tomllib.loads(raw.decode("utf-8"))
            pack_tbl = doc.get("pack", doc)
            if isinstance(pack_tbl, dict):
                found = _extract_name_from_mapping(pack_tbl)
                if found:
                    return found
    return ""


def _read_zip_pack_name(zip_path: Path) -> str:
    if not zip_path.is_file() or zip_path.is_symlink():
        return ""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            raw_names = zf.namelist()
            if len(raw_names) > MAX_DEF_ZIP_ENTRIES:
                return ""
            names = sorted(
                (name for name in raw_names if not _is_ignored_zip_member(name)),
                key=lambda n: (n.replace("\\", "/").count("/"), n),
            )
            budget = [_MAX_TOTAL_META_BYTES]
            return _read_zip_toml_name(zf, names, budget) or _read_zip_json_name(zf, names, budget)
    except (OSError, zipfile.BadZipFile):
        return ""


def _read_pack_metadata_name(src: Path) -> str:
    toml_name = _read_pack_toml_name(src)
    if toml_name:
        return toml_name
    if src.is_dir():
        for fname in (DEFAULT_INDEX_NAME, DEFAULT_PACK_NAME):
            found = _read_json_file_pack_name(src / fname)
            if found:
                return found
        return ""
    if src.is_file():
        suffix = src.suffix.lower()
        if suffix == ".json":
            return _read_json_file_pack_name(src)
        if suffix == ".zip":
            return _read_zip_pack_name(src)
    return ""


def _match_plugin_source(
    resolved: Path,
    norm_key: str,
    plugin_sources: Sequence[PluginRomDefSource],
) -> PluginRomDefSource | None:
    for ps in plugin_sources:
        if _norm_key(ps.path) == norm_key:
            return ps
    for ps in plugin_sources:
        if ps.plugin_root is not None:
            root_resolved = _safe_resolve(ps.plugin_root)
            if resolved == root_resolved or resolved.is_relative_to(root_resolved):
                return ps
    return None


def _format_plugin_display_name(
    ps: PluginRomDefSource,
    resolved: Path,
    plugin_sources: Sequence[PluginRomDefSource],
) -> str:
    base = ps.plugin_name.strip() or ps.plugin_id
    name = base if base.lower().endswith("rom definitions") else f"{base} ROM Definitions"
    same_plugin_paths = {
        _norm_key(item.path) for item in plugin_sources if item.plugin_id == ps.plugin_id
    }
    if len(same_plugin_paths) > 1 and resolved.name.lower() not in _GENERIC_PACK_NAMES:
        return f"{name} ({resolved.name})"
    return name


def _format_plugin_origin(ps: PluginRomDefSource) -> str:
    if ps.builtin:
        return "Built-in"
    pname = ps.plugin_name.strip() or ps.plugin_id
    ver = ps.plugin_version.strip().lstrip("vV")
    return f"Plugin: {pname} v{ver}" if ver else f"Plugin: {pname}"


def resolve_definition_source_display_info(
    path: Path | str,
    *,
    plugin_sources: Sequence[PluginRomDefSource] = (),
    builtin_paths: Sequence[Path] = (),
) -> DefinitionSourceDisplayInfo:
    """Resolve human-readable pack name, origin label, and full path for a definition source."""
    raw_str = str(path).strip()
    raw_path = Path(raw_str).expanduser()
    resolved = _safe_resolve(raw_path)
    norm_key = _norm_key(resolved)

    matched_plugin = _match_plugin_source(resolved, norm_key, plugin_sources)
    pack_meta_name = _read_pack_metadata_name(resolved)

    if pack_meta_name:
        display_name = pack_meta_name
    elif matched_plugin is not None:
        display_name = _format_plugin_display_name(matched_plugin, resolved, plugin_sources)
    else:
        display_name = resolved.name or raw_str

    builtin_keys = {_norm_key(bp) for bp in builtin_paths}
    if matched_plugin is not None:
        origin = _format_plugin_origin(matched_plugin)
    elif norm_key in builtin_keys:
        origin = "Built-in"
    elif resolved.is_dir():
        origin = "Local folder"
    elif resolved.is_file() or resolved.suffix.lower() in _LOCAL_FILE_SUFFIXES:
        origin = "Local file"
    else:
        origin = "Local folder"

    return DefinitionSourceDisplayInfo(
        display_name=display_name,
        origin=origin,
        resolved_path=str(resolved),
    )


__all__ = [
    "DefinitionSourceDisplayInfo",
    "PluginRomDefSource",
    "resolve_definition_source_display_info",
]
