"""Safe file/ZIP readers and sharded/JSON ROM definition pack loaders."""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.rom.def_parsing import _parse_pack_document_raw, _resolve_inherited_tables
from nulz.rom.models import (
    DEFAULT_INDEX_NAME,
    DEFAULT_PACK_NAME,
    SCHEMA_VERSION,
    SHARDED_PACK_FORMAT,
    RomDefinition,
    RomDefinitionPack,
    RomSupersession,
    merge_supersessions,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

MAX_DEF_FILE_BYTES = 32 * 1024 * 1024
MAX_DEF_ZIP_TOTAL_BYTES = 128 * 1024 * 1024
MAX_DEF_ZIP_ENTRIES = 2048


def safe_read_file_bytes(path: Path, *, max_bytes: int = MAX_DEF_FILE_BYTES) -> bytes:
    """Read a regular file up to ``max_bytes``, rejecting special files and oversized inputs."""
    if not path.is_file():
        raise ValueError(f"definition source is not a regular file: {path}")
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(
            f"definition file {path.name!r} ({size} bytes) exceeds size limit ({max_bytes} bytes)"
        )
    with path.open("rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"definition file {path.name!r} exceeds size limit ({max_bytes} bytes)")
    return data


def safe_read_zip_member(
    archive: zipfile.ZipFile,
    member: str,
    *,
    max_file_bytes: int = MAX_DEF_FILE_BYTES,
    remaining_total_bytes: int = MAX_DEF_ZIP_TOTAL_BYTES,
) -> bytes:
    """Read one ZIP entry with streaming uncompressed byte limits to guard against ZIP bombs."""
    limit = min(max_file_bytes, remaining_total_bytes)
    if limit <= 0:
        raise ValueError(
            f"archive uncompressed size exceeds safety limit ({MAX_DEF_ZIP_TOTAL_BYTES} bytes)"
        )
    info = archive.getinfo(member)
    if info.file_size > limit:
        raise ValueError(
            f"archive member {member!r} ({info.file_size} bytes) exceeds safety limit "
            f"({limit} bytes)"
        )
    with archive.open(info, "r") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise ValueError(
            f"archive member {member!r} exceeds uncompressed size limit ({limit} bytes)"
        )
    return data


def _is_sharded_index_doc(document: object) -> bool:
    return isinstance(document, dict) and bool(document.get("pack_format") == SHARDED_PACK_FORMAT)


def is_sharded_index_file(path: Path) -> bool:
    """Return True when ``path`` is a readable ``sharded-v1`` ROM definition pack index."""
    if not path.is_file() or path.is_symlink():
        return False
    try:
        raw = safe_read_file_bytes(path)
        doc: object = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return False
    return _is_sharded_index_doc(doc)


def is_sharded_index_zip_member(archive: zipfile.ZipFile, member: str) -> bool:
    """Return True when ZIP ``member`` decodes as a ``sharded-v1`` index document."""
    try:
        raw = safe_read_zip_member(archive, member)
        doc: object = json.loads(raw.decode("utf-8"))
    except (OSError, KeyError, UnicodeError, ValueError, json.JSONDecodeError, zipfile.BadZipFile):
        return False
    return _is_sharded_index_doc(doc)


def _validate_shard_filename(raw: object, *, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"sharded index {field_name} must be a non-empty filename string")
    name = raw.strip()
    if (
        "/" in name
        or "\\" in name
        or name in (".", "..")
        or ".." in name
        or name.startswith("._")
        or not name.endswith(".json")
    ):
        raise ValueError(
            f"sharded index {field_name} must be a plain .json filename without path traversal, "
            f"got {raw!r}"
        )
    return name


def _parse_shard_entry(
    idx: int,
    entry: object,
    *,
    source_label: str,
    seen_files: set[str],
    rom_to_shard: dict[str, str],
) -> tuple[str, tuple[str, ...]]:
    if not isinstance(entry, dict):
        raise ValueError(f"{source_label}: shards[{idx}] must be an object")
    filename = _validate_shard_filename(entry.get("file"), field_name=f"shards[{idx}].file")
    if filename in seen_files:
        raise ValueError(f"{source_label}: duplicate shard file {filename!r}")
    seen_files.add(filename)
    raw_roms = entry.get("roms")
    if not isinstance(raw_roms, list) or not raw_roms:
        raise ValueError(
            f"{source_label}: shards[{idx}] ({filename}) must list a non-empty 'roms' array"
        )
    shard_roms: list[str] = []
    for rom_item in raw_roms:
        if not isinstance(rom_item, str) or not rom_item.strip():
            raise ValueError(
                f"{source_label}: shards[{idx}] ({filename}) contains invalid ROM id {rom_item!r}"
            )
        xmlid = rom_item.strip()
        norm = xmlid.upper()
        if norm in rom_to_shard:
            raise ValueError(
                f"{source_label}: duplicate ROM {xmlid!r} across shards "
                f"({rom_to_shard[norm]!r} and {filename!r})"
            )
        rom_to_shard[norm] = filename
        shard_roms.append(xmlid)
    return filename, tuple(shard_roms)


def _parse_sharded_index(
    document: dict[str, Any], *, source_label: str
) -> tuple[list[tuple[str, tuple[str, ...]]], str | None, dict[str, str]]:
    """Validate a ``sharded-v1`` index document.

    Returns ``(shards, supersessions_file, rom_to_shard)`` where ``shards`` is
    a list of ``(filename, rom_xmlids)`` tuples in manifest order and
    ``rom_to_shard`` maps uppercase ROM xmlid to its shard filename.
    """
    version = document.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) or version != SCHEMA_VERSION:
        raise ValueError(
            f"{source_label}: unsupported definition pack schema_version {version!r}, "
            f"expected {SCHEMA_VERSION}"
        )
    if document.get("pack_format") != SHARDED_PACK_FORMAT:
        raise ValueError(
            f"{source_label}: unsupported pack_format {document.get('pack_format')!r}, "
            f"expected {SHARDED_PACK_FORMAT!r}"
        )
    raw_shards = document.get("shards")
    if not isinstance(raw_shards, list) or not raw_shards:
        raise ValueError(f"{source_label}: sharded index must contain a non-empty 'shards' array")

    shards: list[tuple[str, tuple[str, ...]]] = []
    seen_files: set[str] = set()
    rom_to_shard: dict[str, str] = {}
    for idx, entry in enumerate(raw_shards):
        shards.append(
            _parse_shard_entry(
                idx,
                entry,
                source_label=source_label,
                seen_files=seen_files,
                rom_to_shard=rom_to_shard,
            )
        )

    sup_raw = document.get("supersessions_file")
    sup_file: str | None = None
    if sup_raw is not None:
        sup_file = _validate_shard_filename(sup_raw, field_name="supersessions_file")
        if sup_file in seen_files:
            raise ValueError(
                f"{source_label}: supersessions_file {sup_file!r} collides with a ROM shard"
            )

    return shards, sup_file, rom_to_shard


def _verify_shard_rom_ids(
    filename: str,
    expected_roms: tuple[str, ...],
    entries: list[tuple[RomDefinition, str | None]],
) -> None:
    actual = tuple(rom.rom_id.xmlid.strip() for rom, _ in entries)
    if {r.upper() for r in actual} != {r.upper() for r in expected_roms}:
        raise ValueError(
            f"shard {filename!r} ROM set {list(actual)!r} differs from index declaration "
            f"{list(expected_roms)!r}"
        )


def _load_sharded_pack(
    document: dict[str, Any],
    *,
    source_label: str,
    pack_source_path: Path,
    read_member: Callable[[str, str], tuple[dict[str, Any], Path]],
) -> RomDefinitionPack:
    shards, sup_file, _rom_to_shard = _parse_sharded_index(document, source_label=source_label)
    raw_entries: list[tuple[RomDefinition, str | None]] = []
    merged_supersessions: dict[str, RomSupersession] = {}
    for filename, expected_roms in shards:
        doc, member_source = read_member(filename, "shard")
        sub_entries, sub_sup = _parse_pack_document_raw(doc, source_path=member_source)
        _verify_shard_rom_ids(filename, expected_roms, sub_entries)
        raw_entries.extend(sub_entries)
        if sub_sup:
            merged_supersessions = merge_supersessions(merged_supersessions, sub_sup)
    if sup_file is not None:
        sup_doc, sup_source = read_member(sup_file, "supersessions file")
        sup_entries, sub_sup = _parse_pack_document_raw(sup_doc, source_path=sup_source)
        if sup_entries:
            raise ValueError(f"supersessions file {sup_file!r} must not declare 'roms' entries")
        if sub_sup:
            merged_supersessions = merge_supersessions(merged_supersessions, sub_sup)
    roms = _resolve_inherited_tables(raw_entries)
    return RomDefinitionPack(
        schema_version=SCHEMA_VERSION,
        source_path=pack_source_path,
        roms=roms,
        supersessions=merged_supersessions,
    )


def _load_sharded_from_dir(index_path: Path, document: dict[str, Any]) -> RomDefinitionPack:
    base_dir = index_path if index_path.is_dir() else index_path.parent
    label = DEFAULT_INDEX_NAME if index_path.is_dir() else index_path.name

    def _read_dir_member(filename: str, kind: str) -> tuple[dict[str, Any], Path]:
        member_path = base_dir / filename
        if member_path.is_symlink() or not member_path.is_file():
            raise FileNotFoundError(
                f"sharded definition pack missing {kind} {filename!r} referenced by {index_path}"
            )
        return json.loads(safe_read_file_bytes(member_path).decode("utf-8")), member_path

    return _load_sharded_pack(
        document,
        source_label=label,
        pack_source_path=base_dir,
        read_member=_read_dir_member,
    )


def _load_sharded_from_zip(
    archive: zipfile.ZipFile,
    index_member: str,
    document: dict[str, Any],
    *,
    source_path: Path,
    remaining: int,
) -> RomDefinitionPack:
    norm_index = index_member.replace("\\", "/")
    prefix = f"{norm_index.rsplit('/', 1)[0]}/" if "/" in norm_index else ""
    member_by_norm = {
        norm: name
        for name in archive.namelist()
        if not (norm := name.replace("\\", "/")).endswith("/")
        and not norm.startswith("__MACOSX/")
        and "/__MACOSX/" not in norm
        and not Path(norm).name.startswith("._")
    }
    budget = [remaining]

    def _read_zip_member(filename: str, kind: str) -> tuple[dict[str, Any], Path]:
        target_norm = f"{prefix}{filename}"
        actual_name = member_by_norm.get(target_norm)
        if actual_name is None:
            raise ValueError(
                f"archive {source_path.name} is missing {kind} {target_norm!r} "
                f"referenced by {norm_index}"
            )
        raw_bytes = safe_read_zip_member(archive, actual_name, remaining_total_bytes=budget[0])
        budget[0] -= len(raw_bytes)
        return json.loads(raw_bytes.decode("utf-8")), source_path

    return _load_sharded_pack(
        document,
        source_label=norm_index,
        pack_source_path=source_path,
        read_member=_read_zip_member,
    )


def _load_one_shard_entries(
    base_dir: Path,
    index_path: Path,
    filename: str,
    expected_roms: tuple[str, ...],
) -> dict[str, tuple[RomDefinition, str | None]]:
    shard_path = base_dir / filename
    if shard_path.is_symlink() or not shard_path.is_file():
        raise FileNotFoundError(
            f"sharded definition pack missing shard {filename!r} referenced by {index_path}"
        )
    shard_doc = json.loads(safe_read_file_bytes(shard_path).decode("utf-8"))
    entries, _sup = _parse_pack_document_raw(shard_doc, source_path=shard_path)
    _verify_shard_rom_ids(filename, expected_roms, entries)
    return {rom_def.rom_id.xmlid.strip().upper(): (rom_def, inh) for rom_def, inh in entries}


def load_sharded_rom_definition(path: Path | str, xmlid: str) -> RomDefinition | None:
    """Lazily load one ROM definition from a sharded pack directory or ``index.json``.

    Reads only ``index.json`` plus the shard containing ``xmlid`` (and, when
    ``inherits_tables_from`` points to a base in another shard, that base shard).
    """
    source = Path(path)
    index_path = source / DEFAULT_INDEX_NAME if source.is_dir() else source
    if index_path.is_symlink() or not index_path.is_file():
        raise FileNotFoundError(f"sharded definition pack index not found: {index_path}")
    doc = json.loads(safe_read_file_bytes(index_path).decode("utf-8"))
    if not _is_sharded_index_doc(doc):
        raise ValueError(f"{index_path}: expected pack_format {SHARDED_PACK_FORMAT!r}")
    shards, _sup_file, rom_to_shard = _parse_sharded_index(doc, source_label=index_path.name)
    shard_expected = dict(shards)
    target_key = xmlid.strip().upper()
    shard_name = rom_to_shard.get(target_key)
    if shard_name is None:
        return None

    base_dir = index_path.parent
    primary_by_key = _load_one_shard_entries(
        base_dir, index_path, shard_name, shard_expected[shard_name]
    )
    target_pair = primary_by_key.get(target_key)
    if target_pair is None:
        return None

    _target_rom, inherits_from = target_pair
    needed: list[tuple[RomDefinition, str | None]] = [target_pair]
    if inherits_from is not None and inherits_from:
        base_key = inherits_from.strip().upper()
        base_shard = rom_to_shard.get(base_key) if base_key != target_key else None
        if base_shard is not None:
            base_map = (
                primary_by_key
                if base_shard == shard_name
                else _load_one_shard_entries(
                    base_dir, index_path, base_shard, shard_expected[base_shard]
                )
            )
            base_pair = base_map.get(base_key)
            if base_pair is not None:
                needed.insert(0, base_pair)

    resolved = _resolve_inherited_tables(needed)
    return next(
        (rom_def for rom_def in resolved if rom_def.rom_id.xmlid.strip().upper() == target_key),
        None,
    )


def parse_definition_pack_document(
    document: dict[str, Any], *, source_path: Path | None = None
) -> RomDefinitionPack:
    if _is_sharded_index_doc(document):
        if source_path is None:
            raise ValueError("sharded definition pack index requires a filesystem source_path")
        return _load_sharded_from_dir(source_path, document)
    raw_entries, supersessions = _parse_pack_document_raw(document, source_path=source_path)
    roms = _resolve_inherited_tables(raw_entries)
    return RomDefinitionPack(
        schema_version=SCHEMA_VERSION,
        source_path=source_path,
        roms=roms,
        supersessions=supersessions,
    )


def _load_json_pack_dir(source: Path) -> RomDefinitionPack:
    candidate = source / DEFAULT_PACK_NAME
    if candidate.is_file():
        return load_json_definition_pack(candidate)
    index_candidate = source / DEFAULT_INDEX_NAME
    if is_sharded_index_file(index_candidate):
        doc = json.loads(safe_read_file_bytes(index_candidate).decode("utf-8"))
        return _load_sharded_from_dir(index_candidate, doc)
    json_files = sorted(p for p in source.glob("*.romdef.json") if p.is_file())
    if not json_files:
        raise FileNotFoundError(
            f"no {DEFAULT_PACK_NAME}, {DEFAULT_INDEX_NAME}, or *.romdef.json found in {source}"
        )
    raw_entries: list[tuple[RomDefinition, str | None]] = []
    merged_supersessions: dict[str, RomSupersession] = {}
    for file_path in json_files:
        doc = json.loads(safe_read_file_bytes(file_path).decode("utf-8"))
        sub_entries, sub_sup = _parse_pack_document_raw(doc, source_path=file_path)
        raw_entries.extend(sub_entries)
        if sub_sup:
            merged_supersessions = merge_supersessions(merged_supersessions, sub_sup)
    roms = _resolve_inherited_tables(raw_entries)
    return RomDefinitionPack(
        schema_version=SCHEMA_VERSION,
        source_path=source,
        roms=roms,
        supersessions=merged_supersessions,
    )


def _load_json_pack_zip(source: Path) -> RomDefinitionPack:
    with zipfile.ZipFile(source, "r") as archive:
        all_names = archive.namelist()
        if len(all_names) > MAX_DEF_ZIP_ENTRIES:
            raise ValueError(
                f"archive {source.name} has {len(all_names)} entries (limit {MAX_DEF_ZIP_ENTRIES})"
            )
        members = [
            name
            for name in all_names
            if not (norm := name.replace("\\", "/")).endswith("/")
            and not norm.startswith("__MACOSX/")
            and "/__MACOSX/" not in norm
            and not Path(norm).name.startswith("._")
        ]
        candidates = [
            name
            for name in sorted(members)
            if (norm := name.replace("\\", "/")) == DEFAULT_PACK_NAME
            or norm.endswith(f"/{DEFAULT_PACK_NAME}")
        ]
        remaining = MAX_DEF_ZIP_TOTAL_BYTES
        if not candidates:
            sharded_pack, remaining = _try_load_sharded_zip_members(
                archive, members, source=source, remaining=remaining
            )
            if sharded_pack is not None:
                return sharded_pack
            candidates = [
                name for name in sorted(members) if name.replace("\\", "/").endswith(".romdef.json")
            ]
        if not candidates:
            raise ValueError(f"archive {source.name} does not contain {DEFAULT_PACK_NAME}")
        raw_entries: list[tuple[RomDefinition, str | None]] = []
        merged_supersessions: dict[str, RomSupersession] = {}
        for member in candidates:
            raw_bytes = safe_read_zip_member(archive, member, remaining_total_bytes=remaining)
            remaining -= len(raw_bytes)
            doc = json.loads(raw_bytes.decode("utf-8"))
            sub_entries, sub_sup = _parse_pack_document_raw(doc, source_path=source)
            raw_entries.extend(sub_entries)
            if sub_sup:
                merged_supersessions = merge_supersessions(merged_supersessions, sub_sup)
        roms = _resolve_inherited_tables(raw_entries)
        return RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=source,
            roms=roms,
            supersessions=merged_supersessions,
        )


