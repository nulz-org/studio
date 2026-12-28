"""Primitive value parsers, raw dataclasses, and file/registration helpers for RomRaider defs."""

from __future__ import annotations

import math
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from nulz.rom.def_sharded import (
    MAX_DEF_FILE_BYTES,
    MAX_DEF_ZIP_ENTRIES,
    MAX_DEF_ZIP_TOTAL_BYTES,
    safe_read_file_bytes,
    safe_read_zip_member,
)
from nulz.rom.scaling import parse_hex_bytes

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nulz.rom.models import XmlChecksumDef

_FILESIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(kib|mib|kb|mb|k|m|b)?\s*$", re.IGNORECASE)
MAX_INHERITANCE_DEPTH = 128

# Plugin-extensible logger parameter ID -> dashboard channel_key map.
_KNOWN_LOGPARAM_CHANNELS: dict[str, str] = {}


def register_logparam_aliases(aliases: Mapping[str, str]) -> None:
    """Register logger parameter ID -> channel_key aliases for RomRaider XML loading."""
    for logparam, channel_key in aliases.items():
        lp = str(logparam or "").strip()
        ck = str(channel_key or "").strip()
        if lp and ck:
            _KNOWN_LOGPARAM_CHANNELS[lp] = ck


def clear_logparam_aliases() -> None:
    """Clear registered logger parameter aliases."""
    _KNOWN_LOGPARAM_CHANNELS.clear()


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _is_ignored_zip_member(name: str) -> bool:
    norm = name.replace("\\", "/")
    return (
        norm.endswith("/")
        or norm.startswith("__MACOSX/")
        or "/__MACOSX/" in norm
        or Path(norm).name.startswith("._")
    )


