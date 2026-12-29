"""Compare availability, delta formatting, axis reading, and parameter compare helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from nulz.rom.codec import match_bitwise_bit_names, match_compatible_scaling
from nulz.rom.ops_view import (
    TableDiffSummary,
    compute_diff_summary,
    same_rom_bitwise_bytes_differ,
)

if TYPE_CHECKING:
    from nulz_studio_sdk.rom_overlays import RomFeatureInfo

    from nulz.rom.engine import RomSession
    from nulz.rom.models import TableDef
    from nulz.rom.scaling import ScalingDef

DeltaMode = Literal["delta", "pct_diff"]


@dataclass(frozen=True)
class CompareTableStatus:
    """Structured availability and pairing metadata for one table against Compare ROM."""

    available: bool
    reason: str = ""
    via_base_fallback: bool = False
    compare_table_id: str | None = None
    compare_table_name: str | None = None
    compare_rom_id: str | None = None


@dataclass(frozen=True)
class FeatureCompareSummary:
    """Active detected-feature comparison between primary and compare ROM sessions."""

    primary_features: tuple[RomFeatureInfo, ...]
    compare_features: tuple[RomFeatureInfo, ...]
    shared_ids: tuple[str, ...]
    only_in_primary: tuple[RomFeatureInfo, ...]
    only_in_compare: tuple[RomFeatureInfo, ...]
    unavailable_tables: tuple[tuple[str, str, str | None, str], ...] = ()
    fallback_tables_count: int = 0

    @property
    def differs(self) -> bool:
        return bool(self.only_in_primary or self.only_in_compare)


@dataclass(frozen=True)
class ParamCompareInfo:
    """Structured compare details for a 1D, Switch, BitwiseSwitch, or raw parameter."""

    available: bool
    differs: bool
    unavailable_reason: str = ""
    compare_display: str = ""
    delta_display: str = ""
    pct_diff_display: str = ""
    compare_value: float | None = None
    delta_value: float | None = None
    pct_diff_value: float | None = None
    compare_state: str | None = None
    compare_bits: dict[str, bool] | None = None
    differing_bits: frozenset[str] = frozenset()
    via_base_fallback: bool = False
    compare_table_id: str | None = None
    compare_table_name: str | None = None


def _format_pct_delta(val: float) -> str:
    if abs(val) < 1e-9:
        return "0.0%"
    if abs(val) >= 1000.0:
        rounded_i = round(val)
        return "0%" if rounded_i == 0 else f"{rounded_i:+d}%"
    rounded_pct = round(val, 1)
    if rounded_pct == 0.0:
        if round(val, 2) == 0.0:
            return "0.0%"
        return f"{val:+.2f}%"
    return f"{rounded_pct:+.1f}%"


def _format_int_delta(display_val: float, suffix: str) -> str:
    iv = round(display_val)
    if iv != 0:
        return f"{iv:+d}{suffix}"
    if round(display_val, 3) != 0.0:
        trimmed = f"{display_val:+.3f}".rstrip("0").rstrip(".")
        return f"{trimmed}{suffix}"
    return f"0{suffix}"


def _format_decimal_delta(display_val: float, dec: int, suffix: str) -> str:
    if abs(display_val) < 1e-12:
        return f"0{suffix}" if dec <= 0 else f"{0.0:.{dec}f}{suffix}"
    if dec <= 0:
        return _format_int_delta(display_val, suffix)
    rounded = round(display_val, dec)
    if rounded != 0.0:
        return f"{rounded:+.{dec}f}{suffix}"
    for extra_dec in range(dec + 1, min(dec + 4, 7)):
        if round(display_val, extra_dec) != 0.0:
            trimmed = f"{display_val:+.{extra_dec}f}".rstrip("0").rstrip(".")
            return f"{trimmed}{suffix}"
    return f"{0.0:.{dec}f}{suffix}"


def format_delta_value(
    val: float | None,
    scaling: ScalingDef,
    *,
    mode: DeltaMode = "delta",
) -> str:
    """Format a delta or percent-diff value cleanly without scientific notation."""
    if val is None or not math.isfinite(val):
        return "--"
    if mode == "pct_diff":
        return _format_pct_delta(val)
    if scaling.is_hex_format():
        iv = round(val)
        return "0" if iv == 0 else f"{iv:+d}"

    is_pct = scaling.is_percent_scaled
    literal_pct = scaling.has_percent_suffix and not is_pct
    display_val = val * 100.0 if is_pct else val
    if not math.isfinite(display_val):
        return "--"
    suffix = "%" if (is_pct or literal_pct) else ""
    return _format_decimal_delta(display_val, scaling.decimals(), suffix)


def _is_non_numeric_table(tbl: TableDef) -> bool:
    return tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist"


def _same_rom_compare_availability(session: RomSession, tbl: TableDef) -> tuple[bool, str]:
    if session.compare_bytes is None:
        return False, "No compare ROM loaded"
    cmp_len = len(session.compare_bytes)
    if tbl.is_multi_segment_switch:
        out_of_bounds = any(
            addr < 0 or addr + seg_len > cmp_len for addr, seg_len in tbl.switch_regions
        )
    elif tbl.is_multi_address_bitwise:
        out_of_bounds = any(
            addr < 0 or addr + seg_len > cmp_len for addr, seg_len in tbl.bitwise_regions
        )
    else:
        out_of_bounds = tbl.address < 0 or tbl.address + tbl.byte_length > cmp_len
    return (False, "Table out of bounds in compare ROM") if out_of_bounds else (True, "")


def _unavailable_feature_reason(session: RomSession, tbl: TableDef, cmp_xmlid: str) -> str:
    if tbl.feature_id is None:
        return f"Not present in {cmp_xmlid}"
    feat = session.definition.feature_by_id(tbl.feature_id)
    feat_lbl = feat.label if feat is not None else tbl.feature_id
    cmp_sess = session.compare_session
    if cmp_sess is not None and cmp_sess.definition.feature_by_id(tbl.feature_id) is None:
        return f"Feature '{feat_lbl}' not present in compare ROM ({cmp_xmlid})"
    return f"Not present in {cmp_xmlid}"


def _cross_rom_compare_status(
    session: RomSession, tbl: TableDef, table_id: str
) -> CompareTableStatus:
    cmp_sess = session.compare_session
    if cmp_sess is None:
        return CompareTableStatus(available=False, reason="No compare ROM loaded")
    cmp_xmlid = cmp_sess.definition.rom_id.xmlid
    resolved = session.resolve_compare_table(table_id)
    if resolved is None:
        return CompareTableStatus(
            available=False,
            reason=_unavailable_feature_reason(session, tbl, cmp_xmlid),
            compare_rom_id=cmp_xmlid,
        )
    other_sess = resolved.session
    other_tbl = resolved.table
    via_fallback = resolved.via_base_fallback
    if tbl.is_switch != other_tbl.is_switch or tbl.is_bitwise != other_tbl.is_bitwise:
        return CompareTableStatus(
            available=False,
            reason=f"Incompatible type ({tbl.type} vs {other_tbl.type})",
            via_base_fallback=via_fallback,
            compare_table_id=other_tbl.id,
            compare_table_name=other_tbl.name,
            compare_rom_id=cmp_xmlid,
        )
    if (tbl.storage_type == "bloblist") != (other_tbl.storage_type == "bloblist"):
        return CompareTableStatus(
            available=False,
            reason="Incompatible storage type",
            via_base_fallback=via_fallback,
            compare_table_id=other_tbl.id,
            compare_table_name=other_tbl.name,
            compare_rom_id=cmp_xmlid,
        )
    if not _is_non_numeric_table(tbl):
        target_sc = session.active_scaling(tbl.id)
        other_cur = other_sess.active_scaling(other_tbl.id)
        if match_compatible_scaling(other_tbl.available_scalings, other_cur, target_sc) is None:
            reason = (
                f"Incompatible units ({target_sc.units or 'raw'} vs {other_cur.units or 'raw'})"
            )
            return CompareTableStatus(
                available=False,
                reason=reason,
                via_base_fallback=via_fallback,
                compare_table_id=other_tbl.id,
                compare_table_name=other_tbl.name,
                compare_rom_id=cmp_xmlid,
            )
    return CompareTableStatus(
        available=True,
        reason="",
        via_base_fallback=via_fallback,
        compare_table_id=other_tbl.id,
        compare_table_name=other_tbl.name,
        compare_rom_id=cmp_xmlid,
    )


def compare_table_status(session: RomSession, table_id: str) -> CompareTableStatus:
    """Return structured availability and pairing details for ``table_id`` against Compare ROM."""
    if not session.has_compare:
        return CompareTableStatus(available=False, reason="No compare ROM loaded")
    tbl = session.table(table_id)
    if session.compare_session is None:
        ok, reason = _same_rom_compare_availability(session, tbl)
        return CompareTableStatus(
            available=ok,
            reason=reason,
            via_base_fallback=False,
            compare_table_id=tbl.id if ok else None,
            compare_table_name=tbl.name if ok else None,
            compare_rom_id=session.definition.rom_id.xmlid if ok else None,
        )
    return _cross_rom_compare_status(session, tbl, table_id)


def compare_table_availability(session: RomSession, table_id: str) -> tuple[bool, str]:
    """Return ``(available, reason)`` explaining whether ``table_id`` can be compared."""
    status = compare_table_status(session, table_id)
    return status.available, status.reason


def compute_feature_compare_summary(session: RomSession) -> FeatureCompareSummary | None:
    """Compare detected feature sets and collect unavailable/fallback compare diagnostics."""
    if not session.has_compare:
        return None
    primary_feats = session.definition.detected_features
    compare_feats = (
        session.compare_session.definition.detected_features
        if session.compare_session is not None
        else primary_feats
    )
    primary_ids = {f.id for f in primary_feats}
    compare_ids = {f.id for f in compare_feats}
    shared_ids = tuple(f.id for f in primary_feats if f.id in compare_ids)
    only_in_primary = tuple(f for f in primary_feats if f.id not in compare_ids)
    only_in_compare = tuple(f for f in compare_feats if f.id not in primary_ids)

    unavailable: list[tuple[str, str, str | None, str]] = []
    fallback_count = 0
    for tbl in session.definition.tables:
        status = compare_table_status(session, tbl.id)
        if not status.available:
            unavailable.append((tbl.id, tbl.name, tbl.feature_id, status.reason))
        elif status.via_base_fallback:
            fallback_count += 1
    return FeatureCompareSummary(
        primary_features=primary_feats,
        compare_features=compare_feats,
        shared_ids=shared_ids,
        only_in_primary=only_in_primary,
        only_in_compare=only_in_compare,
        unavailable_tables=tuple(unavailable),
        fallback_tables_count=fallback_count,
    )


def _read_cross_rom_axis_values(
    session: RomSession,
    table_id: str,
    axis: Literal["x", "y"],
) -> tuple[float | str, ...] | None:
    matched = session.find_compare_table(table_id)
    if matched is None:
        return None
    other_sess, other_tbl = matched
    other_ax = other_tbl.x_axis if axis == "x" else other_tbl.y_axis
    if other_ax is None:
        return None
    target_sc = session.active_axis_scaling(table_id, axis)
    other_cur_sc = (
        other_ax.scaling
        if other_ax.kind == "static"
        else other_sess.active_axis_scaling(other_tbl.id, axis)
    )
    other_avail = (other_ax.scaling,) if other_ax.kind == "static" else other_ax.available_scalings
    compat_sc = match_compatible_scaling(other_avail, other_cur_sc, target_sc)
    if compat_sc is None:
        return None
    try:
        vals = other_sess.read_axis_values(other_tbl.id, axis, source="current", scaling=compat_sc)
    except (IndexError, ValueError):
        return None
    return tuple(vals)


def read_compare_axis_values(
    session: RomSession,
    table_id: str,
    axis: Literal["x", "y"],
) -> tuple[float | str, ...] | None:
    """Return axis breakpoints from the compare ROM when compatible, else ``None``."""
    if not session.has_compare:
        return None
    tbl = session.table(table_id)
    if (tbl.x_axis if axis == "x" else tbl.y_axis) is None:
        return None
    if session.compare_session is not None:
        return _read_cross_rom_axis_values(session, table_id, axis)
    if session.compare_bytes is None:
        return None
    try:
        return session.read_axis_values_cached(table_id, axis, source="compare")
    except (IndexError, ValueError):
        return None


def _compare_cache_key(session: RomSession) -> tuple[object, ...]:
    cmp_sess = session.compare_session
    return (
        session.revision,
        id(cmp_sess) if cmp_sess is not None else 0,
        cmp_sess.revision if cmp_sess is not None else -1,
        id(session.compare_bytes) if session.compare_bytes is not None else 0,
    )


def compute_compare_counts(session: RomSession) -> dict[str, int]:
    """Return cached ``{table_id: diff_count}`` for tables differing from the Compare ROM."""
    if not session.has_compare:
        return {}
    key = _compare_cache_key(session)
    cached = getattr(session, "_compare_counts_cache", None)
    if cached is not None and cached[0] == key:
        return dict(cached[1])
    summaries: list[TableDiffSummary] = compute_diff_summary(session, against="compare")
    counts = {
        item.table_id: (item.changed_cells if item.changed_cells > 0 else len(item.changed_axes))
        for item in summaries
        if item.changed_cells > 0 or item.changed_axes
    }
    session._compare_counts_cache = (key, counts)  # noqa: SLF001
    return dict(counts)


def _read_param_switch_compare(
    session: RomSession,
    tbl: TableDef,
    other_sess: RomSession | None,
    other_tbl: TableDef | None,
) -> ParamCompareInfo:
    try:
        cur_name, cur_raw = session.read_switch_state(tbl.id, source="current")
        if other_sess is not None and other_tbl is not None:
            cmp_name, cmp_raw = other_sess.read_switch_state(other_tbl.id, source="current")
        else:
            cmp_name, cmp_raw = session.read_switch_state(tbl.id, source="compare")
    except (IndexError, ValueError) as exc:
        return ParamCompareInfo(available=False, differs=False, unavailable_reason=str(exc))

    if cur_name is not None and cmp_name is not None:
        differs = cur_name.casefold() != cmp_name.casefold()
    elif (cur_name is None) != (cmp_name is None):
        differs = True
    else:
        differs = cur_raw != cmp_raw
    cmp_disp = cmp_name if cmp_name is not None else cmp_raw.hex(" ").upper()
    return ParamCompareInfo(
        available=True,
        differs=differs,
        compare_display=cmp_disp,
        compare_state=cmp_name,
    )


def _read_param_bitwise_compare(
    session: RomSession,
    tbl: TableDef,
    other_sess: RomSession | None,
    other_tbl: TableDef | None,
) -> ParamCompareInfo:
    try:
        cur_bits = session.read_bitwise_state(tbl.id, source="current")
        if other_sess is not None and other_tbl is not None:
            cmp_bits_raw = other_sess.read_bitwise_state(other_tbl.id, source="current")
        else:
            cmp_bits_raw = session.read_bitwise_state(tbl.id, source="compare")
    except (IndexError, ValueError) as exc:
        return ParamCompareInfo(available=False, differs=False, unavailable_reason=str(exc))

    matched_names = match_bitwise_bit_names(cur_bits, cmp_bits_raw)
    mapped_cmp: dict[str, bool] = {}
    diff_names: set[str] = set()
    for bname, cur_en in cur_bits.items():
        cmp_name = matched_names.get(bname)
        if cmp_name is not None:
            cmp_en = cmp_bits_raw[cmp_name]
            mapped_cmp[bname] = cmp_en
            if cmp_en != cur_en:
                diff_names.add(bname)
    total = len(mapped_cmp)
    n_diff = len(diff_names)
    if (
        n_diff == 0
        and other_sess is None
        and session.compare_bytes is not None
        and same_rom_bitwise_bytes_differ(session, session.compare_bytes, tbl)
    ):
        return ParamCompareInfo(
            available=True,
            differs=True,
            compare_display="Mirror diff",
            compare_bits=mapped_cmp,
            differing_bits=frozenset(),
        )
    cmp_disp = f"{n_diff}/{total} bit(s) differ" if n_diff else "Matches compare"
    return ParamCompareInfo(
        available=True,
        differs=n_diff > 0,
        compare_display=cmp_disp,
        compare_bits=mapped_cmp,
        differing_bits=frozenset(diff_names),
    )


def _read_param_raw_compare(
    session: RomSession,
    tbl: TableDef,
    other_sess: RomSession | None,
    other_tbl: TableDef | None,
) -> ParamCompareInfo:
    try:
        cur_raw = session.read_table_raw_bytes(tbl.id, source="current")
        if other_sess is not None and other_tbl is not None:
            cmp_raw = other_sess.read_table_raw_bytes(other_tbl.id, source="current")
        else:
            cmp_raw = session.read_table_raw_bytes(tbl.id, source="compare")
    except (IndexError, ValueError) as exc:
        return ParamCompareInfo(available=False, differs=False, unavailable_reason=str(exc))
    return ParamCompareInfo(
        available=True,
        differs=cur_raw != cmp_raw,
        compare_display=cmp_raw.hex(" ").upper() or "--",
    )


def _read_param_numeric_compare(
    session: RomSession,
    tbl: TableDef,
    other_sess: RomSession | None,
    other_tbl: TableDef | None,
) -> ParamCompareInfo:
    scaling = session.active_scaling(tbl.id)
    try:
        cur_val = session.read_cell(tbl.id, 0, 0, source="current")
        if other_sess is not None and other_tbl is not None:
            other_cur = other_sess.active_scaling(other_tbl.id)
            other_sc = match_compatible_scaling(other_tbl.available_scalings, other_cur, scaling)
            if other_sc is None:
                return ParamCompareInfo(
                    available=False,
                    differs=False,
                    unavailable_reason=(
                        f"Incompatible units ({scaling.units or 'raw'} vs "
                        f"{other_cur.units or 'raw'})"
                    ),
                )
            cmp_mat = other_sess.read_table_matrix(other_tbl.id, source="current", scaling=other_sc)
            cmp_val = cmp_mat[0][0]
        else:
            cmp_val = session.read_cell(tbl.id, 0, 0, source="compare")
    except (IndexError, ValueError) as exc:
        return ParamCompareInfo(available=False, differs=False, unavailable_reason=str(exc))

    cur_fin = math.isfinite(cur_val)
    cmp_fin = math.isfinite(cmp_val)
    if not (cur_fin and cmp_fin):
        differs = (cur_fin != cmp_fin) or (
            not (math.isnan(cur_val) and math.isnan(cmp_val)) and cur_val != cmp_val
        )
        return ParamCompareInfo(
            available=True,
            differs=differs,
            compare_display=scaling.format_value(cmp_val),
            delta_display="--",
            pct_diff_display="--",
            compare_value=cmp_val if cmp_fin else None,
        )

    delta = cur_val - cmp_val
    pct_val: float | None = None
    if abs(cmp_val) < 1e-12:
        pct_val = 0.0 if abs(delta) < 1e-12 else None
    else:
        pct_candidate = (delta / abs(cmp_val)) * 100.0
        pct_val = pct_candidate if math.isfinite(pct_candidate) else None
    return ParamCompareInfo(
        available=True,
        differs=abs(delta) > 1e-9,
        compare_display=scaling.format_value(cmp_val),
        delta_display=format_delta_value(delta, scaling, mode="delta"),
        pct_diff_display=format_delta_value(pct_val, scaling, mode="pct_diff"),
        compare_value=cmp_val,
        delta_value=delta if math.isfinite(delta) else None,
        pct_diff_value=pct_val,
    )


def read_param_compare_info(session: RomSession, table_id: str) -> ParamCompareInfo:
    """Return structured compare information for a 1D, Switch, BitwiseSwitch, or raw parameter."""
    status = compare_table_status(session, table_id)
    if not status.available:
        return ParamCompareInfo(
            available=False,
            differs=False,
            unavailable_reason=status.reason,
            via_base_fallback=status.via_base_fallback,
            compare_table_id=status.compare_table_id,
            compare_table_name=status.compare_table_name,
        )
    tbl = session.table(table_id)
    other_sess: RomSession | None = None
    other_tbl: TableDef | None = None
    via_fallback = False
    if session.compare_session is not None:
        resolved = session.resolve_compare_table(table_id)
        if resolved is None:
            return ParamCompareInfo(
                available=False,
                differs=False,
                unavailable_reason=_unavailable_feature_reason(
                    session, tbl, session.compare_session.definition.rom_id.xmlid
                ),
            )
        other_sess = resolved.session
        other_tbl = resolved.table
        via_fallback = resolved.via_base_fallback
    if tbl.is_switch:
        info = _read_param_switch_compare(session, tbl, other_sess, other_tbl)
    elif tbl.is_bitwise and tbl.bits is not None and len(tbl.bits) > 0:
        info = _read_param_bitwise_compare(session, tbl, other_sess, other_tbl)
    elif tbl.is_bitwise or tbl.storage_type == "bloblist":
        info = _read_param_raw_compare(session, tbl, other_sess, other_tbl)
    else:
        info = _read_param_numeric_compare(session, tbl, other_sess, other_tbl)
    if not info.available:
        return info
    return replace(
        info,
        via_base_fallback=via_fallback,
        compare_table_id=other_tbl.id if other_tbl is not None else tbl.id,
        compare_table_name=other_tbl.name if other_tbl is not None else tbl.name,
    )


__all__ = [
    "CompareTableStatus",
    "DeltaMode",
    "FeatureCompareSummary",
    "ParamCompareInfo",
    "compare_table_availability",
    "compare_table_status",
    "compute_compare_counts",
    "compute_feature_compare_summary",
    "format_delta_value",
    "read_compare_axis_values",
    "read_param_compare_info",
]
