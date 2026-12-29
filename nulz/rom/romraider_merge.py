"""Inheritance merging and scaling-base resolution for RomRaider ECU XML definitions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz.rom.romraider_parse import (
    MAX_INHERITANCE_DEPTH,
    _axis_slot,
    _normalize_table_type,
    _parse_signed_hex_int,
    _RawAxis,
    _RawRom,
    _RawTable,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_SCALING_BASE_RESET_KEYS = frozenset(
    {
        "expression",
        "to_byte",
        "storagetype",
        "endian",
        "base",
        "name",
        "units",
        "format",
        "fineincrement",
        "coarseincrement",
        "inc",
    }
)


def _normalize_scaling_attrs(raw_attrs: Mapping[str, str]) -> dict[str, str]:
    """Normalize scaling attribute aliases (toexpr -> expression, to_raw/frexpr -> to_byte)."""
    out = {k: v for k, v in raw_attrs.items() if v != ""}
    if "toexpr" in out:
        if "expression" not in out:
            out["expression"] = out["toexpr"]
        out.pop("toexpr", None)
    for inv_alias in ("to_raw", "frexpr"):
        if inv_alias in out:
            if "to_byte" not in out:
                out["to_byte"] = out[inv_alias]
            out.pop(inv_alias, None)
    return out


def _resolve_scaling_base_chain(
    ref: str,
    scaling_bases: Mapping[str, Mapping[str, str]] | None,
) -> dict[str, str]:
    """Iteratively resolve ``<scalingbase base="...">`` chains with cycle protection."""
    if not ref or scaling_bases is None or not scaling_bases:
        return {}
    chain: list[dict[str, str]] = []
    visited: set[str] = set()
    cur = ref.strip().lower()
    while cur and cur in scaling_bases:
        if cur in visited or len(chain) >= MAX_INHERITANCE_DEPTH:
            break
        visited.add(cur)
        entry = _normalize_scaling_attrs(scaling_bases[cur])
        chain.append(entry)
        nxt = entry.get("base", "").strip().lower()
        if not nxt or nxt == cur:
            break
        cur = nxt
    merged: dict[str, str] = {}
    for entry in reversed(chain):
        prev_expr = merged.get("expression", "").strip()
        new_expr = entry.get("expression", "").strip()
        new_inv = entry.get("to_byte", "").strip()
        if new_expr and new_expr != prev_expr and not new_inv:
            merged.pop("to_byte", None)
        merged.update(entry)
    return merged


def _scaling_merge_key(attrs: Mapping[str, str]) -> str:
    for key in ("base", "name", "units"):
        val = attrs.get(key, "").strip().lower()
        if val:
            return f"{key}:{val}"
    return ""


def _effective_scaling_units(
    attrs: Mapping[str, str],
    scaling_bases: Mapping[str, Mapping[str, str]] | None,
) -> str:
    direct = attrs.get("units", "").strip().lower()
    if direct:
        return direct
    ref = (attrs.get("base") or attrs.get("name") or "").strip()
    if ref and scaling_bases is not None and scaling_bases:
        base_resolved = _resolve_scaling_base_chain(ref, scaling_bases)
        return base_resolved.get("units", "").strip().lower()
    return ""


def _is_placeholder_identity_scaling(
    attrs: Mapping[str, str],
    scaling_bases: Mapping[str, Mapping[str, str]] | None,
) -> bool:
    norm = _normalize_scaling_attrs(attrs)
    ref = (norm.get("base") or norm.get("name") or "").strip()
    resolved = _resolve_scaling_base_chain(ref, scaling_bases) if ref else {}
    resolved.update(norm)
    units = resolved.get("units", "").strip().lower()
    expr = resolved.get("expression", "x").strip().lower()
    return units in ("", "raw", "n/a") and expr in ("", "x")


def _find_matching_scaling_index(
    merged: Sequence[dict[str, str]],
    c_sc: Mapping[str, str],
    child_count: int,
    scaling_bases: Mapping[str, Mapping[str, str]] | None,
) -> tuple[int | None, bool]:
    c_key = _scaling_merge_key(c_sc)
    if c_key:
        for idx, p_sc in enumerate(merged):
            if _scaling_merge_key(p_sc) == c_key:
                return idx, False
    c_units = _effective_scaling_units(c_sc, scaling_bases)
    if c_units:
        for idx, p_sc in enumerate(merged):
            if _effective_scaling_units(p_sc, scaling_bases) == c_units:
                return idx, False
    if len(merged) == 1 and child_count == 1:
        has_expr = any(k in c_sc for k in ("expression", "to_byte", "base", "name"))
        if not has_expr:
            return 0, False
        if _is_placeholder_identity_scaling(merged[0], scaling_bases):
            return 0, True
    return None, False


def _merge_single_scaling(
    p_prev: Mapping[str, str],
    c_sc: Mapping[str, str],
    *,
    is_placeholder_replace: bool,
    scaling_bases: Mapping[str, Mapping[str, str]] | None,
) -> dict[str, str]:
    if is_placeholder_replace:
        return dict(c_sc)
    p_base = (p_prev.get("base") or p_prev.get("name") or "").strip().lower()
    c_base = (c_sc.get("base") or c_sc.get("name") or "").strip().lower()
    if c_base and c_base != p_base and scaling_bases is not None and c_base in scaling_bases:
        updated = {k: v for k, v in p_prev.items() if k not in _SCALING_BASE_RESET_KEYS}
        updated.update(c_sc)
        return updated
    updated = dict(p_prev)
    if "expression" in c_sc and "to_byte" not in c_sc:
        prev_expr = p_prev.get("expression", "").strip()
        if c_sc["expression"].strip() != prev_expr:
            updated.pop("to_byte", None)
    updated.update(c_sc)
    return updated


def _merge_scalings(
    parent_scalings: Sequence[dict[str, str]],
    child_scalings: Sequence[dict[str, str]],
    *,
    scaling_bases: Mapping[str, Mapping[str, str]] | None = None,
) -> list[dict[str, str]]:
    if not child_scalings:
        return [_normalize_scaling_attrs(s) for s in parent_scalings]
    if not parent_scalings:
        return [_normalize_scaling_attrs(s) for s in child_scalings]
    merged = [_normalize_scaling_attrs(s) for s in parent_scalings]
    for c_raw in child_scalings:
        c_sc = _normalize_scaling_attrs(c_raw)
        matched_idx, is_placeholder_replace = _find_matching_scaling_index(
            merged, c_sc, len(child_scalings), scaling_bases
        )
        if matched_idx is not None:
            merged[matched_idx] = _merge_single_scaling(
                merged[matched_idx],
                c_sc,
                is_placeholder_replace=is_placeholder_replace,
                scaling_bases=scaling_bases,
            )
        else:
            merged.append(dict(c_sc))
    return merged


def _merge_bits_by_position(
    parent_bits: Sequence[tuple[str, int]],
    child_bits: Sequence[tuple[str, int]],
) -> list[tuple[str, int]]:
    if not child_bits:
        return list(parent_bits)
    if not parent_bits:
        return list(child_bits)
    merged = list(parent_bits)
    idx_by_pos = {pos: i for i, (_name, pos) in enumerate(merged)}
    for cname, cpos in child_bits:
        if cpos in idx_by_pos:
            merged[idx_by_pos[cpos]] = (cname, cpos)
        else:
            idx_by_pos[cpos] = len(merged)
            merged.append((cname, cpos))
    return merged


def _merge_named_pairs(
    parent_items: Sequence[tuple[str, str]],
    child_items: Sequence[tuple[str, str]],
) -> list[tuple[str, str]]:
    if not child_items:
        return list(parent_items)
    if not parent_items:
        return list(child_items)
    merged = list(parent_items)
    idx_by_name = {name.strip().lower(): i for i, (name, _v) in enumerate(merged)}
    for cname, cval in child_items:
        key = cname.strip().lower()
        if key in idx_by_name:
            merged[idx_by_name[key]] = (cname, cval)
        else:
            idx_by_name[key] = len(merged)
            merged.append((cname, cval))
    return merged


def _merge_axis(
    parent: _RawAxis,
    child: _RawAxis,
    *,
    scaling_bases: Mapping[str, Mapping[str, str]] | None = None,
    child_offset: int | None = None,
) -> _RawAxis:
    merged = parent.copy()
    non_empty_child = {k: v for k, v in child.attrs.items() if v != ""}
    merged.attrs.update(non_empty_child)
    has_child_addr = "storageaddress" in non_empty_child
    if has_child_addr:
        merged.addr_offset = child_offset
    if child.explicit_slot:
        merged.slot = child.slot
        merged.explicit_slot = True
        slot_info = _axis_slot(non_empty_child.get("type"))
        if slot_info is not None:
            merged.is_static = slot_info[1]
    elif has_child_addr:
        merged.is_static = False
    if child.description:
        merged.description = child.description
    if child.scalings:
        merged.scalings = _merge_scalings(
            merged.scalings, child.scalings, scaling_bases=scaling_bases
        )
    if child.data_values:
        merged.data_values = list(child.data_values)
        if not has_child_addr:
            merged.attrs.pop("storageaddress", None)
            merged.addr_offset = None
            merged.is_static = True
    return merged


def _find_axis_by_slot(axes: Sequence[_RawAxis], slot: str) -> int | None:
    return next((i for i, ax in enumerate(axes) if ax.slot == slot), None)


def _match_child_axis_idx(
    merged_axes: Sequence[_RawAxis],
    child_ax: _RawAxis,
    child_axis_count: int,
    *,
    is_2d_table: bool,
) -> int | None:
    if is_2d_table and len(merged_axes) == 1 and child_axis_count == 1:
        return 0
    if child_ax.explicit_slot:
        found = _find_axis_by_slot(merged_axes, child_ax.slot)
        if found is not None:
            return found
    child_name = child_ax.attrs.get("name", "").strip()
    if child_name:
        by_name = next(
            (
                i
                for i, p_ax in enumerate(merged_axes)
                if p_ax.attrs.get("name", "").strip() == child_name
            ),
            None,
        )
        if by_name is not None:
            return by_name
    if not child_ax.explicit_slot and len(merged_axes) == 1:
        return 0
    return _find_axis_by_slot(merged_axes, child_ax.slot)


def _sync_axis_size_override(
    merged: _RawTable,
    merged_ax: _RawAxis,
    child_ax: _RawAxis,
    non_empty_child: Mapping[str, str],
    *,
    is_2d_table: bool,
) -> None:
    ax_child_sx = child_ax.attrs.get("sizex", "").strip() or None
    ax_child_sy = child_ax.attrs.get("sizey", "").strip() or None
    ax_child_data_len = str(len(child_ax.data_values)) if child_ax.data_values else None
    child_set_sx = "sizex" in non_empty_child
    child_set_sy = "sizey" in non_empty_child

    if merged_ax.slot == "x":
        primary_key, other_key = "sizex", "sizey"
        override = ax_child_sx or ax_child_sy or ax_child_data_len
        tbl_override = (
            non_empty_child.get("sizex") or non_empty_child.get("sizey")
            if is_2d_table
            else non_empty_child.get("sizex")
        )
        child_set_primary, child_set_other = child_set_sx, child_set_sy
    elif merged_ax.slot == "y":
        primary_key, other_key = "sizey", "sizex"
        override = ax_child_sy or ax_child_sx or ax_child_data_len
        tbl_override = (
            non_empty_child.get("sizey") or non_empty_child.get("sizex")
            if is_2d_table
            else non_empty_child.get("sizey")
        )
        child_set_primary, child_set_other = child_set_sy, child_set_sx
    else:
        return

    effective_ax_len: str | None = None
    if override is not None:
        merged_ax.attrs[primary_key] = override
        merged_ax.attrs.pop(other_key, None)
        effective_ax_len = override
        if not child_set_primary:
            merged.attrs[primary_key] = override
        if is_2d_table and not child_set_other:
            merged.attrs.pop(other_key, None)
    elif tbl_override is not None:
        merged_ax.attrs[primary_key] = tbl_override
        merged_ax.attrs.pop(other_key, None)
        effective_ax_len = tbl_override.strip()

    if (
        effective_ax_len is not None
        and effective_ax_len
        and merged_ax.is_static
        and not child_ax.data_values
        and merged_ax.data_values
        and str(len(merged_ax.data_values)) != effective_ax_len
    ):
        merged_ax.data_values = []


def _propagate_table_size_to_untouched_axes(
    merged: _RawTable,
    non_empty_child: Mapping[str, str],
    touched_slots: set[str],
    *,
    is_2d_table: bool,
) -> None:
    if is_2d_table and len(merged.axes) == 1:
        sole_ax = merged.axes[0]
        if sole_ax.slot not in touched_slots:
            tbl_override = non_empty_child.get("sizex") or non_empty_child.get("sizey")
            if tbl_override is not None:
                primary, other = ("sizex", "sizey") if sole_ax.slot == "x" else ("sizey", "sizex")
                sole_ax.attrs[primary] = tbl_override
                sole_ax.attrs.pop(other, None)
                if (
                    sole_ax.is_static
                    and sole_ax.data_values
                    and str(len(sole_ax.data_values)) != tbl_override.strip()
                ):
                    sole_ax.data_values = []
        return

    for slot, primary, other in (("x", "sizex", "sizey"), ("y", "sizey", "sizex")):
        tbl_val = non_empty_child.get(primary)
        if tbl_val is None or slot in touched_slots:
            continue
        for ax in merged.axes:
            if ax.slot == slot:
                ax.attrs[primary] = tbl_val
                ax.attrs.pop(other, None)
                if ax.is_static and ax.data_values and str(len(ax.data_values)) != tbl_val.strip():
                    ax.data_values = []


def _raw_table_has_schema(table: _RawTable) -> bool:
    return bool(
        table.scalings
        or table.axes
        or table.states
        or table.bits
        or any(
            table.attrs.get(k, "").strip()
            for k in ("type", "storagetype", "category", "sizex", "sizey")
        )
    )


def _merge_table_states(
    merged: _RawTable,
    child_states: Sequence[tuple[str, str]],
) -> list[tuple[str, str]]:
    if not child_states:
        return merged.states
    if merged.name.strip().lower() == "checksum fix" and _normalize_table_type(
        merged.attrs.get("type")
    ) in (None, "Switch"):
        return list(child_states)
    return _merge_named_pairs(merged.states, child_states)


def _merge_table(
    parent: _RawTable,
    child: _RawTable,
    *,
    scaling_bases: Mapping[str, Mapping[str, str]] | None = None,
    child_offset: int | None = None,
) -> _RawTable:
    merged = parent.copy()
    non_empty_child = {k: v for k, v in child.attrs.items() if v != ""}
    merged.attrs.update(non_empty_child)
    if "storageaddress" in non_empty_child:
        merged.addr_offset = child_offset
    if child.description:
        merged.description = child.description
    if child.scalings:
        merged.scalings = _merge_scalings(
            merged.scalings, child.scalings, scaling_bases=scaling_bases
        )
    merged.states = _merge_table_states(merged, child.states)
    if child.bits:
        merged.bits = _merge_bits_by_position(merged.bits, child.bits)

    touched_slots: set[str] = set()
    is_2d_table = _normalize_table_type(merged.attrs.get("type")) == "2D"

    for child_ax in child.axes:
        match_idx = _match_child_axis_idx(
            merged.axes, child_ax, len(child.axes), is_2d_table=is_2d_table
        )
        if match_idx is not None:
            merged_ax = _merge_axis(
                merged.axes[match_idx],
                child_ax,
                scaling_bases=scaling_bases,
                child_offset=child_offset,
            )
            merged.axes[match_idx] = merged_ax
        else:
            merged_ax = child_ax.copy()
            if merged_ax.attrs.get("storageaddress", "").strip():
                merged_ax.addr_offset = child_offset
            merged.axes.append(merged_ax)
        touched_slots.add(merged_ax.slot)
        _sync_axis_size_override(
            merged, merged_ax, child_ax, non_empty_child, is_2d_table=is_2d_table
        )

    _propagate_table_size_to_untouched_axes(
        merged, non_empty_child, touched_slots, is_2d_table=is_2d_table
    )

    if merged.unmatched_child_stub and _raw_table_has_schema(merged):
        merged.unmatched_child_stub = False

    return merged


class _UnknownBaseRomError(ValueError):
    """Raised when a <rom base="..."> references an undefined base xmlid."""


class _InheritanceSafetyError(ValueError):
    """Raised on cyclic or excessively deep <rom base="..."> inheritance chains."""


def _collect_inheritance_chain(
    key: str,
    raw_by_key: Mapping[str, _RawRom],
    resolved_cache: Mapping[str, _RawRom],
    visiting: set[str],
) -> list[str]:
    chain: list[str] = []
    chain_set: set[str] = set(visiting)
    cur = key
    while cur not in resolved_cache:
        if cur in chain_set:
            raise _InheritanceSafetyError(
                f"cyclic <rom base=...> inheritance detected involving {raw_by_key[cur].xmlid!r}"
            )
        if len(chain) >= MAX_INHERITANCE_DEPTH:
            raise _InheritanceSafetyError(
                f"<rom base=...> inheritance depth exceeds limit ({MAX_INHERITANCE_DEPTH}) "
                f"for {raw_by_key[key].xmlid!r}"
            )
        chain.append(cur)
        chain_set.add(cur)
        raw = raw_by_key[cur]
        if raw.base is None or not raw.base:
            break
        base_key = raw.base.strip().upper()
        if base_key not in raw_by_key:
            raise _UnknownBaseRomError(f"ROM {raw.xmlid!r} references unknown base {raw.base!r}")
        cur = base_key
    return chain


def _build_root_raw_rom(raw: _RawRom) -> _RawRom:
    root_offset = _parse_signed_hex_int(raw.romid_fields.get("offset")) or 0
    root_tables: list[_RawTable] = []
    for table in raw.tables:
        tc = table.copy()
        if tc.addr_offset is None and tc.attrs.get("storageaddress", "").strip():
            tc.addr_offset = root_offset
        for ax in tc.axes:
            if ax.addr_offset is None and ax.attrs.get("storageaddress", "").strip():
                ax.addr_offset = root_offset
        root_tables.append(tc)
    return _RawRom(
        xmlid=raw.xmlid,
        base=None,
        romid_fields=dict(raw.romid_fields),
        file_scaling_bases={k: dict(v) for k, v in raw.file_scaling_bases.items()},
        rom_scaling_bases={k: dict(v) for k, v in raw.rom_scaling_bases.items()},
        checksums=list(raw.checksums),
        tables=root_tables,
        source_path=raw.source_path,
        id_addr_offset=(
            root_offset if raw.romid_fields.get("internalidaddress", "").strip() else None
        ),
        memmodel_endian=raw.memmodel_endian,
    )


def _merge_child_tables(
    parent_tables: Sequence[_RawTable],
    child_tables: Sequence[_RawTable],
    *,
    eff_merge_bases: Mapping[str, Mapping[str, str]],
    child_offset: int,
) -> list[_RawTable]:
    parent_templates = [ptbl.copy() for ptbl in parent_tables]
    out_tables = [ptbl.copy() for ptbl in parent_tables]
    parent_idx_by_name: dict[str, list[int]] = {}
    parent_idx_by_cf: dict[str, list[int]] = {}
    for idx, ptbl in enumerate(parent_templates):
        parent_idx_by_name.setdefault(ptbl.name, []).append(idx)
        parent_idx_by_cf.setdefault(ptbl.name.casefold(), []).append(idx)

    child_seen_counts: dict[tuple[int, ...], int] = {}
    for ctbl in child_tables:
        p_indices = parent_idx_by_name.get(ctbl.name) or parent_idx_by_cf.get(ctbl.name.casefold())
        if p_indices is not None:
            match_key = tuple(p_indices)
            occ = child_seen_counts.get(match_key, 0)
            child_seen_counts[match_key] = occ + 1
            if occ < len(p_indices):
                target_idx = p_indices[occ]
                out_tables[target_idx] = _merge_table(
                    out_tables[target_idx],
                    ctbl,
                    scaling_bases=eff_merge_bases,
                    child_offset=child_offset,
                )
            else:
                out_tables.append(
                    _merge_table(
                        parent_templates[p_indices[-1]],
                        ctbl,
                        scaling_bases=eff_merge_bases,
                        child_offset=child_offset,
                    )
                )
        else:
            clone = ctbl.copy()
            if clone.addr_offset is None and clone.attrs.get("storageaddress", "").strip():
                clone.addr_offset = child_offset
            for ax in clone.axes:
                if ax.addr_offset is None and ax.attrs.get("storageaddress", "").strip():
                    ax.addr_offset = child_offset
            if not _raw_table_has_schema(clone):
                clone.unmatched_child_stub = True
            out_tables.append(clone)
    return out_tables


def _resolve_raw_rom(
    key: str,
    raw_by_key: Mapping[str, _RawRom],
    resolved_cache: dict[str, _RawRom],
    visiting: set[str],
    *,
    extra_scaling_bases: Mapping[str, Mapping[str, str]] | None = None,
) -> _RawRom:
    cached = resolved_cache.get(key)
    if cached is not None:
        return cached

    chain = _collect_inheritance_chain(key, raw_by_key, resolved_cache, visiting)

    for node_key in reversed(chain):
        if node_key in resolved_cache:
            continue
        raw = raw_by_key[node_key]
        if raw.base is None or not raw.base:
            resolved_cache[node_key] = _build_root_raw_rom(raw)
            continue

        parent = resolved_cache[raw.base.strip().upper()]
        same_xmlid = raw.xmlid.strip().upper() == parent.xmlid.strip().upper()
        merged_romid = (
            dict(parent.romid_fields)
            if same_xmlid
            else {
                k: v
                for k, v in parent.romid_fields.items()
                if k not in ("internalidstring", "internalidhex")
            }
        )
        merged_romid.update(raw.romid_fields)
        merged_memmodel_endian = (
            raw.memmodel_endian if raw.memmodel_endian is not None else parent.memmodel_endian
        )
        child_offset = _parse_signed_hex_int(merged_romid.get("offset")) or 0
        id_addr_offset: int | None = (
            child_offset
            if raw.romid_fields.get("internalidaddress", "").strip()
            else parent.id_addr_offset
        )

        merged_file_bases = {k: dict(v) for k, v in parent.file_scaling_bases.items()}
        merged_file_bases.update({k: dict(v) for k, v in raw.file_scaling_bases.items()})
        merged_rom_bases = {k: dict(v) for k, v in parent.rom_scaling_bases.items()}
        merged_rom_bases.update({k: dict(v) for k, v in raw.rom_scaling_bases.items()})
        eff_merge_bases: dict[str, dict[str, str]] = {}
        if extra_scaling_bases is not None:
            eff_merge_bases.update({k: dict(v) for k, v in extra_scaling_bases.items()})
        eff_merge_bases.update(merged_file_bases)
        eff_merge_bases.update(merged_rom_bases)

        merged_checksums = list(raw.checksums) if raw.checksums else list(parent.checksums)
        out_tables = _merge_child_tables(
            parent.tables,
            raw.tables,
            eff_merge_bases=eff_merge_bases,
            child_offset=child_offset,
        )
        resolved_cache[node_key] = _RawRom(
            xmlid=raw.xmlid,
            base=raw.base,
            romid_fields=merged_romid,
            file_scaling_bases=merged_file_bases,
            rom_scaling_bases=merged_rom_bases,
            checksums=merged_checksums,
            tables=out_tables,
            source_path=raw.source_path,
            id_addr_offset=id_addr_offset,
            memmodel_endian=merged_memmodel_endian,
        )

    return resolved_cache[key]
