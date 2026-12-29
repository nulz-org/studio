"""Materialization of resolved RomRaider XML structures into canonical ROM models."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nulz.rom.checksums import (
    SUBARU_32BIT_ENTRY_BYTES,
    SUBARU_32BIT_FILE_SIZES,
    SUBARU_32BIT_TYPES,
)
from nulz.rom.def_parsing import MAX_STATIC_AXIS_LENGTH, _clamp_userlevel
from nulz.rom.models import (
    AxisDef,
    BitDef,
    RomDefinition,
    RomIdDef,
    SwitchStateDef,
    TableDef,
    XmlChecksumDef,
)
from nulz.rom.romraider_merge import _normalize_scaling_attrs, _resolve_scaling_base_chain
from nulz.rom.romraider_parse import (
    _KNOWN_LOGPARAM_CHANNELS,
    _normalize_category,
    _normalize_table_type,
    _parse_bool,
    _parse_endian,
    _parse_explicit_endian,
    _parse_filesize,
    _parse_float_opt,
    _parse_hex_addr,
    _parse_hex_bytes,
    _parse_int_auto,
    _parse_signed_hex_int,
    _parse_static_values,
    _RawAxis,
    _RawRom,
    _RawTable,
)
from nulz.rom.scaling import (
    STORAGE_WIDTHS,
    ScalingDef,
    _compile_expr,
    normalize_storage_type,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


@dataclass(frozen=True)
class _AxisContext:
    default_endian: str
    scaling_bases: Mapping[str, Mapping[str, str]]
    rom_offset: int = 0
    extra_logparam_aliases: Mapping[str, str] | None = None
    memmodel_endian: str | None = None
    romid_endian: str | None = None


def _resolve_element_endian(
    raw_endian: str | None,
    *,
    storage_type: str | None,
    default_endian: str,
    memmodel_endian: str | None,
    romid_endian: str | None,
) -> str:
    """Resolve effective table/axis endianness following RomRaider semantics.

    ``<memmodel endian="...">`` overrides byte order for all tables and axes
    (matching RomRaider's ``TableScaleUnmarshaller`` / ``RomAttributeParser``).
    Otherwise, ``storagetype="float"`` honors ``<romid><endian>`` when declared
    and defaults to ``"big"`` when unspecified (so legacy ``endian="little"``
    float tables remain big-endian), while non-float types honor per-table and
    per-axis ``endian`` attributes with fallback to ``default_endian``.
    """
    if memmodel_endian is not None:
        return memmodel_endian
    if storage_type == "float":
        return romid_endian if romid_endian is not None else "big"
    return _parse_endian(raw_endian, default=default_endian)


def _materialize_scaling(
    raw_attrs: Mapping[str, str],
    scaling_bases: Mapping[str, Mapping[str, str]],
) -> tuple[ScalingDef, dict[str, str]]:
    """Resolve ``<scaling base="..." / name="...">`` against ``<scalingbase>``."""
    norm_raw = _normalize_scaling_attrs(raw_attrs)
    base_ref = (norm_raw.get("base") or norm_raw.get("name") or "").strip()
    merged: dict[str, str] = {}
    if base_ref:
        merged.update(_resolve_scaling_base_chain(base_ref, scaling_bases))
    if (
        "expression" in norm_raw
        and "to_byte" not in norm_raw
        and norm_raw["expression"].strip() != merged.get("expression", "").strip()
    ):
        merged.pop("to_byte", None)
    merged.update(norm_raw)

    units = merged.get("units", "raw").strip() or "raw"
    expr = merged.get("expression", "x").strip() or "x"
    raw_inv = merged.get("to_byte", "").strip()
    to_raw_defined = bool(raw_inv) or expr.lower() in ("", "x")
    to_raw = raw_inv or "x"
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
            name=base_ref,
            to_raw_defined=to_raw_defined,
        ),
        merged,
    )


def _parse_userlevel_safe(raw: str | None) -> int:
    if raw is None or not raw.strip():
        return 1
    text = raw.strip()
    try:
        return _clamp_userlevel(int(text, 10))
    except ValueError:
        try:
            fval = float(text)
            if math.isfinite(fval):
                return _clamp_userlevel(round(fval))
        except ValueError:
            pass
    return 1


def _resolve_axis_channel(
    logparam: str | None, extra_logparam_aliases: Mapping[str, str] | None
) -> str | None:
    if logparam is None or not logparam:
        return None
    if extra_logparam_aliases is not None and logparam in extra_logparam_aliases:
        return extra_logparam_aliases[logparam]
    return _KNOWN_LOGPARAM_CHANNELS.get(logparam)


def _materialize_axis(
    raw_ax: _RawAxis,
    *,
    default_length: int,
    ctx: _AxisContext,
    is_2d: bool = False,
) -> AxisDef:
    resolved_scalings: list[ScalingDef] = []
    first_scaling_attrs: dict[str, str] = {}
    for idx, sc_raw in enumerate(raw_ax.scalings):
        sc_def, sc_merged = _materialize_scaling(sc_raw, ctx.scaling_bases)
        resolved_scalings.append(sc_def)
        if idx == 0:
            first_scaling_attrs = sc_merged

    primary_scaling = resolved_scalings[0] if resolved_scalings else ScalingDef()
    name = raw_ax.attrs.get("name", "").strip() or ("X Axis" if raw_ax.slot == "x" else "Y Axis")
    logparam = raw_ax.attrs.get("logparam", "").strip() or None
    channel_key = _resolve_axis_channel(logparam, ctx.extra_logparam_aliases)
    if is_2d:
        ax_flip = bool(
            _parse_bool(raw_ax.attrs.get("flipx")) or _parse_bool(raw_ax.attrs.get("flipy"))
        )
    else:
        ax_flip = bool(
            _parse_bool(
                raw_ax.attrs.get("flipx") if raw_ax.slot == "x" else raw_ax.attrs.get("flipy")
            )
        )

    if raw_ax.is_static:
        static_vals = _parse_static_values(raw_ax.data_values)
        preferred_dim = (
            raw_ax.attrs.get("sizey") or raw_ax.attrs.get("sizex")
            if raw_ax.slot == "y"
            else raw_ax.attrs.get("sizex") or raw_ax.attrs.get("sizey")
        )
        length = (
            len(static_vals) if static_vals else (_parse_int_auto(preferred_dim) or default_length)
        )
        if length > MAX_STATIC_AXIS_LENGTH:
            raise ValueError(
                f"static axis {name!r} length {length} exceeds safety limit "
                f"{MAX_STATIC_AXIS_LENGTH}"
            )
        return AxisDef(
            kind="static",
            name=name,
            address=None,
            storage_type=None,
            endian=ctx.default_endian,
            length=length,
            scaling=primary_scaling,
            static_values=static_vals or None,
            logparam=logparam,
            channel_key=channel_key,
            description=raw_ax.description,
            scalings=tuple(resolved_scalings),
            flip=ax_flip,
        )

    raw_addr = _parse_hex_addr(raw_ax.attrs.get("storageaddress"))
    eff_offset = raw_ax.addr_offset if raw_ax.addr_offset is not None else ctx.rom_offset
    addr = (raw_addr - eff_offset) if raw_addr is not None else None
    if raw_addr is not None and addr is not None and addr < 0:
        raise ValueError(
            f"axis {name!r} storageaddress 0x{raw_addr:X} minus offset {eff_offset} is negative"
        )
    st_raw = raw_ax.attrs.get("storagetype") or first_scaling_attrs.get("storagetype")
    if st_raw is not None and st_raw:
        storage_type: str | None = normalize_storage_type(st_raw)
    elif addr is not None:
        storage_type = "uint8"
    else:
        storage_type = None
    endian = _resolve_element_endian(
        raw_ax.attrs.get("endian") or first_scaling_attrs.get("endian"),
        storage_type=storage_type,
        default_endian=ctx.default_endian,
        memmodel_endian=ctx.memmodel_endian,
        romid_endian=ctx.romid_endian,
    )
    length = (
        _parse_int_auto(
            raw_ax.attrs.get("sizex") if raw_ax.slot == "x" else raw_ax.attrs.get("sizey")
        )
        or _parse_int_auto(raw_ax.attrs.get("sizex") or raw_ax.attrs.get("sizey"))
        or default_length
    )
    if addr is None and length > MAX_STATIC_AXIS_LENGTH:
        raise ValueError(
            f"static axis {name!r} length {length} exceeds safety limit {MAX_STATIC_AXIS_LENGTH}"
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
        flip=ax_flip,
    )


def _index_axes_by_slot(axes: Sequence[_RawAxis]) -> dict[str, _RawAxis]:
    by_slot: dict[str, _RawAxis] = {}
    for ax in axes:
        if ax.slot not in by_slot or ax.explicit_slot:
            by_slot[ax.slot] = ax
    return by_slot


def _infer_table_type(raw: _RawTable, axes_by_slot: Mapping[str, _RawAxis]) -> str:
    explicit = _normalize_table_type(raw.attrs.get("type"))
    if explicit is not None:
        return explicit
    if raw.states:
        return "Switch"
    if raw.bits:
        return "BitwiseSwitch"
    if "x" in axes_by_slot and "y" in axes_by_slot:
        return "3D"
    if axes_by_slot:
        return "2D"
    return "1D"


def _bitwise_int_storage_type(bw_bytes: int) -> str:
    if bw_bytes == 4:
        return "uint32"
    if bw_bytes == 2:
        return "uint16"
    return "uint8"


def _resolve_table_storage_type(
    raw: _RawTable,
    first_scaling_attrs: Mapping[str, str],
    table_type: str,
    raw_sx: int | None,
    raw_sy: int | None,
) -> str:
    st_raw = raw.attrs.get("storagetype") or first_scaling_attrs.get("storagetype")
    if st_raw is not None and st_raw:
        storage_type = normalize_storage_type(st_raw)
    elif table_type == "Switch":
        storage_type = "bloblist"
    elif table_type == "BitwiseSwitch":
        storage_type = _bitwise_int_storage_type(raw_sy or raw_sx or 1)
    else:
        storage_type = "uint8"

    if table_type == "BitwiseSwitch" and storage_type in ("float", "bloblist"):
        bw_bytes = raw_sy or raw_sx or (4 if storage_type == "float" else 1)
        storage_type = _bitwise_int_storage_type(bw_bytes)
    return storage_type


def _materialize_states(raw: _RawTable) -> tuple[SwitchStateDef, ...] | None:
    if not raw.states:
        return None
    parsed_states = tuple(
        SwitchStateDef(name=sname, data=_parse_hex_bytes(sdata)) for sname, sdata in raw.states
    )
    if parsed_states:
        expected_len = len(parsed_states[0].data)
        if expected_len <= 0:
            raise ValueError(f"switch table {raw.name!r} has empty state data")
        for st in parsed_states[1:]:
            if len(st.data) != expected_len:
                raise ValueError(
                    f"switch table {raw.name!r} has inconsistent state lengths "
                    f"({len(st.data)} != {expected_len})"
                )
    return parsed_states


def _materialize_bits(raw: _RawTable, storage_type: str) -> tuple[BitDef, ...] | None:
    if not raw.bits:
        return None
    max_bits = STORAGE_WIDTHS[storage_type] * 8
    for bname, pos in raw.bits:
        if not (0 <= pos < max_bits):
            raise ValueError(
                f"bit {bname!r} position {pos} out of range 0..{max_bits - 1} "
                f"for {storage_type!r} in {raw.name!r}"
            )
    return tuple(BitDef(name=bname, position=pos) for bname, pos in raw.bits)


def _raw_axis_declared_len(ax_raw: _RawAxis | None, *, prefer_y: bool) -> int | None:
    if ax_raw is None:
        return None
    if ax_raw.is_static and ax_raw.data_values:
        return len(ax_raw.data_values)
    dim_raw = (
        ax_raw.attrs.get("sizey") or ax_raw.attrs.get("sizex")
        if prefer_y
        else ax_raw.attrs.get("sizex") or ax_raw.attrs.get("sizey")
    )
    return _parse_int_auto(dim_raw)


def _materialize_3d_dims(
    axes_by_slot: Mapping[str, _RawAxis],
    raw_sx: int | None,
    raw_sy: int | None,
    ctx: _AxisContext,
) -> tuple[int, int, AxisDef | None, AxisDef | None] | None:
    ax_x_raw = axes_by_slot.get("x")
    ax_y_raw = axes_by_slot.get("y")
    size_x = _raw_axis_declared_len(ax_x_raw, prefer_y=False) or raw_sx or 0
    size_y = _raw_axis_declared_len(ax_y_raw, prefer_y=True) or raw_sy or 0
    if size_x <= 0 or size_y <= 0:
        return None
    x_axis: AxisDef | None = None
    y_axis: AxisDef | None = None
    if ax_x_raw is not None:
        try:
            x_axis = _materialize_axis(ax_x_raw, default_length=size_x, ctx=ctx)
        except ValueError:
            return None
        size_x = x_axis.length
    if ax_y_raw is not None:
        try:
            y_axis = _materialize_axis(ax_y_raw, default_length=size_y, ctx=ctx)
        except ValueError:
            return None
        size_y = y_axis.length
    if size_x <= 0 or size_y <= 0:
        return None
    return size_x, size_y, x_axis, y_axis


def _materialize_2d_dims(
    axes_by_slot: Mapping[str, _RawAxis],
    raw_sx: int | None,
    raw_sy: int | None,
    ctx: _AxisContext,
) -> tuple[int, AxisDef | None] | None:
    single_ax_raw = axes_by_slot.get("x") or axes_by_slot.get("y")
    ax_len = (
        _raw_axis_declared_len(single_ax_raw, prefer_y=(single_ax_raw.slot == "y"))
        if single_ax_raw is not None
        else None
    )
    dim_len = (
        ax_len
        or (raw_sx if raw_sx is not None and raw_sx > 1 else None)
        or (raw_sy if raw_sy is not None and raw_sy > 1 else None)
        or raw_sx
        or raw_sy
        or 0
    )
    if dim_len <= 0:
        return None
    x_axis: AxisDef | None = None
    size_x = dim_len
    if single_ax_raw is not None:
        try:
            x_axis = _materialize_axis(single_ax_raw, default_length=size_x, ctx=ctx, is_2d=True)
        except ValueError:
            return None
        size_x = x_axis.length
    if size_x <= 0:
        return None
    return size_x, x_axis


def _materialize_switch_dims(
    storage_type: str,
    states: tuple[SwitchStateDef, ...] | None,
    raw_sx: int | None,
    raw_sy: int | None,
) -> tuple[str, int, int] | None:
    if states is not None and states:
        state_len = len(states[0].data)
        if storage_type == "bloblist":
            size_x, size_y = state_len, 1
        else:
            elem_w = STORAGE_WIDTHS[storage_type]
            if raw_sx is not None or raw_sy is not None:
                size_x, size_y = raw_sx or 1, raw_sy or 1
                if elem_w * size_x * size_y != state_len:
                    storage_type, size_x, size_y = "bloblist", state_len, 1
            elif state_len % elem_w == 0:
                size_x, size_y = max(1, state_len // elem_w), 1
            else:
                storage_type, size_x, size_y = "bloblist", state_len, 1
    elif raw_sx is not None or raw_sy is not None:
        size_x, size_y = raw_sx or 1, raw_sy or 1
    else:
        size_x, size_y = 1, 1
    if size_x <= 0 or size_y <= 0:
        return None
    return storage_type, size_x, size_y


@dataclass(frozen=True)
class _TableGeometry:
    storage_type: str
    size_x: int
    size_y: int
    x_axis: AxisDef | None
    y_axis: AxisDef | None
    flip_x: bool
    flip_y: bool


def _resolve_table_geometry(
    raw: _RawTable,
    table_type: str,
    storage_type: str,
    states: tuple[SwitchStateDef, ...] | None,
    table_ctx: _AxisContext,
) -> _TableGeometry | None:
    axes_by_slot = _index_axes_by_slot(raw.axes)
    raw_sx = _parse_int_auto(raw.attrs.get("sizex"))
    raw_sy = _parse_int_auto(raw.attrs.get("sizey"))
    flip_x = bool(_parse_bool(raw.attrs.get("flipx")))
    flip_y = bool(_parse_bool(raw.attrs.get("flipy")))
    result: _TableGeometry | None = _TableGeometry(storage_type, 1, 1, None, None, flip_x, flip_y)
    if table_type == "3D":
        dims_3d = _materialize_3d_dims(axes_by_slot, raw_sx, raw_sy, table_ctx)
        result = (
            _TableGeometry(storage_type, *dims_3d, flip_x, flip_y) if dims_3d is not None else None
        )
    elif table_type == "2D":
        dims_2d = _materialize_2d_dims(axes_by_slot, raw_sx, raw_sy, table_ctx)
        if dims_2d is None:
            result = None
        else:
            size_x, x_axis = dims_2d
            result = _TableGeometry(
                storage_type=storage_type,
                size_x=size_x,
                size_y=1,
                x_axis=x_axis,
                y_axis=None,
                flip_x=flip_x or flip_y,
                flip_y=False,
            )
    elif table_type == "Switch":
        dims_sw = _materialize_switch_dims(storage_type, states, raw_sx, raw_sy)
        result = (
            _TableGeometry(dims_sw[0], dims_sw[1], dims_sw[2], None, None, flip_x, flip_y)
            if dims_sw is not None
            else None
        )
    return result


def _materialize_table(
    raw: _RawTable,
    *,
    ctx: _AxisContext,
    used_ids: dict[str, int],
) -> TableDef | None:
    if raw.unmatched_child_stub:
        return None
    raw_address = _parse_hex_addr(raw.attrs.get("storageaddress"))
    if raw_address is None:
        return None
    eff_offset = raw.addr_offset if raw.addr_offset is not None else ctx.rom_offset
    address = raw_address - eff_offset
    if address < 0:
        return None

    resolved_scalings: list[ScalingDef] = []
    first_scaling_attrs: dict[str, str] = {}
    for idx, sc_raw in enumerate(raw.scalings):
        sc_def, sc_merged = _materialize_scaling(sc_raw, ctx.scaling_bases)
        resolved_scalings.append(sc_def)
        if idx == 0:
            first_scaling_attrs = sc_merged

    axes_by_slot = _index_axes_by_slot(raw.axes)
    table_type = _infer_table_type(raw, axes_by_slot)
    raw_sx = _parse_int_auto(raw.attrs.get("sizex"))
    raw_sy = _parse_int_auto(raw.attrs.get("sizey"))
    storage_type = _resolve_table_storage_type(raw, first_scaling_attrs, table_type, raw_sx, raw_sy)
    endian = _resolve_element_endian(
        raw.attrs.get("endian") or first_scaling_attrs.get("endian"),
        storage_type=storage_type,
        default_endian=ctx.default_endian,
        memmodel_endian=ctx.memmodel_endian,
        romid_endian=ctx.romid_endian,
    )
    table_ctx = _AxisContext(
        default_endian=endian,
        scaling_bases=ctx.scaling_bases,
        rom_offset=ctx.rom_offset,
        extra_logparam_aliases=ctx.extra_logparam_aliases,
        memmodel_endian=ctx.memmodel_endian,
        romid_endian=ctx.romid_endian,
    )
    states = _materialize_states(raw)
    bits = _materialize_bits(raw, storage_type)
    geom = _resolve_table_geometry(raw, table_type, storage_type, states, table_ctx)
    if geom is None:
        return None

    mask_raw = raw.attrs.get("mask") or raw.attrs.get("bit_mask")
    bit_mask = (
        _parse_hex_addr(mask_raw)
        if mask_raw is not None and mask_raw and geom.storage_type not in ("float", "bloblist")
        else None
    )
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
        storage_type=geom.storage_type,
        endian=endian,
        size_x=geom.size_x,
        size_y=geom.size_y,
        bit_mask=bit_mask,
        scaling=resolved_scalings[0] if resolved_scalings else None,
        x_axis=geom.x_axis,
        y_axis=geom.y_axis,
        states=states,
        bits=bits,
        swap_xy=bool(_parse_bool(raw.attrs.get("swapxy"))),
        flip_x=geom.flip_x,
        flip_y=geom.flip_y,
        userlevel=_parse_userlevel_safe(raw.attrs.get("userlevel")),
        scalings=tuple(resolved_scalings),
    )


_CHECKSUM_FIX_TABLE_NAME = "checksum fix"


def _is_raw_checksum_fix_switch(raw_tbl: _RawTable) -> bool:
    """Return True for RomRaider's non-editable ``Checksum Fix`` pseudo-switch table."""
    if raw_tbl.name.strip().lower() != _CHECKSUM_FIX_TABLE_NAME:
        return False
    return _infer_table_type(raw_tbl, _index_axes_by_slot(raw_tbl.axes)) == "Switch"


def _is_subaru_32bit_rom(rom_id: RomIdDef) -> bool:
    """Return True when ``rom_id`` identifies a 512 KiB or 1 MiB 32-bit Subaru ROM."""
    if rom_id.file_size not in SUBARU_32BIT_FILE_SIZES:
        return False
    mod = rom_id.checksum_module.strip().lower()
    if mod:
        return mod in SUBARU_32BIT_TYPES
    return (
        rom_id.make.strip().lower() == "subaru"
        or rom_id.flash_method.strip().lower().startswith("subaru")
    )


def _synthesize_raw_subaru_checksum_fix(
    raw_tbl: _RawTable,
    *,
    ctx: _AxisContext,
    rom_id: RomIdDef,
) -> tuple[int, XmlChecksumDef] | None:
    """Derive a ``subarudbw`` descriptor-table spec from a raw ``Checksum Fix`` switch."""
    if raw_tbl.unmatched_child_stub:
        return None
    try:
        raw_address = _parse_hex_addr(raw_tbl.attrs.get("storageaddress"))
        states = _materialize_states(raw_tbl)
    except ValueError:
        return None
    if raw_address is None or states is None or not states:
        return None
    eff_offset = raw_tbl.addr_offset if raw_tbl.addr_offset is not None else ctx.rom_offset
    address = raw_address - eff_offset
    byte_len = len(states[0].data)
    if byte_len <= 0 or byte_len % SUBARU_32BIT_ENTRY_BYTES != 0:
        return None
    if address < 0 or address % 4 != 0 or address + byte_len > rom_id.file_size:
        return None
    count = byte_len // SUBARU_32BIT_ENTRY_BYTES
    return (
        address,
        XmlChecksumDef(
            type="subarudbw",
            extra=(
                ("tableaddr", f"0x{address:X}"),
                ("count", str(count)),
            ),
        ),
    )


def _materialize_rom_tables(
    raw_tables: Sequence[_RawTable],
    *,
    ctx: _AxisContext,
    rom_id: RomIdDef,
    existing_checksums: Sequence[XmlChecksumDef],
) -> tuple[tuple[TableDef, ...], tuple[XmlChecksumDef, ...]]:
    used_ids: dict[str, int] = {}
    tables: list[TableDef] = []
    xml_checksums: list[XmlChecksumDef] = list(existing_checksums)
    synthesize_subaru_cs = not xml_checksums and _is_subaru_32bit_rom(rom_id)
    seen_cs_addrs: set[int] = set()
    for raw_tbl in raw_tables:
        if _is_raw_checksum_fix_switch(raw_tbl):
            if synthesize_subaru_cs:
                synthesized = _synthesize_raw_subaru_checksum_fix(raw_tbl, ctx=ctx, rom_id=rom_id)
                if synthesized is not None and synthesized[0] not in seen_cs_addrs:
                    seen_cs_addrs.add(synthesized[0])
                    xml_checksums.append(synthesized[1])
            continue
        tbl = _materialize_table(raw_tbl, ctx=ctx, used_ids=used_ids)
        if tbl is not None:
            tables.append(tbl)
    return tuple(tables), tuple(xml_checksums)


def _materialize_rom(
    resolved: _RawRom,
    *,
    extra_scaling_bases: Mapping[str, Mapping[str, str]] | None = None,
    extra_logparam_aliases: Mapping[str, str] | None = None,
) -> RomDefinition | None:
    rf = resolved.romid_fields
    internal_id_string = rf.get("internalidstring", "").strip()
    internal_id_hex = rf.get("internalidhex", "").strip()
    raw_id_address = _parse_hex_addr(rf.get("internalidaddress"))
    if (not internal_id_string and not internal_id_hex) or raw_id_address is None:
        return None

    memmodel_endian = _parse_explicit_endian(resolved.memmodel_endian)
    romid_endian = _parse_explicit_endian(rf.get("endian"))
    rom_endian = memmodel_endian or romid_endian or "big"
    file_size = _parse_filesize(rf.get("filesize"))
    offset = _parse_signed_hex_int(rf.get("offset")) or 0
    eff_id_offset = resolved.id_addr_offset if resolved.id_addr_offset is not None else offset
    internal_id_address = raw_id_address - eff_id_offset
    if internal_id_address < 0:
        return None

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
        internal_id_hex=internal_id_hex,
    )

    eff_bases: dict[str, dict[str, str]] = {}
    if extra_scaling_bases is not None:
        eff_bases.update({k: dict(v) for k, v in extra_scaling_bases.items()})
    eff_bases.update(resolved.effective_scaling_bases)
    ctx = _AxisContext(
        default_endian=rom_endian,
        scaling_bases=eff_bases,
        rom_offset=offset,
        extra_logparam_aliases=extra_logparam_aliases,
        memmodel_endian=memmodel_endian,
        romid_endian=romid_endian,
    )
    tables, xml_checksums = _materialize_rom_tables(
        resolved.tables,
        ctx=ctx,
        rom_id=rom_id,
        existing_checksums=resolved.checksums,
    )

    return RomDefinition(
        rom_id=rom_id,
        checksum_layout=None,
        tables=tables,
        xml_checksums=xml_checksums,
        source_path=resolved.source_path,
        format_id="romraider-xml",
    )
