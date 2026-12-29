"""Live Tuning serialization, axis channel_key helpers, and Switch/BitwiseSwitch deltas."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from nulz.mcp.errors import ValidationError
from nulz.rom.codec import match_bitwise_bit_names
from nulz.rom.live_tuning import (
    LiveTuningManagerProtocol,
    find_live_tuning_provider,
    is_live_tuning_status_active,
    safe_live_status,
    safe_table_live_state,
)
from nulz.rom.ops_view import same_rom_bitwise_bytes_differ

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.rom.engine import RomSession
    from nulz.rom.models import AxisDef, LiveTuningTableMeta, TableDef


def _json_safe(value: object) -> object:
    """Convert arbitrary metadata mappings/tuples/sets/bytes into strict JSON-safe values."""
    if value is None or isinstance(value, (bool, int, str)):
        result: object = value
    elif isinstance(value, float):
        result = value if math.isfinite(value) else None
    elif isinstance(value, (bytes, bytearray)):
        result = bytes(value).hex(" ").upper()
    elif isinstance(value, Mapping):
        result = {str(k): _json_safe(v) for k, v in value.items()}
    elif isinstance(value, (list, tuple)):
        result = [_json_safe(v) for v in value]
    elif isinstance(value, (set, frozenset)):
        result = sorted((_json_safe(v) for v in value), key=str)
    else:
        result = str(value)
    return result


def resolve_live_tuning_manager(
    bridge: WorkbenchBridge,
    session: RomSession,
) -> LiveTuningManagerProtocol | None:
    """Return the active LiveTuningManagerProtocol bound to ``session``, or ``None``."""
    getter = getattr(bridge, "live_tuning_manager", None)
    if not callable(getter):
        return None
    mgr = getter()
    if mgr is None or getattr(mgr, "session", None) is not session:
        return None
    return cast("LiveTuningManagerProtocol", mgr)


def has_live_tuning_provider(bridge: WorkbenchBridge, session: RomSession) -> bool:
    """Return True when a registered plugin provides a live-tuning backend for ``session``."""
    ctrl = bridge.controller()
    host = getattr(ctrl, "plugin_host", None)
    return find_live_tuning_provider(host, session) is not None


def _extract_capability(meta: LiveTuningTableMeta | None) -> str | None:
    if meta is None:
        return None
    raw = meta.protocol_meta.get("capability")
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def axis_channel_key(ax: AxisDef | None) -> str | None:
    """Return normalized ``channel_key`` for an axis definition, or ``None``."""
    if ax is None or not isinstance(ax.channel_key, str):
        return None
    cleaned = ax.channel_key.strip()
    return cleaned or None


def serialize_list_axis(
    session: RomSession,
    tbl: TableDef,
    axis: Literal["x", "y"],
) -> dict[str, Any] | None:
    """Return compact axis summary including ``channel_key`` for ``list_rom_tables``."""
    ax = tbl.x_axis if axis == "x" else tbl.y_axis
    if ax is None:
        return None
    return {
        "name": ax.name,
        "unit": session.active_axis_scaling(tbl.id, axis).units,
        "channel_key": axis_channel_key(ax),
    }


def serialize_axis_live_tuning(ax: AxisDef | None) -> dict[str, Any] | None:
    """Serialize per-axis live-tuning metadata for ``read_rom_table``."""
    if ax is None:
        return None
    meta = ax.live_tuning
    return {
        "live_tunable": bool(meta.is_live_tunable) if meta is not None else False,
        "mode": meta.mode if meta is not None else "flash_only",
        "capability": _extract_capability(meta),
        "axis_mono": meta.axis_mono if meta is not None else None,
        "context_selector": _json_safe(meta.context_selector) if meta is not None else {},
    }


def serialize_table_live_tuning(
    tbl: TableDef,
    *,
    mgr: LiveTuningManagerProtocol | None,
    session: RomSession | None,
    include_protocol_meta: bool = False,
) -> dict[str, Any]:
    """Serialize per-table live-tuning capability metadata and runtime sync state."""
    meta = tbl.live_tuning
    sync_state = safe_table_live_state(mgr, session, tbl)
    doc: dict[str, Any] = {
        "live_tunable": bool(meta.is_live_tunable) if meta is not None else False,
        "mode": meta.mode if meta is not None else "flash_only",
        "capability": _extract_capability(meta),
        "context_selector": _json_safe(meta.context_selector) if meta is not None else {},
        "sync_state": sync_state.value,
    }
    if include_protocol_meta:
        doc["protocol_meta"] = _json_safe(meta.protocol_meta) if meta is not None else {}
    return doc


def serialize_runtime_live_tuning(
    bridge: WorkbenchBridge,
    session: RomSession,
    *,
    mgr: LiveTuningManagerProtocol | None = None,
    include_rom_meta: bool = False,
) -> dict[str, Any]:
    """Serialize active Live Edit runtime state and optional ROM-level live-tuning metadata."""
    active_mgr = (
        mgr
        if (mgr is not None and getattr(mgr, "session", None) is session)
        else resolve_live_tuning_manager(bridge, session)
    )
    status = safe_live_status(active_mgr)
    armed = bool(active_mgr is not None and (getattr(active_mgr, "armed", False) or status.armed))
    active = bool(active_mgr is not None and (armed or is_live_tuning_status_active(status)))
    rom_lt = session.definition.live_tuning
    provider_available = active_mgr is not None or has_live_tuning_provider(bridge, session)
    doc: dict[str, Any] = {
        "supported": rom_lt is not None,
        "provider_available": provider_available,
        "armed": armed,
        "active": active,
        "connected": bool(status.connected),
        "locked_keep_ram": bool(status.locked_keep_ram),
        "ram_diverged": bool(status.ram_diverged),
        "fingerprint_hex": status.fingerprint_hex,
        "last_error": status.last_error,
        "active_allocation_count": status.active_allocation_count,
        "resources": [
            {
                "label": r.label,
                "used": r.used,
                "total": r.total,
                "unit": r.unit,
                "pct": r.pct,
            }
            for r in status.resources
        ],
        "allocations": [
            {
                "item_id": a.item_id,
                "table_name": a.table_name,
                "rom_addr": f"0x{a.rom_addr:X}",
                "length": a.length,
                "state": a.state,
                "detail": a.detail,
                "protocol_meta": _json_safe(a.protocol_meta),
            }
            for a in status.allocations
        ],
    }
    if include_rom_meta:
        doc["protocol"] = rom_lt.protocol if rom_lt is not None and rom_lt.protocol else None
        doc["capabilities"] = sorted(rom_lt.capabilities) if rom_lt is not None else []
        doc["bus_coexistence"] = rom_lt.bus_coexistence if rom_lt is not None else None
        doc["safety_semantics"] = list(rom_lt.safety_semantics) if rom_lt is not None else []
        doc["allowed_windows"] = (
            [{"start": f"0x{s:X}", "end": f"0x{e:X}"} for s, e in rom_lt.allowed_windows]
            if rom_lt is not None
            else []
        )
        doc["protocol_meta"] = _json_safe(rom_lt.protocol_meta) if rom_lt is not None else {}
        doc["live_tunable_tables"] = sum(
            1
            for tbl in session.definition.tables
            if tbl.live_tuning is not None and tbl.live_tuning.is_live_tunable
        )
    return doc


def _same_rom_switch_mirror_diff(
    session: RomSession,
    base_buf: bytes | None,
    tbl: TableDef,
) -> bool:
    if base_buf is None or tbl.is_multi_segment_switch or not tbl.mirrors:
        return False
    byte_len = tbl.byte_length
    cur_len = len(session.working)
    base_len = len(base_buf)
    return any(
        addr >= 0
        and addr + byte_len <= cur_len
        and addr + byte_len <= base_len
        and session.working[addr : addr + byte_len] != base_buf[addr : addr + byte_len]
        for addr in tbl.mirrors
    )


def _switch_cross_rom_differs(
    cur_state: str | None,
    cur_raw: bytes,
    base_state: str | None,
    base_raw: bytes,
) -> bool:
    if cur_state is not None and base_state is not None:
        return cur_state.casefold() != base_state.casefold()
    if (cur_state is None) != (base_state is None):
        return True
    return cur_raw != base_raw


@dataclass(frozen=True)
class _DeltaContext:
    session: RomSession
    tbl: TableDef
    mode: Literal["delta_stock", "delta_compare"]
    against: Literal["stock", "compare"]
    bridge: WorkbenchBridge
    cmp_pair: tuple[RomSession, TableDef] | None = None


def _build_non_numeric_delta_envelope(
    ctx: _DeltaContext,
    cur_raw: bytes,
    *,
    cmp_rom_id: str | None,
) -> dict[str, Any]:
    session = ctx.session
    tbl = ctx.tbl
    lt_mgr = resolve_live_tuning_manager(ctx.bridge, session)
    mod_cells = sorted([r, c] for r, c in session.modified_cells(tbl.id))
    out: dict[str, Any] = {
        "rom_id": session.definition.rom_id.xmlid,
        "revision": session.revision,
        "table": {
            "id": tbl.id,
            "name": tbl.name,
            "category": tbl.category,
            "type": tbl.type,
            "address": f"0x{tbl.address:X}",
            "mirrors": [f"0x{a:X}" for a in tbl.mirrors],
            "mirror_mismatches": [
                m.describe() for m in session.check_mirror_parity(table_id=tbl.id)
            ],
            "rows": 1,
            "cols": len(cur_raw),
            "unit": "",
            "description": tbl.description,
            "live_tuning": serialize_table_live_tuning(
                tbl, mgr=lt_mgr, session=session, include_protocol_meta=True
            ),
        },
        "live_tuning": serialize_runtime_live_tuning(ctx.bridge, session, mgr=lt_mgr),
        "mode": ctx.mode,
        "row_slice": [0, 1],
        "col_slice": [0, len(cur_raw)],
        "x_axis": {
            "name": None,
            "unit": "",
            "channel_key": None,
            "description": "",
            "mirrors": [],
            "live_tuning": None,
            "values": [],
        },
        "y_axis": {
            "name": None,
            "unit": "",
            "channel_key": None,
            "description": "",
            "mirrors": [],
            "live_tuning": None,
            "values": [],
        },
        "raw_hex": cur_raw.hex(" ").upper(),
        "values": [[int(b) for b in cur_raw]],
        "modified_cells": mod_cells,
    }
    if cmp_rom_id is not None:
        out["compare_rom_id"] = cmp_rom_id
    return out


def _read_switch_delta(ctx: _DeltaContext) -> dict[str, Any]:
    session = ctx.session
    tbl = ctx.tbl
    cur_state, cur_raw = session.read_switch_state(tbl.id, source="current")
    cmp_rom_id: str | None = None
    if ctx.cmp_pair is not None:
        cmp_sess, cmp_tbl = ctx.cmp_pair
        cmp_rom_id = cmp_sess.definition.rom_id.xmlid
        base_state, base_raw = cmp_sess.read_switch_state(cmp_tbl.id, source="current")
        mirror_diff = False
        changed = _switch_cross_rom_differs(cur_state, cur_raw, base_state, base_raw)
    else:
        base_state, base_raw = session.read_switch_state(tbl.id, source=ctx.against)
        base_buf = session.stock_bytes if ctx.against == "stock" else session.compare_bytes
        mirror_diff = (cur_raw == base_raw) and _same_rom_switch_mirror_diff(session, base_buf, tbl)
        changed = (cur_raw != base_raw) or mirror_diff

    out = _build_non_numeric_delta_envelope(ctx, cur_raw, cmp_rom_id=cmp_rom_id)
    base_hex = base_raw.hex(" ").upper()
    delta_doc: dict[str, Any] = {
        "against": ctx.against,
        "changed": changed,
        "from_state": base_state,
        "to_state": cur_state,
        "from_raw_hex": base_hex,
        "to_raw_hex": out["raw_hex"],
    }
    if mirror_diff:
        delta_doc["mirror_diff"] = True
    out["state"] = cur_state
    out["baseline_state"] = base_state
    out["baseline_raw_hex"] = base_hex
    out["changed"] = changed
    out["available_states"] = [st.name for st in (tbl.states or ())]
    out["delta"] = delta_doc
    return out


def _collect_bitwise_changed_entries(
    tbl: TableDef,
    cur_bits: dict[str, bool],
    base_bits: dict[str, bool],
    matched: dict[str, str],
) -> list[dict[str, Any]]:
    bit_defs = {b.name: b for b in (tbl.bits or ())}
    changed_bits: list[dict[str, Any]] = []
    for name, cur_val in cur_bits.items():
        if name not in base_bits:
            continue
        base_val = base_bits[name]
        if cur_val == base_val:
            continue
        bdef = bit_defs.get(name)
        entry: dict[str, Any] = {
            "name": name,
            "from": base_val,
            "to": cur_val,
            "transition": f"{'ON' if base_val else 'OFF'} -> {'ON' if cur_val else 'OFF'}",
        }
        if bdef is not None:
            entry["position"] = bdef.position
            if bdef.address is not None:
                entry["address"] = f"0x{bdef.address:06X}"
            if bdef.description:
                entry["description"] = bdef.description
        cmp_name = matched.get(name)
        if cmp_name is not None and cmp_name != name:
            entry["compare_name"] = cmp_name
        changed_bits.append(entry)
    return changed_bits


def _read_bitwise_delta(
    ctx: _DeltaContext,
    *,
    serialize_available_bits: Callable[[TableDef], list[dict[str, Any]]],
) -> dict[str, Any]:
    session = ctx.session
    tbl = ctx.tbl
    cur_bits = session.read_bitwise_state(tbl.id, source="current")
    cur_raw = session.read_table_raw_bytes(tbl.id, source="current")
    cmp_rom_id: str | None = None
    unmatched_bits: list[str] = []
    if ctx.cmp_pair is not None:
        cmp_sess, cmp_tbl = ctx.cmp_pair
        cmp_rom_id = cmp_sess.definition.rom_id.xmlid
        cmp_bits_raw = cmp_sess.read_bitwise_state(cmp_tbl.id, source="current")
        base_raw = cmp_sess.read_table_raw_bytes(cmp_tbl.id, source="current")
        matched = match_bitwise_bit_names(cur_bits, cmp_bits_raw)
        base_bits = {name: cmp_bits_raw[matched[name]] for name in cur_bits if name in matched}
        unmatched_bits = [name for name in cur_bits if name not in matched]
        mirror_diff = False
    else:
        base_bits = session.read_bitwise_state(tbl.id, source=ctx.against)
        base_raw = session.read_table_raw_bytes(tbl.id, source=ctx.against)
        matched = {name: name for name in cur_bits}
        base_buf = session.stock_bytes if ctx.against == "stock" else session.compare_bytes
        mirror_diff = base_buf is not None and same_rom_bitwise_bytes_differ(session, base_buf, tbl)

    changed_bits = _collect_bitwise_changed_entries(tbl, cur_bits, base_bits, matched)
    if changed_bits:
        mirror_diff = False
    changed = bool(changed_bits) or mirror_diff or (not cur_bits and cur_raw != base_raw)

    out = _build_non_numeric_delta_envelope(ctx, cur_raw, cmp_rom_id=cmp_rom_id)
    delta_doc: dict[str, Any] = {
        "against": ctx.against,
        "changed": changed,
        "changed_count": len(changed_bits),
        "compared_bits": len(base_bits),
        "total_bits": len(cur_bits),
        "changed_bits": changed_bits,
    }
    if unmatched_bits:
        delta_doc["unmatched_bits"] = unmatched_bits
    if mirror_diff:
        delta_doc["mirror_diff"] = True
    out["bits"] = cur_bits
    out["baseline_bits"] = base_bits
    out["changed_bits"] = changed_bits
    out["baseline_raw_hex"] = base_raw.hex(" ").upper()
    out["changed"] = changed
    out["available_bits"] = serialize_available_bits(tbl)
    out["delta"] = delta_doc
    return out


def read_non_numeric_delta(  # noqa: PLR0913
    session: RomSession,
    tbl: TableDef,
    table_id: str,
    mode: Literal["delta_stock", "delta_compare"],
    *,
    bridge: WorkbenchBridge,
    resolve_compare_table: Callable[[RomSession, TableDef, str], tuple[RomSession, TableDef]],
    serialize_available_bits: Callable[[TableDef], list[dict[str, Any]]],
) -> dict[str, Any]:
    """Return structured state or per-bit delta for Switch and BitwiseSwitch tables."""
    if not (tbl.is_switch or tbl.is_bitwise):
        raise ValidationError(
            f"mode {mode!r} is only supported on numeric, Switch, and BitwiseSwitch tables "
            f"(not {tbl.type}/{tbl.storage_type})"
        )
    against: Literal["stock", "compare"] = "stock" if mode == "delta_stock" else "compare"
    try:
        cmp_pair: tuple[RomSession, TableDef] | None = None
        if against == "compare" and session.compare_session is not None:
            cmp_pair = resolve_compare_table(session, tbl, table_id)
        ctx = _DeltaContext(
            session=session,
            tbl=tbl,
            mode=mode,
            against=against,
            bridge=bridge,
            cmp_pair=cmp_pair,
        )
        if tbl.is_switch:
            return _read_switch_delta(ctx)
        return _read_bitwise_delta(ctx, serialize_available_bits=serialize_available_bits)
    except (IndexError, ValueError) as exc:
        raise ValidationError(str(exc)) from exc
