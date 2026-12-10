"""Native RomRaider ECU XML definition provider (``RomFormatProvider``).

Supports standard RomRaider ECU XML files (Nissan, Subaru, BMW, and community
repositories), including:
- ``<roms>`` root (or single ``<rom>`` root) with multiple ``<rom>`` entries
- multi-level and cross-file ``<rom base="...">`` inheritance with cycle checks
- ``<scalingbase>`` templates and multiple ``<scaling>`` entries per table/axis
- ``<romid>`` matching metadata (hex ``internalidaddress``, ``filesize``, etc.)
- ``<checksum>`` and ``<checksummodule>`` metadata preservation
- per-ROM, per-table, and per-axis endianness inheritance
- ``uint8``..``int32``, IEEE-754 ``float``, ``bloblist``, and ``hex`` storage
- ``swapxy``, ``flipx``, ``flipy`` geometry transforms and ``userlevel`` (1..5)
- safe XML parsing rejecting ``<!DOCTYPE`` / ``<!ENTITY`` declarations
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Iterable, Mapping, Sequence
import xml.etree.ElementTree as ET
import zipfile

from tools.can_dashboard.rom.defs import (
    SCHEMA_VERSION,
    AxisDef,
    BitDef,
    RomDefinition,
    RomDefinitionPack,
    RomIdDef,
    ScalingDef,
    SwitchStateDef,
    TableDef,
    XmlChecksumDef,
    _compile_expr,
    normalize_storage_type,
)

_FILESIZE_RE = re.compile(r"^\s*(\d+)\s*(kb|mb|b)?\s*$", re.IGNORECASE)
_UNSAFE_XML_DECL_RE = re.compile(r"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)

# Canonical VQ telemetry feed logger ID -> dashboard channel_key map.
_KNOWN_LOGPARAM_CHANNELS: dict[str, str] = {
    "X_VQ_Engine_Speed": "stock_rpm",
    "X_VQ_Coolant_Temperature": "coolant_551_c",
    "X_VQ_Accelerator_Pedal": "app_180_pct",
    "X_VQ_Base_Fuel_Schedule": "bfs",
    "X_VQ_Engine_Load": "normalized_load",
    "X_VQ_Timing_Command": "final_timing",
    "X_VQ_Total_Airflow": "maf_total",
    "X_VQ_Throttle_Target": "throttle_target_channel_0",
    "X_VQ_Absolute_Throttle": "absolute_throttle",
    "X_VQ_QH0_Flow_Potential": "request_flow",
    "X_VQ_QH0_Flow_Quantity": "alpha_n_flow",
    "X_VQ_Intake_Cam_B1": "intake_cvtc_actual_b1",
    "X_VQ_Intake_Cam_B2": "intake_cvtc_actual_b2",
    "X_VQ_STFT_B1": "stft_b1",
    "X_VQ_STFT_B2": "stft_b2",
    "X_VQ_Intake_Air_Temperature": "iat",
    "X_VQ_Battery_Voltage": "battery_voltage",
    "X_VQ_LTFT_B1": "ltft_b1",
    "X_VQ_LTFT_B2": "ltft_b2",
}


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _is_ignored_zip_member(name: str) -> bool:
    return (
        name.endswith("/")
        or name.startswith("__MACOSX/")
        or "/__MACOSX/" in name
        or Path(name).name.startswith("._")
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
    return float(text)


def _parse_bool(raw: str | None) -> bool | None:
    if raw is None:
        return None
    text = raw.strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    return None


def _parse_endian(raw: str | None, default: str = "big") -> str:
    if raw is None:
        return default
    text = raw.strip().lower()
    if text in ("little", "le", "little-endian"):
        return "little"
    if text in ("big", "be", "big-endian"):
        return "big"
    return default


def _parse_filesize(raw: str | None) -> int:
    if raw is None or not raw.strip():
        return 0
    text = raw.strip()
    if text.lower().startswith("0x"):
        return int(text, 16)
    match = _FILESIZE_RE.match(text)
    if match is None:
        raise ValueError(f"invalid RomRaider filesize: {raw!r}")
    amount = int(match.group(1))
    unit = (match.group(2) or "b").lower()
    if unit == "kb":
        return amount * 1024
    if unit == "mb":
        return amount * 1024 * 1024
    return amount


def _normalize_category(raw: str | None) -> str:
    if not raw or not raw.strip():
        return "General"
    text = str(raw).strip()
    sep = "//" if "//" in text else " / "
    parts = [part.strip() for part in text.split(sep) if part.strip()]
    return " / ".join(parts) if parts else "General"


def _parse_hex_bytes(raw: str) -> bytes:
    tokens = raw.strip().split()
    if not tokens:
        return b""
    cleaned: list[str] = []
    for tok in tokens:
        if tok.lower().startswith("0x"):
            tok = tok[2:]
        if len(tok) == 1:
            tok = "0" + tok
        cleaned.append(tok)
    joined = "".join(cleaned)
    return bytes.fromhex(joined)


def _parse_static_values(items: Sequence[str]) -> tuple[float | str, ...]:
    out: list[float | str] = []
    for item in items:
        text = item.strip()
        try:
            out.append(float(text))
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
    if not axis_type:
        return None
    low = axis_type.strip().lower()
    if low == "x axis":
        return ("x", False)
    if low == "y axis":
        return ("y", False)
    if low == "static x axis":
        return ("x", True)
    if low == "static y axis":
        return ("y", True)
    return None


@dataclass
class _RawAxis:
    slot: str  # "x" | "y"
    is_static: bool = False
    explicit_slot: bool = False
    attrs: dict[str, str] = field(default_factory=dict)
    description: str = ""
    scalings: list[dict[str, str]] = field(default_factory=list)
    data_values: list[str] = field(default_factory=list)

    def copy(self) -> _RawAxis:
        return _RawAxis(
            slot=self.slot,
            is_static=self.is_static,
            explicit_slot=self.explicit_slot,
            attrs=dict(self.attrs),
            description=self.description,
            scalings=[dict(s) for s in self.scalings],
            data_values=list(self.data_values),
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

    def copy(self) -> _RawTable:
        return _RawTable(
            name=self.name,
            attrs=dict(self.attrs),
            description=self.description,
            scalings=[dict(s) for s in self.scalings],
            axes=[a.copy() for a in self.axes],
            states=list(self.states),
            bits=list(self.bits),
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

    @property
    def effective_scaling_bases(self) -> dict[str, dict[str, str]]:
        merged = {k: dict(v) for k, v in self.file_scaling_bases.items()}
        merged.update({k: dict(v) for k, v in self.rom_scaling_bases.items()})
        return merged


def _parse_checksum_elem(elem: ET.Element) -> XmlChecksumDef:
    attrs = {k.lower(): v.strip() for k, v in elem.attrib.items()}
    known = {"type", "start", "end", "sumloc", "xorloc", "skiploc"}
    extra = tuple(sorted((k, v) for k, v in attrs.items() if k not in known))
    return XmlChecksumDef(
        type=attrs.get("type", ""),
        start=_parse_hex_addr(attrs.get("start")),
        end=_parse_hex_addr(attrs.get("end")),
        sum_loc=_parse_hex_addr(attrs.get("sumloc")),
        xor_loc=_parse_hex_addr(attrs.get("xorloc")),
        skip_loc=_parse_hex_addr(attrs.get("skiploc")),
        extra=extra,
    )


def _parse_raw_table_elem(elem: ET.Element) -> _RawTable | None:
    attrs = {k.lower(): v for k, v in elem.attrib.items()}
    name = attrs.get("name", "").strip()
    if not name:
        return None
    raw = _RawTable(name=name, attrs=attrs)
    seen_slots: set[str] = set()
    for child in elem:
        ctag = _strip_ns(child.tag)
        if ctag == "description":
            text = (child.text or "").strip()
            if text:
                raw.description = text
        elif ctag == "scaling":
            raw.scalings.append({k.lower(): v for k, v in child.attrib.items()})
        elif ctag == "state":
            st_attrs = {k.lower(): v for k, v in child.attrib.items()}
            st_name = st_attrs.get("name", "").strip()
            st_data = st_attrs.get("data", "").strip()
            if st_name and st_data:
                raw.states.append((st_name, st_data))
        elif ctag == "bit":
            b_attrs = {k.lower(): v for k, v in child.attrib.items()}
            b_name = b_attrs.get("name", "").strip()
            pos_raw = b_attrs.get("position") or b_attrs.get("bit")
            pos = _parse_int_auto(pos_raw)
            if b_name and pos is not None:
                raw.bits.append((b_name, pos))
        elif ctag == "table":
            ax_attrs = {k.lower(): v for k, v in child.attrib.items()}
            slot_info = _axis_slot(ax_attrs.get("type"))
            explicit_slot = slot_info is not None
            if slot_info is None:
                if "sizex" in ax_attrs and "sizey" not in ax_attrs:
                    slot_info = ("x", False)
                elif "sizey" in ax_attrs and "sizex" not in ax_attrs:
                    slot_info = ("y", False)
                else:
                    slot_info = ("x", False) if "x" not in seen_slots else ("y", False)
            slot, is_static = slot_info
            seen_slots.add(slot)
            ax = _RawAxis(
                slot=slot,
                is_static=is_static,
                explicit_slot=explicit_slot,
                attrs=ax_attrs,
            )
            for ax_child in child:
                ac_tag = _strip_ns(ax_child.tag)
                if ac_tag == "description":
                    desc = (ax_child.text or "").strip()
                    if desc:
                        ax.description = desc
                elif ac_tag == "scaling":
                    ax.scalings.append({k.lower(): v for k, v in ax_child.attrib.items()})
                elif ac_tag == "data":
                    ax.data_values.append((ax_child.text or "").strip())
            if ax.data_values and not ax.attrs.get("storageaddress"):
                ax.is_static = True
            raw.axes.append(ax)
    return raw


def _parse_raw_roms_from_xml_text(
    xml_text: str, *, source_path: Path | None = None
) -> list[_RawRom]:
    if _UNSAFE_XML_DECL_RE.search(xml_text):
        raise ValueError(
            "RomRaider XML DOCTYPE/ENTITY declarations are not permitted for safety"
        )
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"invalid RomRaider XML: {exc}") from exc

    root_tag = _strip_ns(root.tag)
    top_scaling_bases: dict[str, dict[str, str]] = {}
    rom_elems: list[ET.Element] = []

    if root_tag == "roms":
        for child in root:
            ctag = _strip_ns(child.tag)
            if ctag == "scalingbase":
                sb_attrs = {k.lower(): v for k, v in child.attrib.items()}
                sb_name = sb_attrs.get("name", "").strip()
                if sb_name:
                    top_scaling_bases[sb_name.lower()] = sb_attrs
            elif ctag == "rom":
                rom_elems.append(child)
    elif root_tag == "rom":
        rom_elems.append(root)
    else:
        raise ValueError(
            f"unexpected RomRaider XML root element <{root.tag}>; expected <roms> or <rom>"
        )

    raw_roms: list[_RawRom] = []
    for rom_elem in rom_elems:
        rom_attrs = {k.lower(): v for k, v in rom_elem.attrib.items()}
        base_id = rom_attrs.get("base", "").strip() or None
        romid_fields: dict[str, str] = {}
        rom_bases: dict[str, dict[str, str]] = {}
        checksums: list[XmlChecksumDef] = []
        tables: list[_RawTable] = []

        for child in rom_elem:
            ctag = _strip_ns(child.tag)
            if ctag == "romid":
                for field_elem in child:
                    ftag = _strip_ns(field_elem.tag)
                    val = (field_elem.text or "").strip()
                    if val:
                        romid_fields[ftag] = val
            elif ctag == "scalingbase":
                sb_attrs = {k.lower(): v for k, v in child.attrib.items()}
                sb_name = sb_attrs.get("name", "").strip()
                if sb_name:
                    rom_bases[sb_name.lower()] = sb_attrs
            elif ctag == "checksum":
                checksums.append(_parse_checksum_elem(child))
            elif ctag == "table":
                parsed_tbl = _parse_raw_table_elem(child)
                if parsed_tbl is not None:
                    tables.append(parsed_tbl)

        xmlid = romid_fields.get("xmlid", "").strip()
        if not xmlid:
            xmlid = romid_fields.get("internalidstring", "").strip()
        if not xmlid:
            continue

        raw_roms.append(
            _RawRom(
                xmlid=xmlid,
                base=base_id,
                romid_fields=romid_fields,
                file_scaling_bases={k: dict(v) for k, v in top_scaling_bases.items()},
                rom_scaling_bases=rom_bases,
                checksums=checksums,
                tables=tables,
                source_path=source_path,
            )
        )
    return raw_roms


def _merge_axis(parent: _RawAxis, child: _RawAxis) -> _RawAxis:
    merged = parent.copy()
    merged.attrs.update(child.attrs)
    if child.explicit_slot:
        merged.slot = child.slot
        merged.explicit_slot = True
        slot_info = _axis_slot(child.attrs.get("type"))
        if slot_info is not None:
            merged.is_static = slot_info[1]
    elif child.attrs.get("storageaddress"):
        merged.is_static = False
    if child.description:
        merged.description = child.description
    if child.scalings:
        merged.scalings = [dict(s) for s in child.scalings]
    if child.data_values:
        merged.data_values = list(child.data_values)
        if not merged.attrs.get("storageaddress"):
            merged.is_static = True
    return merged


def _merge_table(parent: _RawTable, child: _RawTable) -> _RawTable:
    merged = parent.copy()
    merged.attrs.update(child.attrs)
    if child.description:
        merged.description = child.description
    if child.scalings:
        merged.scalings = [dict(s) for s in child.scalings]
    if child.states:
        merged.states = list(child.states)
    if child.bits:
        merged.bits = list(child.bits)

    # Track whether child explicitly overrode table dimensions.
    child_set_sx = "sizex" in child.attrs
    child_set_sy = "sizey" in child.attrs
    touched_slots: set[str] = set()

    for child_ax in child.axes:
        match_idx: int | None = None
        child_name = child_ax.attrs.get("name", "").strip()

        # 1. Explicit type="X Axis"/"Y Axis" matches parent axis of same slot.
        if child_ax.explicit_slot:
            for i, p_ax in enumerate(merged.axes):
                if p_ax.slot == child_ax.slot:
                    match_idx = i
                    break
        # 2. Match by axis name before falling back to positional slot (handles swapped order without type).
        if match_idx is None and child_name:
            for i, p_ax in enumerate(merged.axes):
                if p_ax.attrs.get("name", "").strip() == child_name:
                    match_idx = i
                    break
        # 3. Single-axis (2D) table: unnamed child axis without explicit type merges into the sole parent axis.
        if match_idx is None and not child_ax.explicit_slot and len(merged.axes) == 1:
            match_idx = 0
        # 4. Fallback positional slot match.
        if match_idx is None:
            for i, p_ax in enumerate(merged.axes):
                if p_ax.slot == child_ax.slot:
                    match_idx = i
                    break

        if match_idx is not None:
            merged_ax = _merge_axis(merged.axes[match_idx], child_ax)
            merged.axes[match_idx] = merged_ax
        else:
            merged_ax = child_ax.copy()
            merged.axes.append(merged_ax)
        touched_slots.add(merged_ax.slot)

        # Synchronize size overrides between child axis and parent table.
        ax_child_sx = child_ax.attrs.get("sizex")
        ax_child_sy = child_ax.attrs.get("sizey")
        ax_child_data_len = str(len(child_ax.data_values)) if child_ax.data_values else None
        if merged_ax.slot == "x":
            if (ax_child_sx or ax_child_data_len) and not child_set_sx:
                merged.attrs["sizex"] = ax_child_sx or ax_child_data_len or ""
            elif child_set_sx and not ax_child_sx and not ax_child_data_len:
                merged_ax.attrs["sizex"] = child.attrs["sizex"]
        elif merged_ax.slot == "y":
            if (ax_child_sy or ax_child_data_len) and not child_set_sy:
                merged.attrs["sizey"] = ax_child_sy or ax_child_data_len or ""
            elif child_set_sy and not ax_child_sy and not ax_child_data_len:
                merged_ax.attrs["sizey"] = child.attrs["sizey"]

    # Propagate table sizex/sizey overrides to any inherited axis not touched by child.axes.
    if child_set_sx and "x" not in touched_slots:
        for ax in merged.axes:
            if ax.slot == "x" and not ax.is_static:
                ax.attrs["sizex"] = child.attrs["sizex"]
    if child_set_sy and "y" not in touched_slots:
        for ax in merged.axes:
            if ax.slot == "y" and not ax.is_static:
                ax.attrs["sizey"] = child.attrs["sizey"]

    return merged


def _resolve_raw_rom(
    key: str,
    raw_by_key: Mapping[str, _RawRom],
    resolved_cache: dict[str, _RawRom],
    visiting: set[str],
) -> _RawRom:
    cached = resolved_cache.get(key)
    if cached is not None:
        return cached
    if key in visiting:
        raise ValueError(
            f"cyclic <rom base=...> inheritance detected involving {raw_by_key[key].xmlid!r}"
        )
    visiting.add(key)
    raw = raw_by_key[key]
    if not raw.base:
        out = _RawRom(
            xmlid=raw.xmlid,
            base=None,
            romid_fields=dict(raw.romid_fields),
            file_scaling_bases={k: dict(v) for k, v in raw.file_scaling_bases.items()},
            rom_scaling_bases={k: dict(v) for k, v in raw.rom_scaling_bases.items()},
            checksums=list(raw.checksums),
            tables=[t.copy() for t in raw.tables],
            source_path=raw.source_path,
        )
        visiting.remove(key)
        resolved_cache[key] = out
        return out

    base_key = raw.base.strip().upper()
    if base_key not in raw_by_key:
        visiting.remove(key)
        raise ValueError(
            f"ROM {raw.xmlid!r} references unknown base {raw.base!r}"
        )
    parent = _resolve_raw_rom(base_key, raw_by_key, resolved_cache, visiting)

    # Inherit romid metadata except internalidstring (concrete identity is never inherited).
    merged_romid = {
        k: v for k, v in parent.romid_fields.items() if k != "internalidstring"
    }
    merged_romid.update(raw.romid_fields)

    # Precedence: child file <roms><scalingbase> -> parent effective <scalingbase> -> child <rom><scalingbase>.
    merged_file_bases = {k: dict(v) for k, v in raw.file_scaling_bases.items()}
    merged_rom_bases = {k: dict(v) for k, v in parent.effective_scaling_bases.items()}
    merged_rom_bases.update({k: dict(v) for k, v in raw.rom_scaling_bases.items()})

    merged_checksums = list(raw.checksums) if raw.checksums else list(parent.checksums)

    table_order: list[str] = []
    tables_by_name: dict[str, _RawTable] = {}
    for ptbl in parent.tables:
        if ptbl.name not in tables_by_name:
            table_order.append(ptbl.name)
        tables_by_name[ptbl.name] = ptbl.copy()
    for ctbl in raw.tables:
        if ctbl.name in tables_by_name:
            tables_by_name[ctbl.name] = _merge_table(tables_by_name[ctbl.name], ctbl)
        else:
            table_order.append(ctbl.name)
            tables_by_name[ctbl.name] = ctbl.copy()

    out = _RawRom(
        xmlid=raw.xmlid,
        base=raw.base,
        romid_fields=merged_romid,
        file_scaling_bases=merged_file_bases,
        rom_scaling_bases=merged_rom_bases,
        checksums=merged_checksums,
        tables=[tables_by_name[n] for n in table_order],
        source_path=raw.source_path,
    )
    visiting.remove(key)
    resolved_cache[key] = out
    return out


def _materialize_scaling(
    raw_attrs: Mapping[str, str],
    scaling_bases: Mapping[str, Mapping[str, str]],
) -> tuple[ScalingDef, dict[str, str]]:
    """Resolve ``<scaling name="...">`` against ``<scalingbase>`` and return ``(ScalingDef, merged_attrs)``."""
    base_name = raw_attrs.get("name", "").strip()
    merged: dict[str, str] = {}
    if base_name and base_name.lower() in scaling_bases:
        merged.update(scaling_bases[base_name.lower()])
    merged.update({k: v for k, v in raw_attrs.items() if v != ""})

    units = merged.get("units", "raw").strip() or "raw"
    expr = merged.get("expression", "x").strip() or "x"
    to_raw = (merged.get("to_byte") or merged.get("to_raw") or "x").strip() or "x"
    fmt = merged.get("format", "0").strip() or "0"
    fine = _parse_float_opt(merged.get("fineincrement") or merged.get("inc"))
    coarse = _parse_float_opt(merged.get("coarseincrement"))
    _compile_expr(expr)
    _compile_expr(to_raw)
    return (
        ScalingDef(
            units=units,
            expression=expr,
            to_raw=to_raw,
            format=fmt,
            fine=fine,
            coarse=coarse,
            name=base_name,
        ),
        merged,
    )


def _materialize_axis(
    raw_ax: _RawAxis,
    *,
    default_endian: str,
    default_length: int,
    scaling_bases: Mapping[str, Mapping[str, str]],
) -> AxisDef:
    resolved_scalings: list[ScalingDef] = []
    first_scaling_attrs: dict[str, str] = {}
    for idx, sc_raw in enumerate(raw_ax.scalings):
        sc_def, sc_merged = _materialize_scaling(sc_raw, scaling_bases)
        resolved_scalings.append(sc_def)
        if idx == 0:
            first_scaling_attrs = sc_merged

    primary_scaling = resolved_scalings[0] if resolved_scalings else ScalingDef()
    name = raw_ax.attrs.get("name", "").strip() or (
        "X Axis" if raw_ax.slot == "x" else "Y Axis"
    )
    logparam = raw_ax.attrs.get("logparam", "").strip() or None
    channel_key = _KNOWN_LOGPARAM_CHANNELS.get(logparam) if logparam else None

    if raw_ax.is_static:
        static_vals = _parse_static_values(raw_ax.data_values)
        length = (
            len(static_vals)
            if static_vals
            else (
                _parse_int_auto(raw_ax.attrs.get("sizex") or raw_ax.attrs.get("sizey"))
                or default_length
            )
        )
        return AxisDef(
            kind="static",
            name=name,
            address=None,
            storage_type=None,
            endian=default_endian,
            length=length,
            scaling=primary_scaling,
            static_values=static_vals if static_vals else None,
            logparam=logparam,
            channel_key=channel_key,
            description=raw_ax.description,
            scalings=tuple(resolved_scalings),
        )

    addr = _parse_hex_addr(raw_ax.attrs.get("storageaddress"))
    st_raw = raw_ax.attrs.get("storagetype") or first_scaling_attrs.get("storagetype")
    if st_raw:
        storage_type: str | None = normalize_storage_type(st_raw)
    elif addr is not None:
        storage_type = "uint8"
    else:
        storage_type = None
    endian = _parse_endian(
        raw_ax.attrs.get("endian") or first_scaling_attrs.get("endian"),
        default=default_endian,
    )
    length = (
        _parse_int_auto(
            raw_ax.attrs.get("sizex")
            if raw_ax.slot == "x"
            else raw_ax.attrs.get("sizey")
        )
        or _parse_int_auto(raw_ax.attrs.get("sizex") or raw_ax.attrs.get("sizey"))
        or default_length
    )
    return AxisDef(
        kind="rom" if addr is not None else "static",
        name=name,
        address=addr,
        storage_type=storage_type,
        endian=endian,
        length=length,
        scaling=primary_scaling,
        static_values=None,
        logparam=logparam,
        channel_key=channel_key,
        description=raw_ax.description,
        scalings=tuple(resolved_scalings),
    )


def _index_axes_by_slot(axes: Sequence[_RawAxis]) -> dict[str, _RawAxis]:
    by_slot: dict[str, _RawAxis] = {}
    for ax in axes:
        if ax.slot not in by_slot or ax.explicit_slot:
            by_slot[ax.slot] = ax
    return by_slot


def _materialize_table(
    raw: _RawTable,
    *,
    rom_endian: str,
    scaling_bases: Mapping[str, Mapping[str, str]],
    used_ids: dict[str, int],
) -> TableDef | None:
    address = _parse_hex_addr(raw.attrs.get("storageaddress"))
    if address is None:
        return None

    resolved_scalings: list[ScalingDef] = []
    first_scaling_attrs: dict[str, str] = {}
    for idx, sc_raw in enumerate(raw.scalings):
        sc_def, sc_merged = _materialize_scaling(sc_raw, scaling_bases)
        resolved_scalings.append(sc_def)
        if idx == 0:
            first_scaling_attrs = sc_merged
    primary_scaling = resolved_scalings[0] if resolved_scalings else None

    axes_by_slot = _index_axes_by_slot(raw.axes)
    table_type = _normalize_table_type(raw.attrs.get("type"))
    if table_type is None:
        if raw.states:
            table_type = "Switch"
        elif raw.bits:
            table_type = "BitwiseSwitch"
        elif "x" in axes_by_slot and "y" in axes_by_slot:
            table_type = "3D"
        elif axes_by_slot:
            table_type = "2D"
        else:
            table_type = "1D"

    st_raw = raw.attrs.get("storagetype") or first_scaling_attrs.get("storagetype")
    if st_raw:
        storage_type = normalize_storage_type(st_raw)
    elif table_type == "Switch":
        storage_type = "bloblist"
    else:
        storage_type = "uint8"

    endian = _parse_endian(
        raw.attrs.get("endian") or first_scaling_attrs.get("endian"),
        default=rom_endian,
    )

    swap_xy = bool(_parse_bool(raw.attrs.get("swapxy")))
    flip_x = bool(_parse_bool(raw.attrs.get("flipx")))
    flip_y = bool(_parse_bool(raw.attrs.get("flipy")))
    userlevel_raw = _parse_int_auto(raw.attrs.get("userlevel"))
    userlevel = max(1, min(5, userlevel_raw)) if userlevel_raw is not None else 1
    mask_raw = raw.attrs.get("mask") or raw.attrs.get("bit_mask")
    bit_mask = _parse_hex_addr(mask_raw) if mask_raw else None

    states: tuple[SwitchStateDef, ...] | None = None
    if raw.states:
        parsed_states = tuple(
            SwitchStateDef(name=sname, data=_parse_hex_bytes(sdata))
            for sname, sdata in raw.states
        )
        if storage_type == "bloblist" and parsed_states:
            expected_len = len(parsed_states[0].data)
            if expected_len <= 0:
                raise ValueError(
                    f"bloblist switch table {raw.name!r} has empty state data"
                )
            for st in parsed_states[1:]:
                if len(st.data) != expected_len:
                    raise ValueError(
                        f"bloblist switch table {raw.name!r} has inconsistent state lengths "
                        f"({len(st.data)} != {expected_len})"
                    )
        states = parsed_states

    bits: tuple[BitDef, ...] | None = None
    if raw.bits:
        bits = tuple(BitDef(name=bname, position=pos) for bname, pos in raw.bits)

    raw_sx = _parse_int_auto(raw.attrs.get("sizex"))
    raw_sy = _parse_int_auto(raw.attrs.get("sizey"))

    x_axis: AxisDef | None = None
    y_axis: AxisDef | None = None

    if table_type == "3D":
        ax_x_raw = axes_by_slot.get("x")
        ax_y_raw = axes_by_slot.get("y")
        ax_x_len = (
            (len(ax_x_raw.data_values) if ax_x_raw.is_static and ax_x_raw.data_values else None)
            or _parse_int_auto(ax_x_raw.attrs.get("sizex") or ax_x_raw.attrs.get("sizey"))
            if ax_x_raw is not None
            else None
        )
        ax_y_len = (
            (len(ax_y_raw.data_values) if ax_y_raw.is_static and ax_y_raw.data_values else None)
            or _parse_int_auto(ax_y_raw.attrs.get("sizey") or ax_y_raw.attrs.get("sizex"))
            if ax_y_raw is not None
            else None
        )
        size_x = ax_x_len or raw_sx or 0
        size_y = ax_y_len or raw_sy or 0
        if size_x <= 0 or size_y <= 0:
            return None
        if ax_x_raw is not None:
            if _parse_bool(ax_x_raw.attrs.get("flipx")) and not flip_x:
                flip_x = True
            x_axis = _materialize_axis(
                ax_x_raw,
                default_endian=endian,
                default_length=size_x,
                scaling_bases=scaling_bases,
            )
            size_x = x_axis.length
        if ax_y_raw is not None:
            if _parse_bool(ax_y_raw.attrs.get("flipy")) and not flip_y:
                flip_y = True
            y_axis = _materialize_axis(
                ax_y_raw,
                default_endian=endian,
                default_length=size_y,
                scaling_bases=scaling_bases,
            )
            size_y = y_axis.length
        if size_x <= 0 or size_y <= 0:
            return None
    elif table_type == "2D":
        # Standard RomRaider 2D tables may declare their single axis as X Axis OR Y Axis.
        single_ax_raw = axes_by_slot.get("x") or axes_by_slot.get("y")
        ax_len = None
        if single_ax_raw is not None:
            ax_len = (
                (len(single_ax_raw.data_values) if single_ax_raw.is_static and single_ax_raw.data_values else None)
                or _parse_int_auto(
                    single_ax_raw.attrs.get("sizex") or single_ax_raw.attrs.get("sizey")
                )
            )
        dim_len = (
            ax_len
            or (raw_sx if raw_sx and raw_sx > 1 else None)
            or (raw_sy if raw_sy and raw_sy > 1 else None)
            or raw_sx
            or raw_sy
            or 0
        )
        if dim_len <= 0:
            return None
        size_x = dim_len
        size_y = 1
        # Fold 2D Y-flip into X-flip since the 2D table is normalized along cols/x_axis.
        if flip_y:
            flip_x = flip_x ^ flip_y
            flip_y = False
        if single_ax_raw is not None:
            ax_flip = bool(
                _parse_bool(single_ax_raw.attrs.get("flipx"))
                or _parse_bool(single_ax_raw.attrs.get("flipy"))
            )
            if ax_flip and not flip_x:
                flip_x = True
            x_axis = _materialize_axis(
                single_ax_raw,
                default_endian=endian,
                default_length=size_x,
                scaling_bases=scaling_bases,
            )
            size_x = x_axis.length
        if size_x <= 0:
            return None
    elif table_type == "Switch":
        if storage_type == "bloblist" and states:
            size_x = len(states[0].data)
            size_y = 1
        elif raw_sx is not None or raw_sy is not None:
            size_x = raw_sx or 1
            size_y = raw_sy or 1
        elif states:
            elem_w = (
                1
                if storage_type in ("uint8", "int8", "hex", "bloblist")
                else (2 if storage_type in ("uint16", "int16") else 4)
            )
            size_x = max(1, len(states[0].data) // elem_w)
            size_y = 1
        else:
            size_x = 1
            size_y = 1
        if size_x <= 0 or size_y <= 0:
            return None
    else:
        # 1D scalar or BitwiseSwitch always occupies a single element.
        size_x = 1
        size_y = 1

    base_id = f"0x{address:06X}:{raw.name}"
    count = used_ids.get(base_id, 0) + 1
    used_ids[base_id] = count
    table_id = base_id if count == 1 else f"{base_id}#{count}"

    return TableDef(
        id=table_id,
        type=table_type,
        name=raw.name,
        category=_normalize_category(raw.attrs.get("category")),
        description=raw.description,
        address=address,
        storage_type=storage_type,
        endian=endian,
        size_x=size_x,
        size_y=size_y,
        bit_mask=bit_mask,
        scaling=primary_scaling,
        x_axis=x_axis,
        y_axis=y_axis,
        states=states,
        bits=bits,
        swap_xy=swap_xy,
        flip_x=flip_x,
        flip_y=flip_y,
        userlevel=userlevel,
        scalings=tuple(resolved_scalings),
    )


def _materialize_rom(resolved: _RawRom) -> RomDefinition | None:
    rf = resolved.romid_fields
    internal_id_string = rf.get("internalidstring", "").strip()
    internal_id_address = _parse_hex_addr(rf.get("internalidaddress"))
    if not internal_id_string or internal_id_address is None:
        # Abstract base definition (e.g. 32BITBASE); not matchable against a .bin image.
        return None

    rom_endian = _parse_endian(rf.get("endian"), default="big")
    file_size = _parse_filesize(rf.get("filesize"))
    offset = _parse_hex_addr(rf.get("offset")) or 0

    rom_id = RomIdDef(
        xmlid=resolved.xmlid,
        internal_id_address=internal_id_address,
        internal_id_string=internal_id_string,
        ecu_id=rf.get("ecuid", ""),
        case_id=rf.get("caseid", ""),
        make=rf.get("make", ""),
        model=rf.get("model", ""),
        submodel=rf.get("submodel", ""),
        market=rf.get("market", ""),
        transmission=rf.get("transmission", ""),
        memmodel=rf.get("memmodel", ""),
        endian=rom_endian,
        file_size=file_size,
        year=rf.get("year", ""),
        flash_method=rf.get("flashmethod", ""),
        checksum_module=rf.get("checksummodule", ""),
        offset=offset,
    )

    used_ids: dict[str, int] = {}
    eff_bases = resolved.effective_scaling_bases
    tables: list[TableDef] = []
    for raw_tbl in resolved.tables:
        tbl = _materialize_table(
            raw_tbl,
            rom_endian=rom_endian,
            scaling_bases=eff_bases,
            used_ids=used_ids,
        )
        if tbl is not None:
            tables.append(tbl)

    return RomDefinition(
        rom_id=rom_id,
        checksum_layout=None,
        tables=tuple(tables),
        xml_checksums=tuple(resolved.checksums),
        source_path=resolved.source_path,
    )


def parse_romraider_xml(
    xml_text: str,
    *,
    source_path: Path | None = None,
    extra_base_roms: Mapping[str, _RawRom] | None = None,
) -> RomDefinitionPack:
    """Parse a RomRaider ECU XML document string into a ``RomDefinitionPack``."""
    raw_roms = _parse_raw_roms_from_xml_text(xml_text, source_path=source_path)
    if not raw_roms:
        raise ValueError("RomRaider XML contains no <rom> definitions")

    raw_by_key: dict[str, _RawRom] = {}
    if extra_base_roms:
        raw_by_key.update(extra_base_roms)
    order: list[str] = []
    seen_order: set[str] = set()
    for raw in raw_roms:
        key = raw.xmlid.strip().upper()
        raw_by_key[key] = raw
        if key not in seen_order:
            seen_order.add(key)
            order.append(key)

    resolved_cache: dict[str, _RawRom] = {}
    concrete: list[RomDefinition] = []
    for key in order:
        resolved = _resolve_raw_rom(key, raw_by_key, resolved_cache, set())
        rom_def = _materialize_rom(resolved)
        if rom_def is not None:
            concrete.append(rom_def)

    return RomDefinitionPack(
        schema_version=SCHEMA_VERSION,
        source_path=source_path,
        roms=tuple(concrete),
    )


def load_romraider_xml_files(
    paths: Iterable[Path],
    *,
    extra_base_roms: Mapping[str, _RawRom] | None = None,
) -> dict[Path, RomDefinitionPack]:
    """Load multiple RomRaider XML files sharing a cross-file ``<rom base="...">`` pool."""
    raw_by_key: dict[str, _RawRom] = dict(extra_base_roms) if extra_base_roms else {}
    claimed_local: set[str] = set()
    per_file_keys: list[tuple[Path, list[str]]] = []

    for path in paths:
        xml_text = path.read_text(encoding="utf-8", errors="replace")
        raw_roms = _parse_raw_roms_from_xml_text(xml_text, source_path=path)
        keys: list[str] = []
        seen_in_file: set[str] = set()
        for raw in raw_roms:
            key = raw.xmlid.strip().upper()
            # Local files take priority over extra_base_roms; earlier files win on local collisions.
            if key not in claimed_local:
                raw_by_key[key] = raw
                claimed_local.add(key)
            if key not in seen_in_file:
                seen_in_file.add(key)
                keys.append(key)
        per_file_keys.append((path, keys))

    resolved_cache: dict[str, _RawRom] = {}
    results: dict[Path, RomDefinitionPack] = {}
    for path, keys in per_file_keys:
        concrete: list[RomDefinition] = []
        for key in keys:
            resolved = _resolve_raw_rom(key, raw_by_key, resolved_cache, set())
            if resolved.source_path == path:
                rom_def = _materialize_rom(resolved)
                if rom_def is not None:
                    concrete.append(rom_def)
        results[path] = RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=path,
            roms=tuple(concrete),
        )
    return results


def _collect_xml_texts_from_path(path: Path) -> list[tuple[Path, str]]:
    if path.is_dir():
        xml_files = sorted(path.glob("*.xml"))
        if not xml_files:
            raise FileNotFoundError(f"no *.xml files found in {path}")
        return [
            (fp, fp.read_text(encoding="utf-8", errors="replace")) for fp in xml_files
        ]
    if path.suffix.lower() == ".zip":
        entries: list[tuple[Path, str]] = []
        with zipfile.ZipFile(path, "r") as archive:
            members = sorted(
                name
                for name in archive.namelist()
                if name.lower().endswith(".xml") and not _is_ignored_zip_member(name)
            )
            if not members:
                raise ValueError(f"archive {path.name} does not contain any .xml files")
            for member in members:
                text = archive.read(member).decode("utf-8", errors="replace")
                entries.append((path, text))
        return entries
    return [(path, path.read_text(encoding="utf-8", errors="replace"))]


class RomRaiderXmlProvider:
    """``RomFormatProvider`` for standard RomRaider ECU XML files, directories, and ZIPs."""

    format_id: str = "romraider-xml"
    display_name: str = "RomRaider ECU XML"
    extensions: tuple[str, ...] = (".xml", ".zip")

    def can_load(self, path: Path) -> bool:
        if not path.exists():
            return False
        if path.is_dir():
            return any(path.glob("*.xml"))
        suffix = path.suffix.lower()
        if suffix == ".xml":
            return True
        if suffix == ".zip":
            try:
                with zipfile.ZipFile(path, "r") as archive:
                    return any(
                        name.lower().endswith(".xml")
                        and not _is_ignored_zip_member(name)
                        for name in archive.namelist()
                    )
            except (OSError, zipfile.BadZipFile):
                return False
        return False

    def load(
        self,
        path: Path,
        *,
        extra_base_roms: Mapping[str, _RawRom] | None = None,
    ) -> RomDefinitionPack:
        source = Path(path)
        if not source.exists():
            raise FileNotFoundError(f"RomRaider XML not found: {source}")
        entries = _collect_xml_texts_from_path(source)
        raw_by_key: dict[str, _RawRom] = (
            dict(extra_base_roms) if extra_base_roms else {}
        )
        local_keys: list[str] = []
        for entry_path, xml_text in entries:
            for raw in _parse_raw_roms_from_xml_text(xml_text, source_path=entry_path):
                key = raw.xmlid.strip().upper()
                raw_by_key[key] = raw
                local_keys.append(key)

        resolved_cache: dict[str, _RawRom] = {}
        concrete: list[RomDefinition] = []
        seen: set[str] = set()
        for key in local_keys:
            if key in seen:
                continue
            seen.add(key)
            resolved = _resolve_raw_rom(key, raw_by_key, resolved_cache, set())
            rom_def = _materialize_rom(resolved)
            if rom_def is not None:
                concrete.append(rom_def)
        return RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=source,
            roms=tuple(concrete),
        )