def _parse_hex_addr(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.startswith("-"):
        raise ValueError(f"hex address must be non-negative: {raw!r}")
    if text.lower().startswith("0x"):
        text = text[2:]
    val = int(text, 16)
    if val < 0:
        raise ValueError(f"hex address must be non-negative: {raw!r}")
    return val


def _parse_signed_hex_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    sign = 1
    if text.startswith("-"):
        sign = -1
        text = text[1:].strip()
    elif text.startswith("+"):
        text = text[1:].strip()
    if text.lower().startswith("0x"):
        text = text[2:]
    if not text:
        raise ValueError(f"invalid hex value: {raw!r}")
    return sign * int(text, 16)


def _parse_int_auto(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.lower().startswith("0x"):
        return int(text, 16)
    return int(text, 10)


def _parse_float_opt(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    val = float(text)
    if not math.isfinite(val):
        return None
    return val


def _parse_bool(raw: str | None) -> bool | None:
    if raw is None:
        return None
    text = raw.strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    return None


def _parse_explicit_endian(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = raw.strip().lower()
    if text in ("little", "le", "little-endian"):
        return "little"
    if text in ("big", "be", "big-endian"):
        return "big"
    return None


def _parse_endian(raw: str | None, default: str = "big") -> str:
    parsed = _parse_explicit_endian(raw)
    return parsed if parsed is not None else default


def _parse_filesize(raw: str | None) -> int:
    if raw is None or not raw.strip():
        return 0
    text = raw.strip()
    if text.lower().startswith("0x"):
        return int(text, 16)
    match = _FILESIZE_RE.match(text)
    if match is None:
        raise ValueError(f"invalid RomRaider filesize: {raw!r}")
    amount = float(match.group(1))
    unit = (match.group(2) or "b").lower()
    if unit in ("k", "kb", "kib"):
        return round(amount * 1024)
    if unit in ("m", "mb", "mib"):
        return round(amount * 1024 * 1024)
    return round(amount)


def _normalize_category(raw: str | None) -> str:
    if raw is None or not raw.strip():
        return "General"
    text = str(raw).strip()
    raw_parts = re.split(r"/{2,}", text) if "//" in text else text.split(" / ")
    parts = [stripped for part in raw_parts if (stripped := part.strip().strip("/").strip())]
    return " / ".join(parts) if parts else "General"


def _parse_hex_bytes(raw: str) -> bytes:
    return parse_hex_bytes(raw)


def _parse_static_values(items: Sequence[str]) -> tuple[float | str, ...]:
    out: list[float | str] = []
    for item in items:
        text = item.strip()
        try:
            fval = float(text)
            if math.isfinite(fval):
                out.append(fval)
            else:
                out.append(text)
        except ValueError:
            out.append(text)
    return tuple(out)


def _normalize_table_type(raw: str | None) -> str | None:
    if raw is None or not raw.strip():
        return None
    low = raw.strip().lower()
    mapping = {
        "3d": "3D",
        "2d": "2D",
        "1d": "1D",
        "switch": "Switch",
        "bitwiseswitch": "BitwiseSwitch",
        "bitwise switch": "BitwiseSwitch",
    }
    return mapping.get(low)


def _axis_slot(axis_type: str | None) -> tuple[str, bool] | None:
    """Return ``('x'|'y', is_static)`` for a RomRaider child axis type string."""
    if axis_type is None or not axis_type:
        return None
    low = axis_type.strip().lower()
    slot_map = {
        "x axis": ("x", False),
        "y axis": ("y", False),
        "static x axis": ("x", True),
        "static y axis": ("y", True),
    }
    return slot_map.get(low)


@dataclass
class _RawAxis:
    slot: str  # "x" | "y"
    is_static: bool = False
    explicit_slot: bool = False
    attrs: dict[str, str] = field(default_factory=dict)
    description: str = ""
    scalings: list[dict[str, str]] = field(default_factory=list)
    data_values: list[str] = field(default_factory=list)
    addr_offset: int | None = None

    def copy(self) -> _RawAxis:
        return _RawAxis(
            slot=self.slot,
            is_static=self.is_static,
            explicit_slot=self.explicit_slot,
            attrs=dict(self.attrs),
            description=self.description,
            scalings=[dict(s) for s in self.scalings],
            data_values=list(self.data_values),
            addr_offset=self.addr_offset,
        )


@dataclass
class _RawTable:
    name: str
    attrs: dict[str, str] = field(default_factory=dict)
    description: str = ""
    scalings: list[dict[str, str]] = field(default_factory=list)
    axes: list[_RawAxis] = field(default_factory=list)
    states: list[tuple[str, str]] = field(default_factory=list)
    bits: list[tuple[str, int]] = field(default_factory=list)
    addr_offset: int | None = None
    unmatched_child_stub: bool = False

    def copy(self) -> _RawTable:
        return _RawTable(
            name=self.name,
            attrs=dict(self.attrs),
            description=self.description,
            scalings=[dict(s) for s in self.scalings],
            axes=[a.copy() for a in self.axes],
            states=list(self.states),
            bits=list(self.bits),
            addr_offset=self.addr_offset,
            unmatched_child_stub=self.unmatched_child_stub,
        )


@dataclass
class _RawRom:
    xmlid: str
    base: str | None
    romid_fields: dict[str, str]
    file_scaling_bases: dict[str, dict[str, str]]
    rom_scaling_bases: dict[str, dict[str, str]]
    checksums: list[XmlChecksumDef]
    tables: list[_RawTable]
    source_path: Path | None = None
    id_addr_offset: int | None = None
    memmodel_endian: str | None = None

    @property
    def effective_scaling_bases(self) -> dict[str, dict[str, str]]:
        merged = {k: dict(v) for k, v in self.file_scaling_bases.items()}
        merged.update({k: dict(v) for k, v in self.rom_scaling_bases.items()})
        return merged


def _register_file_raw_roms(
    raw_roms: Sequence[_RawRom],
    raw_by_key: dict[str, _RawRom],
    claimed_local: set[str],
    *,
    allow_local_override: bool = False,
) -> list[str]:
    """Register raw ROMs from one XML document, supporting same-xmlid override chains."""
    keys: list[str] = []
    seen_in_file: set[str] = set()
    shadow_seq = 0
    for raw_item in raw_roms:
        raw = raw_item
        key = raw.xmlid.strip().upper()
        if raw.base is not None and raw.base.strip().upper() == key and key in raw_by_key:
            shadow_seq += 1
            shadow_key = f"{key}__BASE_{shadow_seq}"
            while shadow_key in raw_by_key:
                shadow_seq += 1
                shadow_key = f"{key}__BASE_{shadow_seq}"
            raw_by_key[shadow_key] = raw_by_key[key]
            raw = _RawRom(
                xmlid=raw.xmlid,
                base=shadow_key,
                romid_fields=raw.romid_fields,
                file_scaling_bases=raw.file_scaling_bases,
                rom_scaling_bases=raw.rom_scaling_bases,
                checksums=raw.checksums,
                tables=raw.tables,
                source_path=raw.source_path,
                id_addr_offset=raw.id_addr_offset,
                memmodel_endian=raw.memmodel_endian,
            )
            raw_by_key[key] = raw
            claimed_local.add(key)
        elif allow_local_override or key not in claimed_local:
            raw_by_key[key] = raw
            claimed_local.add(key)
        if key not in seen_in_file:
            seen_in_file.add(key)
            keys.append(key)
    return keys


def _register_multifile_raw_roms(
    per_file_docs: Sequence[tuple[Path, list[_RawRom]]],
    raw_by_key: dict[str, _RawRom],
    claimed_local: set[str],
) -> list[tuple[Path, list[str]]]:
    per_file_keys: list[tuple[Path, list[str]]] = []
    deferred_refinements: list[_RawRom] = []
    for path, raw_roms in per_file_docs:
        base_batch: list[_RawRom] = []
        file_keys: list[str] = []
        seen_f: set[str] = set()
        for raw in raw_roms:
            k = raw.xmlid.strip().upper()
            if k not in seen_f:
                seen_f.add(k)
                file_keys.append(k)
            if raw.base is not None and raw.base.strip().upper() == k:
                deferred_refinements.append(raw)
            else:
                base_batch.append(raw)
        _register_file_raw_roms(base_batch, raw_by_key, claimed_local, allow_local_override=False)
        per_file_keys.append((path, file_keys))
    if deferred_refinements:
        _register_file_raw_roms(
            deferred_refinements, raw_by_key, claimed_local, allow_local_override=False
        )
    return per_file_keys


def _register_parsed_docs(
    parsed_docs: Sequence[tuple[Path, list[_RawRom], dict[str, dict[str, str]]]],
    raw_by_key: dict[str, _RawRom],
    shared_scalings: dict[str, dict[str, str]],
    *,
    multi: bool,
) -> list[str]:
    claimed_local: set[str] = set()
    claimed_local_scalings: set[str] = set()
    local_keys: list[str] = []
    deferred_refinements: list[_RawRom] = []
    for _entry_path, raw_roms, top_bases in parsed_docs:
        for k, v in top_bases.items():
            if k not in claimed_local_scalings:
                shared_scalings[k] = dict(v)
                claimed_local_scalings.add(k)
        if multi:
            base_batch: list[_RawRom] = []
            for raw in raw_roms:
                rk = raw.xmlid.strip().upper()
                if raw.base is not None and raw.base.strip().upper() == rk:
                    deferred_refinements.append(raw)
                else:
                    base_batch.append(raw)
            local_keys.extend(
                _register_file_raw_roms(
                    base_batch, raw_by_key, claimed_local, allow_local_override=False
                )
            )
        else:
            local_keys.extend(
                _register_file_raw_roms(
                    raw_roms, raw_by_key, claimed_local, allow_local_override=True
                )
            )
    if deferred_refinements:
        local_keys.extend(
            _register_file_raw_roms(
                deferred_refinements, raw_by_key, claimed_local, allow_local_override=False
            )
        )
    return list(dict.fromkeys(local_keys))


def _iter_dir_xml_files(directory: Path) -> list[Path]:
    found = [
        fp
        for fp in directory.rglob("*")
        if fp.is_file()
        and fp.suffix.lower() == ".xml"
        and not fp.name.startswith("._")
        and "__MACOSX" not in fp.parts
    ]
    found.sort()
    return found


def _collect_xml_payloads_from_path(path: Path) -> list[tuple[Path, bytes]]:
    if path.is_dir():
        xml_files = _iter_dir_xml_files(path)
        if not xml_files:
            raise FileNotFoundError(f"no *.xml files found in {path}")
        return [(fp, safe_read_file_bytes(fp)) for fp in xml_files]
    if path.suffix.lower() == ".zip":
        entries: list[tuple[Path, bytes]] = []
        with zipfile.ZipFile(path, "r") as archive:
            all_names = archive.namelist()
            if len(all_names) > MAX_DEF_ZIP_ENTRIES:
                raise ValueError(
                    f"archive {path.name} has {len(all_names)} entries "
                    f"(limit {MAX_DEF_ZIP_ENTRIES})"
                )
            members = sorted(
                name
                for name in all_names
                if name.lower().endswith(".xml") and not _is_ignored_zip_member(name)
            )
            if not members:
                raise ValueError(f"archive {path.name} does not contain any .xml files")
            remaining = MAX_DEF_ZIP_TOTAL_BYTES
            for member in members:
                data = safe_read_zip_member(
                    archive,
                    member,
                    max_file_bytes=MAX_DEF_FILE_BYTES,
                    remaining_total_bytes=remaining,
                )
                remaining -= len(data)
                entries.append((path, data))
        return entries
    return [(path, safe_read_file_bytes(path))]
