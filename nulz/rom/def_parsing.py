"""JSON dictionary parsers for ROM definitions, tables, axes, checksums, and supersessions."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from nulz.rom.models import (
    SCHEMA_VERSION,
    AxisDef,
    BitDef,
    ChecksumLayoutDef,
    LiveTuningRomMeta,
    LiveTuningTableMeta,
    RomDefinition,
    RomIdDef,
    RomSupersession,
    Runtime32DomainDef,
    StockPrefixDef,
    Sum16DomainDef,
    SwitchStateDef,
    TableDef,
    merge_supersessions,
)
from nulz.rom.scaling import (
    STORAGE_WIDTHS,
    ScalingDef,
    _compile_expr,
    normalize_endian,
    normalize_storage_type,
    parse_hex_bytes,
)

if TYPE_CHECKING:
    from pathlib import Path

MAX_STATIC_AXIS_LENGTH = 65536


def _parse_scaling_dict(raw: Mapping[str, Any] | None) -> ScalingDef | None:
    if raw is None:
        return None
    expr = str(raw.get("expression", "x"))
    raw_to_raw = raw.get("to_raw")
    to_raw_present = raw_to_raw is not None and str(raw_to_raw).strip() != ""
    to_raw = str(raw_to_raw) if to_raw_present else "x"
    fine_raw = raw.get("fine")
    coarse_raw = raw.get("coarse")
    fine = float(fine_raw) if fine_raw is not None else None
    coarse = float(coarse_raw) if coarse_raw is not None else None
    if fine is not None and not math.isfinite(fine):
        fine = None
    if coarse is not None and not math.isfinite(coarse):
        coarse = None
    scaling = ScalingDef(
        units=str(raw.get("units", "raw")),
        expression=expr,
        to_raw=to_raw,
        format=str(raw.get("format", "0")),
        fine=fine,
        coarse=coarse,
        name=str(raw.get("name", "")),
        to_raw_defined=to_raw_present or expr.strip().lower() in ("", "x"),
    )
    # Validate expressions eagerly at load time.
    _compile_expr(scaling.expression)
    _compile_expr(scaling.to_raw)
    return scaling


def _parse_scalings_list(raw_list: object, primary: ScalingDef | None) -> tuple[ScalingDef, ...]:
    items: list[ScalingDef] = []
    if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)):
        for entry in raw_list:
            parsed = _parse_scaling_dict(entry)
            if parsed is not None:
                items.append(parsed)
    if primary is not None:
        if not items:
            items.append(primary)
        elif items[0] != primary:
            items = [primary, *[s for s in items if s != primary]]
    return tuple(items)


def _parse_mirrors(raw: object, primary_address: int | None) -> tuple[int, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"mirrors must be a list of integer addresses, got {type(raw).__name__}")
    seen: list[int] = []
    seen_set: set[int] = set()
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(f"mirror address must be an integer, got {item!r}")
        if item < 0:
            raise ValueError(f"mirror address must be non-negative, got {item!r}")
        if item == primary_address or item in seen_set:
            continue
        seen_set.add(item)
        seen.append(item)
    return tuple(seen)


def _parse_live_tuning_table_meta(
    raw: object,
) -> LiveTuningTableMeta | None:
    if not isinstance(raw, Mapping):
        return None
    mode = str(raw.get("mode", "flash_only")).strip() or "flash_only"
    live_tunable_raw = raw.get("live_tunable")
    live_tunable = bool(live_tunable_raw) if live_tunable_raw is not None else mode != "flash_only"
    axis_mono_raw = raw.get("axis_mono")
    ctx_sel = raw.get("context_selector")
    if ctx_sel is not None and not isinstance(ctx_sel, Mapping):
        raise ValueError("live_tuning.context_selector must be a mapping")
    proto_meta = raw.get("protocol_meta")
    if proto_meta is not None and not isinstance(proto_meta, Mapping):
        raise ValueError("live_tuning.protocol_meta must be a mapping")
    proto_meta_dict = dict(proto_meta or {})
    if "capability" not in proto_meta_dict and raw.get("capability") is not None:
        cap = str(raw["capability"]).strip()
        if cap:
            proto_meta_dict["capability"] = cap
    return LiveTuningTableMeta(
        live_tunable=live_tunable,
        mode=mode,
        axis_mono=str(axis_mono_raw) if axis_mono_raw is not None else None,
        context_selector=dict(ctx_sel or {}),
        protocol_meta=proto_meta_dict,
    )


def _parse_live_tuning_rom_meta(
    raw: object,
) -> LiveTuningRomMeta | None:
    if not isinstance(raw, Mapping):
        return None
    windows_raw = raw.get("allowed_windows") or ()
    windows = tuple((int(pair[0]), int(pair[1])) for pair in windows_raw)
    caps_raw = raw.get("capabilities") or ()
    capabilities = frozenset(str(c).strip() for c in caps_raw if str(c).strip())
    bus_coex = str(raw.get("bus_coexistence", "shared_can_control")).strip() or "shared_can_control"
    safety_raw = raw.get("safety_semantics") or ()
    safety_semantics = tuple(str(s).strip() for s in safety_raw if str(s).strip())
    proto_meta = raw.get("protocol_meta")
    if proto_meta is not None and not isinstance(proto_meta, Mapping):
        raise ValueError("live_tuning.protocol_meta must be a mapping")
    return LiveTuningRomMeta(
        protocol=str(raw.get("protocol", "")).strip(),
        allowed_windows=windows,
        capabilities=capabilities,
        bus_coexistence=bus_coex,
        safety_semantics=safety_semantics,
        protocol_meta=dict(proto_meta or {}),
    )


def _parse_axis_dict(raw: Mapping[str, Any] | None) -> AxisDef | None:
    if raw is None:
        return None
    kind = str(raw["kind"])
    if kind not in ("rom", "static"):
        raise ValueError(f"invalid axis kind: {kind!r}")
    storage_type_raw = raw.get("storage_type")
    storage_type = (
        normalize_storage_type(storage_type_raw) if storage_type_raw is not None else None
    )
    static_raw = raw.get("static_values")
    static_values = tuple(static_raw) if static_raw is not None else None
    if static_values is not None and len(static_values) > MAX_STATIC_AXIS_LENGTH:
        raise ValueError(
            f"static axis values length {len(static_values)} exceeds safety limit "
            f"{MAX_STATIC_AXIS_LENGTH}"
        )
    scaling = _parse_scaling_dict(raw.get("scaling")) or ScalingDef()
    scalings = _parse_scalings_list(raw.get("scalings"), scaling)
    address = int(raw["address"]) if raw.get("address") is not None else None
    if address is not None and address < 0:
        raise ValueError(f"axis address must be non-negative, got {address!r}")
    length = int(raw.get("length", 0))
    if length < 0:
        raise ValueError(f"axis length must be non-negative, got {length!r}")
    if kind == "static" and length > MAX_STATIC_AXIS_LENGTH:
        raise ValueError(
            f"static axis length {length} exceeds safety limit {MAX_STATIC_AXIS_LENGTH}"
        )
    endian = normalize_endian(raw.get("endian"), default="big")
    mirrors = _parse_mirrors(raw.get("mirrors"), address) if kind == "rom" else ()
    raw_sem = raw.get("semantics") or ()
    if isinstance(raw_sem, str):
        semantics = (raw_sem.strip(),) if raw_sem.strip() else ()
    else:
        semantics = tuple(str(s).strip() for s in raw_sem if str(s).strip())
    scale_expr_raw = raw.get("scale_expr")
    scale_expr = (
        str(scale_expr_raw).strip()
        if scale_expr_raw is not None and str(scale_expr_raw).strip()
        else None
    )
    return AxisDef(
        kind=kind,
        name=str(raw.get("name", "Axis")),
        address=address,
        storage_type=storage_type,
        endian=endian,
        length=length,
        scaling=scaling,
        static_values=static_values,
        logparam=raw.get("logparam"),
        channel_key=raw.get("channel_key"),
        semantics=semantics,
        scale_expr=scale_expr,
        mirrors=mirrors,
        description=str(raw.get("description") or ""),
        scalings=scalings,
        flip=bool(raw.get("flip", False)),
        live_tuning=_parse_live_tuning_table_meta(raw.get("live_tuning")),
    )


def _parse_checksum_layout_dict(
    raw: Mapping[str, Any] | None,
) -> ChecksumLayoutDef | None:
    if raw is None:
        return None
    sum16 = tuple(
        Sum16DomainDef(
            key=str(item["key"]),
            field=int(item["field"]),
            start=int(item["start"]),
            end=int(item["end"]),
            exclusions=frozenset(int(x) for x in item.get("exclusions", ())),
        )
        for item in raw.get("sum16", ())
    )
    runtime32 = tuple(
        Runtime32DomainDef(
            key=str(item["key"]),
            xor_field=int(item["xor_field"]),
            sum_field=int(item["sum_field"]),
            start=int(item["start"]),
            end=int(item["end"]),
            exclusions=frozenset(int(x) for x in item.get("exclusions", ())),
        )
        for item in raw.get("runtime32", ())
    )
    prefix_raw = raw.get("build_stock_prefix")
    prefix = (
        StockPrefixDef(
            end=int(prefix_raw["end"]),
            sha256=str(prefix_raw["sha256"]),
            retained_sum16=str(prefix_raw["retained_sum16"]),
        )
        if prefix_raw is not None
        else None
    )
    return ChecksumLayoutDef(
        key=str(raw["key"]),
        rom_size=int(raw["rom_size"]),
        recalculation_order=tuple(str(k) for k in raw.get("recalculation_order", ())),
        sum16_domains=sum16,
        runtime32_domains=runtime32,
        build_stock_prefix=prefix,
    )


def _clamp_userlevel(raw: object) -> int:
    if raw is None or isinstance(raw, bool):
        return 1
    if isinstance(raw, (int, float, str)):
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return 1
        return max(1, min(5, val))
    return 1


def _parse_switch_state_segments(
    table_name: object,
    sname: str,
    segs_raw: object,
) -> SwitchStateDef:
    if isinstance(segs_raw, (str, bytes)) or not isinstance(segs_raw, Sequence) or not segs_raw:
        raise ValueError(
            f"switch table {table_name!r} state {sname!r} segments must be a non-empty list"
        )
    segs: list[tuple[int, bytes]] = []
    covered: list[tuple[int, int]] = []
    for seg in segs_raw:
        if not isinstance(seg, Mapping):
            raise ValueError(
                f"switch table {table_name!r} state {sname!r} segment must be an object"
            )
        seg_addr_raw = seg.get("address")
        if seg_addr_raw is None or isinstance(seg_addr_raw, bool):
            raise ValueError(
                f"switch table {table_name!r} state {sname!r} segment has invalid "
                f"address {seg_addr_raw!r}"
            )
        seg_addr = (
            int(seg_addr_raw.strip(), 0) if isinstance(seg_addr_raw, str) else int(seg_addr_raw)
        )
        if seg_addr < 0:
            raise ValueError(
                f"switch table {table_name!r} state {sname!r} segment address must be "
                f"non-negative, got {seg_addr!r}"
            )
        raw_hex = (
            seg["data_hex"]
            if "data_hex" in seg and seg["data_hex"] is not None
            else seg.get("data")
        )
        if raw_hex is None:
            raise ValueError(f"switch table {table_name!r} state {sname!r} segment missing data")
        seg_bytes = parse_hex_bytes(str(raw_hex), strict_single_token=True)
        if not seg_bytes:
            raise ValueError(f"switch table {table_name!r} state {sname!r} has empty segment data")
        seg_end = seg_addr + len(seg_bytes)
        for prev_start, prev_end in covered:
            if seg_addr < prev_end and prev_start < seg_end:
                raise ValueError(
                    f"switch table {table_name!r} state {sname!r} has overlapping segments "
                    f"[0x{seg_addr:X}, 0x{seg_end:X}) and [0x{prev_start:X}, 0x{prev_end:X})"
                )
        covered.append((seg_addr, seg_end))
        segs.append((seg_addr, seg_bytes))
    return SwitchStateDef(
        name=sname,
        data=b"".join(sb for _sa, sb in segs),
        segments=tuple(segs),
    )


def _validate_switch_states(table_name: object, states: tuple[SwitchStateDef, ...]) -> None:
    if not states:
        return
    has_multi = any(st.is_multi_segment for st in states)
    has_single = any(not st.is_multi_segment for st in states)
    if has_multi and has_single:
        raise ValueError(
            f"switch table {table_name!r} cannot mix single-region and multi-segment states"
        )
    if has_multi:
        expected_layout = tuple((addr, len(sb)) for addr, sb in states[0].segments)
        for st in states[1:]:
            layout = tuple((addr, len(sb)) for addr, sb in st.segments)
            if layout != expected_layout:
                raise ValueError(
                    f"switch table {table_name!r} state {st.name!r} has mismatched "
                    f"segment layout {layout!r} != {expected_layout!r}"
                )
        return
    expected_len = len(states[0].data)
    if expected_len <= 0:
        raise ValueError(f"switch table {table_name!r} has empty state data")
    for st in states[1:]:
        if len(st.data) != expected_len:
            raise ValueError(
                f"switch table {table_name!r} has inconsistent state lengths "
                f"({len(st.data)} != {expected_len})"
            )


def _parse_table_states(
    raw: Mapping[str, Any], table_type: str
) -> tuple[SwitchStateDef, ...] | None:
    states_raw = raw.get("states")
    if states_raw is None:
        return None
    table_name = raw.get("name")
    parsed_states: list[SwitchStateDef] = []
    for item in states_raw:
        sname = str(item["name"])
        segs_raw = item.get("segments")
        if segs_raw is not None:
            if table_type != "Switch":
                raise ValueError(
                    f"table {table_name!r} ({table_type}) cannot define state segments; "
                    f"multi-segment states are only supported on Switch tables"
                )
            parsed_states.append(_parse_switch_state_segments(table_name, sname, segs_raw))
        else:
            raw_hex = (
                item["data_hex"]
                if "data_hex" in item and item["data_hex"] is not None
                else item.get("data", "")
            )
            parsed_states.append(
                SwitchStateDef(
                    name=sname,
                    data=parse_hex_bytes(str(raw_hex), strict_single_token=True),
                )
            )
    states = tuple(parsed_states)
    _validate_switch_states(table_name, states)
    return states


def _parse_table_bits(
    bits_raw: Sequence[Mapping[str, Any]] | None, storage_type: str
) -> tuple[BitDef, ...] | None:
    if bits_raw is None:
        return None
    max_bits = STORAGE_WIDTHS[storage_type] * 8
    parsed: list[BitDef] = []
    for item in bits_raw:
        pos = int(item["position"])
        if not (0 <= pos < max_bits):
            raise ValueError(
                f"bit position {pos} out of range 0..{max_bits - 1} for {storage_type!r}"
            )
        raw_addr = item.get("address")
        bit_addr: int | None = None
        if raw_addr is not None:
            bit_addr = _parse_int_or_hex(raw_addr, "bit.address")
            if bit_addr < 0:
                raise ValueError(f"bit address must be non-negative, got {bit_addr!r}")
        desc = str(item.get("description") or "").strip()
        parsed.append(
            BitDef(name=str(item["name"]), position=pos, address=bit_addr, description=desc)
        )
    return tuple(parsed)


def _parse_table_dict(raw: Mapping[str, Any]) -> TableDef:
    table_type = str(raw["type"])
    if table_type not in ("3D", "2D", "1D", "Switch", "BitwiseSwitch"):
        raise ValueError(f"unsupported table type: {table_type!r}")
    storage_type = normalize_storage_type(raw["storage_type"])
    states = _parse_table_states(raw, table_type)
    bits = _parse_table_bits(raw.get("bits"), storage_type)
    raw_address = raw.get("address")
    if raw_address is None and states is not None and states and states[0].is_multi_segment:
        address = states[0].segments[0][0]
    elif (
        raw_address is None
        and table_type == "BitwiseSwitch"
        and bits is not None
        and bits
        and bits[0].address is not None
        and all(b.address is not None for b in bits)
    ):
        address = bits[0].address
    elif raw_address is None:
        raise TypeError("table address is required")
    else:
        address = int(raw_address)
    if address < 0:
        raise ValueError(f"table address must be non-negative, got {address!r}")
    size_x = int(raw.get("size_x", 1))
    size_y = int(raw.get("size_y", 1))
    if size_x <= 0 or size_y <= 0:
        raise ValueError(f"table dimensions must be positive, got {size_x}x{size_y}")
    if table_type in ("1D", "2D", "BitwiseSwitch") and size_y != 1:
        raise ValueError(
            f"{table_type} table {raw.get('name')!r} must have size_y == 1, got {size_y}"
        )
    endian = normalize_endian(raw.get("endian"), default="big")
    primary_scaling = _parse_scaling_dict(raw.get("scaling"))
    scalings = _parse_scalings_list(raw.get("scalings"), primary_scaling)
    mirrors = _parse_mirrors(raw.get("mirrors"), address)
    if states is not None and any(st.is_multi_segment for st in states) and raw.get("mirrors"):
        raise ValueError(f"multi-segment switch table {raw.get('name')!r} cannot define mirrors")
    if (
        table_type == "BitwiseSwitch"
        and bits is not None
        and any(b.address is not None and b.address != address for b in bits)
        and raw.get("mirrors")
    ):
        raise ValueError(
            f"multi-address bitwise switch table {raw.get('name')!r} cannot define mirrors"
        )
    feature_id = _parse_optional_str_field(raw.get("feature_id"), "table.feature_id") or None
    compare_base_table_id = (
        _parse_optional_str_field(raw.get("compare_base_table_id"), "table.compare_base_table_id")
        or None
    )
    return TableDef(
        id=str(raw["id"]),
        type=table_type,
        name=str(raw["name"]),
        category=str(raw.get("category", "General")),
        description=str(raw.get("description", "")),
        address=address,
        storage_type=storage_type,
        endian=endian,
        size_x=size_x,
        size_y=size_y,
        bit_mask=int(raw["bit_mask"]) if raw.get("bit_mask") is not None else None,
        scaling=primary_scaling,
        x_axis=_parse_axis_dict(raw.get("x_axis")),
        y_axis=_parse_axis_dict(raw.get("y_axis")),
        states=states,
        bits=bits,
        mirrors=mirrors,
        swap_xy=bool(raw.get("swap_xy", False)),
        flip_x=bool(raw.get("flip_x", False)),
        flip_y=bool(raw.get("flip_y", False)),
        userlevel=_clamp_userlevel(raw.get("userlevel")),
        scalings=scalings,
        live_tuning=_parse_live_tuning_table_meta(raw.get("live_tuning")),
        feature_id=feature_id,
        compare_base_table_id=compare_base_table_id,
    )


def _parse_int_or_hex(raw: object, field_name: str, *, default: int = 0) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must be an integer, got {raw!r}")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError(f"{field_name} must be an integer, got {raw!r}")
        try:
            return int(text, 0)
        except ValueError as exc:
            raise ValueError(f"{field_name} must be an integer, got {raw!r}") from exc
    raise ValueError(f"{field_name} must be an integer, got {raw!r}")


def _parse_optional_str_field(raw: object, field_name: str, *, default: str = "") -> str:
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a string or null, got {raw!r}")
    return raw.strip() or default


def _parse_supersession_source_target(
    raw: Mapping[str, object], key_source: str | None
) -> tuple[str, str]:
    raw_source = raw.get("source")
    if key_source is not None:
        if raw_source is not None and (
            not isinstance(raw_source, str)
            or raw_source.strip().upper() != key_source.strip().upper()
        ):
            raise ValueError(
                f"supersession object source {raw_source!r} does not match key {key_source!r}"
            )
        source_val: object = key_source
    else:
        source_val = raw_source
    if not isinstance(source_val, str) or not source_val.strip():
        raise ValueError("supersession entry missing non-empty 'source'")
    target_val = raw.get("target")
    if not isinstance(target_val, str) or not target_val.strip():
        raise ValueError(f"supersession entry {source_val!r} missing non-empty 'target'")
    return source_val, target_val


def _parse_supersession_dict(raw: object, *, key_source: str | None = None) -> RomSupersession:
    if not isinstance(raw, dict):
        raise ValueError(f"supersession entry must be a JSON object, got {type(raw).__name__}")
    source_val, target_val = _parse_supersession_source_target(raw, key_source)

    req_keys_raw = raw.get("required_key32", ())
    if req_keys_raw is None:
        req_keys_raw = ()
    if not isinstance(req_keys_raw, (list, tuple)):
        raise ValueError(
            f"supersession {source_val!r} 'required_key32' must be a list of 32-bit integers"
        )
    required_key32 = tuple(
        _parse_int_or_hex(k, f"supersession[{source_val}].required_key32") for k in req_keys_raw
    )

    hashes_raw = raw.get("allowed_bootloader_sha256", ())
    if hashes_raw is None:
        hashes_raw = ()
    if not isinstance(hashes_raw, (list, tuple)):
        raise ValueError(
            f"supersession {source_val!r} 'allowed_bootloader_sha256' must be a list of "
            "SHA-256 hex strings"
        )
    allowed_hashes = tuple(hashes_raw)

    req_full = raw.get("requires_full_write", True)
    if not isinstance(req_full, bool):
        raise ValueError(
            f"supersession {source_val!r} 'requires_full_write' must be a boolean, got {req_full!r}"
        )

    return RomSupersession(
        source=source_val,
        target=target_val,
        kind=_parse_optional_str_field(
            raw.get("kind"), f"supersession[{source_val}].kind", default="factory-update"
        ),
        mcu=_parse_optional_str_field(raw.get("mcu"), f"supersession[{source_val}].mcu"),
        flash_size=_parse_int_or_hex(
            raw.get("flash_size"), f"supersession[{source_val}].flash_size", default=0
        ),
        splice_offset=_parse_int_or_hex(
            raw.get("splice_offset"), f"supersession[{source_val}].splice_offset", default=0
        ),
        bootloader_hash_start=_parse_int_or_hex(
            raw.get("bootloader_hash_start"),
            f"supersession[{source_val}].bootloader_hash_start",
            default=0,
        ),
        bootloader_hash_end=_parse_int_or_hex(
            raw.get("bootloader_hash_end"),
            f"supersession[{source_val}].bootloader_hash_end",
            default=0,
        ),
        required_key32=required_key32,
        allowed_bootloader_sha256=allowed_hashes,
        requires_full_write=req_full,
        trim_scope=_parse_optional_str_field(
            raw.get("trim_scope"), f"supersession[{source_val}].trim_scope"
        ),
        tcm_pairing_note=_parse_optional_str_field(
            raw.get("tcm_pairing_note"), f"supersession[{source_val}].tcm_pairing_note"
        ),
        evidence=_parse_optional_str_field(
            raw.get("evidence"), f"supersession[{source_val}].evidence"
        ),
        notes=_parse_optional_str_field(raw.get("notes"), f"supersession[{source_val}].notes"),
    )


def _parse_supersessions_section(raw: object) -> dict[str, RomSupersession]:
    if raw is None:
        return {}
    entries: list[RomSupersession] = []
    if isinstance(raw, list):
        entries.extend(_parse_supersession_dict(item) for item in raw)
    elif isinstance(raw, dict):
        for key, item in raw.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(
                    f"supersessions object key must be a non-empty string, got {key!r}"
                )
            entries.append(_parse_supersession_dict(item, key_source=key))
    else:
        raise ValueError(f"'supersessions' must be a list or object, got {type(raw).__name__}")
    merged: dict[str, RomSupersession] = {}
    for entry in entries:
        merged = merge_supersessions(merged, {entry.source: entry})
    return merged


def _parse_rom_definition_raw(
    raw: Mapping[str, Any], *, source_path: Path | None = None
) -> tuple[RomDefinition, str | None]:
    if not isinstance(raw, dict):
        raise ValueError(f"ROM definition entry must be a JSON object, got {type(raw).__name__}")
    rid = raw["rom_id"]
    internal_id_address = int(rid["internal_id_address"])
    if internal_id_address < 0:
        raise ValueError(f"internal_id_address must be non-negative, got {internal_id_address!r}")
    file_size = int(rid["file_size"])
    if file_size < 0:
        raise ValueError(f"file_size must be non-negative, got {file_size!r}")
    rom_id = RomIdDef(
        xmlid=str(rid["xmlid"]),
        internal_id_address=internal_id_address,
        internal_id_string=str(rid.get("internal_id_string", "")),
        ecu_id=str(rid.get("ecu_id", "")),
        case_id=str(rid.get("case_id", "")),
        make=str(rid.get("make", "")),
        model=str(rid.get("model", "")),
        submodel=str(rid.get("submodel", "")),
        market=str(rid.get("market", "")),
        transmission=str(rid.get("transmission", "")),
        memmodel=str(rid.get("memmodel", "")),
        endian=str(rid.get("endian", "big")),
        file_size=file_size,
        year=str(rid.get("year", "")),
        flash_method=str(rid.get("flash_method", "")),
        checksum_module=str(rid.get("checksum_module", "")),
        offset=int(rid.get("offset", 0)),
        internal_id_hex=str(rid.get("internal_id_hex", "")),
    )
    inherits_raw: object = raw.get("inherits_tables_from")
    inherits_from: str | None = None
    if inherits_raw is not None:
        if not isinstance(inherits_raw, str) or not inherits_raw.strip():
            raise ValueError(
                f"ROM {rom_id.xmlid!r} 'inherits_tables_from' must be a non-empty string, "
                f"got {inherits_raw!r}"
            )
        inherits_from = inherits_raw.strip()

    raw_tables: object = raw.get("tables")
    if raw_tables is not None and not isinstance(raw_tables, list):
        raise ValueError(
            f"ROM {rom_id.xmlid!r} 'tables' must be a list, got {type(raw_tables).__name__}"
        )
    if inherits_from is not None and raw_tables is not None and len(raw_tables) > 0:
        raise ValueError(
            f"ROM {rom_id.xmlid!r} cannot specify both 'inherits_tables_from' "
            f"({inherits_from!r}) and non-empty 'tables'"
        )

    checksum_layout = _parse_checksum_layout_dict(raw.get("checksum_layout"))
    tables = tuple(_parse_table_dict(item) for item in (raw_tables or ()))
    live_tuning = _parse_live_tuning_rom_meta(raw.get("live_tuning"))
    return (
        RomDefinition(
            rom_id=rom_id,
            checksum_layout=checksum_layout,
            tables=tables,
            source_path=source_path,
            live_tuning=live_tuning,
            format_id="nulz-json",
        ),
        inherits_from,
    )


def _resolve_inherited_tables(
    raw_entries: Sequence[tuple[RomDefinition, str | None]],
) -> tuple[RomDefinition, ...]:
    """Resolve ``inherits_tables_from`` references across a merged set of ROM definitions."""
    by_xmlid: dict[str, tuple[RomDefinition, str | None]] = {}
    for rom, inherits_from in raw_entries:
        key = rom.rom_id.xmlid.strip().upper()
        if not key:
            raise ValueError("ROM definition entry has empty rom_id.xmlid")
        if key in by_xmlid:
            raise ValueError(f"duplicate ROM xmlid {rom.rom_id.xmlid!r} in definition pack")
        by_xmlid[key] = (rom, inherits_from)

    resolved: list[RomDefinition] = []
    for rom, inherits_from in raw_entries:
        if inherits_from is None:
            resolved.append(rom)
            continue
        self_key = rom.rom_id.xmlid.strip().upper()
        base_key = inherits_from.strip().upper()
        if base_key == self_key:
            raise ValueError(f"ROM {rom.rom_id.xmlid!r} cannot inherit tables from itself")
        base_entry = by_xmlid.get(base_key)
        if base_entry is None:
            raise ValueError(
                f"ROM {rom.rom_id.xmlid!r} inherits tables from unknown base {inherits_from!r}"
            )
        base_rom, base_inherits_from = base_entry
        if base_inherits_from is not None:
            raise ValueError(
                f"ROM {rom.rom_id.xmlid!r} cannot inherit tables from {inherits_from!r}, "
                f"which itself declares 'inherits_tables_from' ({base_inherits_from!r}); "
                f"cycles and multi-hop table inheritance are not allowed"
            )
        resolved.append(replace(rom, tables=base_rom.tables))
    return tuple(resolved)


def parse_rom_definition_dict(
    raw: dict[str, Any], *, source_path: Path | None = None
) -> RomDefinition:
    rom, inherits_from = _parse_rom_definition_raw(raw, source_path=source_path)
    if inherits_from is not None:
        raise ValueError(
            f"ROM {rom.rom_id.xmlid!r} uses 'inherits_tables_from' ({inherits_from!r}) "
            f"and must be parsed via parse_definition_pack_document or load_json_definition_pack"
        )
    return rom


def _parse_pack_document_raw(
    document: Mapping[str, Any], *, source_path: Path | None = None
) -> tuple[list[tuple[RomDefinition, str | None]], dict[str, RomSupersession]]:
    if not isinstance(document, dict):
        raise ValueError("definition pack root must be a JSON object")
    version = document.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(
            f"unsupported definition pack schema_version {version!r}, expected {SCHEMA_VERSION}"
        )
    raw_roms: object = document.get("roms")
    if raw_roms is not None and not isinstance(raw_roms, list):
        raise ValueError("definition pack 'roms' must be an array")
    supersessions = _parse_supersessions_section(document.get("supersessions"))
    if (raw_roms is None or len(raw_roms) == 0) and not supersessions:
        raise ValueError("definition pack must contain a non-empty 'roms' array or 'supersessions'")
    entries = [
        _parse_rom_definition_raw(entry, source_path=source_path) for entry in (raw_roms or ())
    ]
    return entries, supersessions