def _try_load_sharded_zip_members(
    archive: zipfile.ZipFile,
    members: list[str],
    *,
    source: Path,
    remaining: int,
) -> tuple[RomDefinitionPack | None, int]:
    index_members = [
        name
        for name in sorted(members)
        if (norm := name.replace("\\", "/")) == DEFAULT_INDEX_NAME
        or norm.endswith(f"/{DEFAULT_INDEX_NAME}")
    ]
    for index_member in index_members:
        raw_index = safe_read_zip_member(archive, index_member, remaining_total_bytes=remaining)
        remaining -= len(raw_index)
        try:
            index_doc = json.loads(raw_index.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            continue
        if _is_sharded_index_doc(index_doc):
            return (
                _load_sharded_from_zip(
                    archive,
                    index_member,
                    index_doc,
                    source_path=source,
                    remaining=remaining,
                ),
                remaining,
            )
    return None, remaining


def load_json_definition_pack(path: Path | str) -> RomDefinitionPack:
    """Load a project-native JSON ROM definition pack from a file, ZIP, or directory."""
    source = Path(path)
    if not source.exists():
        raise FileNotFoundError(f"definition pack not found: {source}")
    if source.is_dir():
        return _load_json_pack_dir(source)
    if source.suffix.lower() == ".zip":
        return _load_json_pack_zip(source)
    doc = json.loads(safe_read_file_bytes(source).decode("utf-8"))
    return parse_definition_pack_document(doc, source_path=source)


def default_definition_pack_path(
    search_dirs: Sequence[Path | str] | None = None,
) -> Path | None:
    """Locate a default ROM definition pack via ``NULZ_ROM_DEFS_PATH`` or explicit search dirs.

    Returns ``None`` when no explicit environment override or search directory contains
    a definition pack.
    """
    env_override = os.environ.get("NULZ_ROM_DEFS_PATH", "").strip()
    if env_override:
        candidate = Path(env_override).expanduser()
        if candidate.is_file() or candidate.is_dir():
            return candidate
    if search_dirs is not None:
        for base in search_dirs:
            base_path = Path(base)
            candidate = base_path / DEFAULT_PACK_NAME
            if candidate.is_file():
                return candidate
            sharded_here = base_path / DEFAULT_INDEX_NAME
            if is_sharded_index_file(sharded_here):
                return base_path
            sharded_sub = base_path / "rom-defs" / DEFAULT_INDEX_NAME
            if is_sharded_index_file(sharded_sub):
                return sharded_sub.parent
    return None
