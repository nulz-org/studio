"""Cross-ROM table copy helpers shared by ``RomSessionManager``."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from nulz.rom.codec import (
    match_bitwise_bit_names,
    match_compatible_scaling,
    match_table_in_definition,
)
from nulz.rom.engine import RomSession

if TYPE_CHECKING:
    from nulz.rom.models import TableDef


@dataclass(frozen=True)
class CrossRomCopyResult:
    """Summary of copying one calibration table between two open ROM sessions."""

    source_rom_id: str
    target_rom_id: str
    source_table_id: str
    target_table_id: str
    table_name: str
    cells_copied: int
    axes_copied: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    via_base_fallback: bool = False


def _copy_switch_table(
    source_session: RomSession,
    src_tbl: TableDef,
    target_session: RomSession,
    dst_tbl: TableDef,
) -> CrossRomCopyResult:
    src_rid = source_session.definition.rom_id.xmlid
    dst_rid = target_session.definition.rom_id.xmlid
    if not (src_tbl.is_switch and dst_tbl.is_switch):
        raise ValueError(
            f"Cannot copy between incompatible table types {src_tbl.type!r} and {dst_tbl.type!r}"
        )
    src_name, src_raw = source_session.read_switch_state(src_tbl.id)
    chosen_state: str | None = None
    dst_states = dst_tbl.states or ()
    if src_name is not None:
        chosen_state = next(
            (st.name for st in dst_states if st.name.casefold() == src_name.casefold()),
            None,
        )
    if chosen_state is None:
        for st in dst_states:
            st_bytes = (
                b"".join(seg_data for _a, seg_data in st.segments)
                if st.is_multi_segment
                else st.data
            )
            if st_bytes == src_raw:
                chosen_state = st.name
                break
    if chosen_state is None:
        raise ValueError(
            f"Source switch state {src_name or src_raw.hex()!r} has no matching state in "
            f"{dst_rid}:{dst_tbl.name}"
        )
    cells_copied = 1 if target_session.write_switch_state(dst_tbl.id, chosen_state) else 0
    return CrossRomCopyResult(
        source_rom_id=src_rid,
        target_rom_id=dst_rid,
        source_table_id=src_tbl.id,
        target_table_id=dst_tbl.id,
        table_name=dst_tbl.name,
        cells_copied=cells_copied,
    )


def _copy_bitwise_table(
    source_session: RomSession,
    src_tbl: TableDef,
    target_session: RomSession,
    dst_tbl: TableDef,
) -> CrossRomCopyResult:
    src_rid = source_session.definition.rom_id.xmlid
    dst_rid = target_session.definition.rom_id.xmlid
    if not (src_tbl.is_bitwise and dst_tbl.is_bitwise):
        raise ValueError(
            f"Cannot copy between incompatible table types {src_tbl.type!r} and {dst_tbl.type!r}"
        )
    src_bits = source_session.read_bitwise_state(src_tbl.id)
    dst_names = [b.name for b in (dst_tbl.bits or ())]
    matched = match_bitwise_bit_names(src_bits, dst_names)
    bit_updates: dict[str, bool] = {}
    warnings: list[str] = []
    for bname, enabled in src_bits.items():
        dst_name = matched.get(bname)
        if dst_name is None:
            warnings.append(f"Skipped unmatched bit {bname!r}")
            continue
        bit_updates[dst_name] = enabled
    cells_copied = (
        target_session.write_bitwise_bits(
            dst_tbl.id, bit_updates, label=f"Copy {src_tbl.name} from {src_rid}"
        )
        if bit_updates
        else 0
    )
    return CrossRomCopyResult(
        source_rom_id=src_rid,
        target_rom_id=dst_rid,
        source_table_id=src_tbl.id,
        target_table_id=dst_tbl.id,
        table_name=dst_tbl.name,
        cells_copied=cells_copied,
        warnings=tuple(warnings),
    )


def _collect_axis_copy_updates(
    source_session: RomSession,
    src_tbl: TableDef,
    target_session: RomSession,
    dst_tbl: TableDef,
    warnings: list[str],
) -> dict[Literal["x", "y"], dict[int, float]]:
    axis_updates: dict[Literal["x", "y"], dict[int, float]] = {}
    axis_pairs: tuple[tuple[Literal["x", "y"], object, object], ...] = (
        ("x", src_tbl.x_axis, dst_tbl.x_axis),
        ("y", src_tbl.y_axis, dst_tbl.y_axis),
    )
    for axis_name, _s, _d in axis_pairs:
        src_ax = src_tbl.x_axis if axis_name == "x" else src_tbl.y_axis
        dst_ax = dst_tbl.x_axis if axis_name == "x" else dst_tbl.y_axis
        if src_ax is None or dst_ax is None or not dst_ax.is_editable:
            continue
        dst_ax_sc = target_session.active_axis_scaling(dst_tbl.id, axis_name)
        if not dst_ax_sc.is_writable:
            continue
        if src_ax.kind == "static":
            src_ax_sc = src_ax.scaling
            src_ax_avail = (src_ax.scaling,)
        else:
            src_ax_sc = source_session.active_axis_scaling(src_tbl.id, axis_name)
            src_ax_avail = src_ax.available_scalings
        compat_ax_sc = match_compatible_scaling(src_ax_avail, src_ax_sc, dst_ax_sc)
        if compat_ax_sc is None:
            warnings.append(
                f"Skipped {axis_name.upper()} axis copy: unit mismatch "
                f"({src_ax_sc.units or 'raw'} vs {dst_ax_sc.units or 'raw'})"
            )
            continue
        try:
            src_vals = source_session.read_axis_values(src_tbl.id, axis_name, scaling=compat_ax_sc)
        except (IndexError, ValueError):
            continue
        ax_len = min(len(src_vals), dst_ax.length)
        ax_map = {
            idx: float(src_vals[idx])
            for idx in range(ax_len)
            if isinstance(src_vals[idx], (int, float)) and math.isfinite(float(src_vals[idx]))
        }
        if ax_map:
            axis_updates[axis_name] = ax_map
    return axis_updates


def _snapshot_cell_bytes(
    target_session: RomSession,
    dst_tbl: TableDef,
    coords: dict[tuple[int, int], float],
) -> dict[tuple[int, int], tuple[bytes, ...]]:
    w = dst_tbl.element_width
    buf = target_session.working
    buf_len = len(buf)
    snaps_by_coord: dict[tuple[int, int], tuple[bytes, ...]] = {}
    for r, c in coords:
        snaps_by_coord[(r, c)] = tuple(
            bytes(buf[off : off + w])
            for base_addr in dst_tbl.all_addresses
            for off in (base_addr + dst_tbl.storage_index(r, c) * w,)
            if off >= 0 and off + w <= buf_len
        )
    return snaps_by_coord


def _resolve_copy_target_table(
    source_session: RomSession,
    src_tbl: TableDef,
    target_session: RomSession,
    target_table_id: str | None,
) -> TableDef:
    if target_table_id is not None:
        return target_session.table(target_table_id)
    matched = match_table_in_definition(
        src_tbl,
        target_session.definition,
        source_base_def=source_session.base_definition,
        target_base_def=target_session.base_definition,
    )
    if matched is None:
        raise KeyError(
            f"Target ROM {target_session.definition.rom_id.xmlid!r} has no table "
            f"matching {src_tbl.name!r}"
        )
    return matched


def _copy_numeric_table(
    source_session: RomSession,
    src_tbl: TableDef,
    target_session: RomSession,
    dst_tbl: TableDef,
    *,
    copy_axes: bool,
) -> CrossRomCopyResult:
    src_rid = source_session.definition.rom_id.xmlid
    dst_rid = target_session.definition.rom_id.xmlid
    dst_scaling = target_session.active_scaling(dst_tbl.id)
    if not dst_scaling.is_writable:
        raise ValueError(
            f"Target table {dst_tbl.name!r} scaling ({dst_scaling.units}) is read-only"
        )
    src_active_sc = source_session.active_scaling(src_tbl.id)
    src_compat_sc = match_compatible_scaling(src_tbl.available_scalings, src_active_sc, dst_scaling)
    if src_compat_sc is None:
        raise ValueError(
            f"Unit mismatch copying {src_tbl.name!r}: source {src_rid} uses "
            f"{src_active_sc.units or 'raw'!r}, target {dst_rid} uses "
            f"{dst_scaling.units or 'raw'!r}. Switch to matching units first."
        )

    warnings: list[str] = []
    src_mat = source_session.read_table_matrix(src_tbl.id, source="current", scaling=src_compat_sc)
    rows = min(src_tbl.rows, dst_tbl.rows)
    cols = min(src_tbl.cols, dst_tbl.cols)
    if (src_tbl.rows, src_tbl.cols) != (dst_tbl.rows, dst_tbl.cols):
        warnings.append(
            f"Shape mismatch ({src_tbl.rows}x{src_tbl.cols} -> {dst_tbl.rows}x{dst_tbl.cols}); "
            f"copied overlapping {rows}x{cols} region"
        )

    updates = {
        (r, c): src_mat[r][c]
        for r in range(rows)
        for c in range(cols)
        if math.isfinite(src_mat[r][c])
    }
    axis_updates = (
        _collect_axis_copy_updates(source_session, src_tbl, target_session, dst_tbl, warnings)
        if copy_axes
        else {}
    )

    cells_copied = 0
    axes_copied: list[str] = []
    if updates or axis_updates:
        before_snaps = _snapshot_cell_bytes(target_session, dst_tbl, updates) if updates else {}
        changed, axes_done = target_session.write_table_and_axes(
            dst_tbl.id,
            updates,
            axis_updates,
            label=f"Copy {src_tbl.name} from {src_rid}",
        )
        if changed:
            if updates:
                after_snaps = _snapshot_cell_bytes(target_session, dst_tbl, updates)
                cells_copied = sum(
                    1 for coord, prev in before_snaps.items() if after_snaps[coord] != prev
                )
            axes_copied.extend(axes_done)

    return CrossRomCopyResult(
        source_rom_id=src_rid,
        target_rom_id=dst_rid,
        source_table_id=src_tbl.id,
        target_table_id=dst_tbl.id,
        table_name=dst_tbl.name,
        cells_copied=cells_copied,
        axes_copied=tuple(axes_copied),
        warnings=tuple(warnings),
    )


def copy_table_between_sessions(
    source_session: RomSession,
    source_table_id: str,
    target_session: RomSession,
    target_table_id: str | None = None,
    *,
    copy_axes: bool = True,
) -> CrossRomCopyResult:
    """Copy a full table (values + optional editable axes) between two ROM sessions."""
    src_tbl = source_session.table(source_table_id)
    dst_tbl = _resolve_copy_target_table(source_session, src_tbl, target_session, target_table_id)

    if src_tbl.is_switch or dst_tbl.is_switch:
        return _copy_switch_table(source_session, src_tbl, target_session, dst_tbl)
    if src_tbl.is_bitwise or dst_tbl.is_bitwise:
        return _copy_bitwise_table(source_session, src_tbl, target_session, dst_tbl)
    if src_tbl.storage_type == "bloblist" or dst_tbl.storage_type == "bloblist":
        raise ValueError("Cannot numerically copy bloblist tables across ROMs")
    return _copy_numeric_table(
        source_session, src_tbl, target_session, dst_tbl, copy_axes=copy_axes
    )


def copy_table_from_compare(
    session: RomSession,
    target_table_id: str,
    *,
    copy_axes: bool = True,
) -> CrossRomCopyResult:
    """Copy a table from the attached Compare ROM (session or raw bytes) into ``session``."""
    if not session.has_compare:
        raise ValueError("No compare ROM is loaded.")
    dst_tbl = session.table(target_table_id)
    if session.compare_session is not None:
        resolved = session.resolve_compare_table(target_table_id)
        if resolved is None:
            feat = (
                session.definition.feature_by_id(dst_tbl.feature_id)
                if dst_tbl.feature_id is not None
                else None
            )
            if dst_tbl.feature_id is not None:
                feat_lbl = feat.label if feat is not None else dst_tbl.feature_id
                raise KeyError(
                    f"Feature {feat_lbl!r} table {dst_tbl.name!r} is not present in compare ROM "
                    f"{session.compare_session.definition.rom_id.xmlid}"
                )
            raise KeyError(
                f"Table {dst_tbl.name!r} not found in compare ROM "
                f"{session.compare_session.definition.rom_id.xmlid}"
            )
        result = copy_table_between_sessions(
            resolved.session,
            resolved.table.id,
            session,
            target_table_id,
            copy_axes=copy_axes,
        )
        return replace(result, via_base_fallback=True) if resolved.via_base_fallback else result
    if session.compare_bytes is None:
        raise ValueError("No compare ROM is loaded.")
    cmp_sess = RomSession(
        session.definition,
        session.compare_bytes,
        source_path=session.compare_path,
    )
    cmp_sess.set_table_scaling(target_table_id, session.active_scaling(target_table_id))
    if dst_tbl.x_axis is not None:
        cmp_sess.set_axis_scaling(
            target_table_id, "x", session.active_axis_scaling(target_table_id, "x")
        )
    if dst_tbl.y_axis is not None:
        cmp_sess.set_axis_scaling(
            target_table_id, "y", session.active_axis_scaling(target_table_id, "y")
        )
    return copy_table_between_sessions(
        cmp_sess,
        target_table_id,
        session,
        target_table_id,
        copy_axes=copy_axes,
    )


__all__ = [
    "CrossRomCopyResult",
    "copy_table_between_sessions",
    "copy_table_from_compare",
]
