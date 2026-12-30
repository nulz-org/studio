"""Compare View and Stock-baseline helpers for ``RomParamsWidgetCard``."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSignalBlocker

from nulz.qt_ui.rom.card_params_bitwise import (
    ClickableBitLabel,
    build_bitwise_bit_row,
    format_bitwise_checkbox_presentation,
    sync_bitwise_checkboxes,
)
from nulz.qt_ui.rom.card_params_bitwise import sync_bitwise_row as _sync_bitwise_row_impl
from nulz.qt_ui.rom.compare_ui import (
    COMPARE_FALLBACK_SYMBOL,
    COMPARE_VIEW_LABELS,
    session_allows_compare_view,
    session_has_stock_diff,
    sync_view_mode_button,
)
from nulz.qt_ui.theme import MONO_CSS, ThemeTokens, format_axis_value, scaled_px
from nulz.rom.defs import ScalingDef
from nulz.rom.ops import apply_pclink_math
from nulz.rom.ops_compare import (
    ParamCompareInfo,
    format_delta_value,
    read_param_compare_info,
)
from nulz.rom.ops_view import same_rom_bitwise_bytes_differ

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from PySide6.QtWidgets import QComboBox, QLabel, QMenu, QPushButton

    from nulz.qt_ui.rom.card_params_rows import _ParamRowRef
    from nulz.rom.defs import TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.ops import TableViewMode

_PCT_DIRECT_RE = re.compile(r"(?:=\s*)?-?(?:(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*%?")
_NEG_LITERAL_RE = re.compile(r"-(?:0[xX][0-9a-fA-F]+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)")


@dataclass(frozen=True)
class BadgePresentation:
    """Visual state for a compact row compare badge."""

    text: str
    tooltip: str
    accent: str


@dataclass(frozen=True)
class ScalarRowContext:
    """Inputs for resolving a 1D scalar editor's display and badge state."""

    cur_txt: str
    scaling_writable: bool
    is_modified: bool
    has_compare: bool
    view_mode: TableViewMode
    is_patch_only: bool = False


@dataclass(frozen=True)
class ScalarPresentation:
    """Resolved presentation for a 1D scalar editor and its compare badge."""

    display_text: str
    read_only: bool
    tooltip: str
    value_color: str
    badge: BadgePresentation
    show_units: bool


def table_byte_ranges(tbl: TableDef) -> list[tuple[int, int]]:
    """Return ``[(start, end), ...]`` byte ranges covered by a parameter table."""
    if tbl.is_multi_segment_switch:
        return [(addr, addr + max(1, seg_len)) for addr, seg_len in tbl.switch_regions]
    if tbl.is_multi_address_bitwise:
        return [(addr, addr + max(1, seg_len)) for addr, seg_len in tbl.bitwise_regions]
    return [(addr, addr + max(1, tbl.byte_length)) for addr in tbl.all_addresses]


def apply_scalar_expression(
    session: RomSession, table_id: str, eff_scaling: ScalingDef, expr: str
) -> int:
    """Apply a direct value or PCLink math expression to a 1D scalar parameter."""
    if eff_scaling.has_percent_suffix and _PCT_DIRECT_RE.fullmatch(expr):
        raw_tok = expr[1:].strip() if expr.startswith("=") else expr
        target_val = eff_scaling.parse_display_value(raw_tok)
        wrote = session.write_table_cells(table_id, {(0, 0): target_val}, label="Edit parameter")
        return 1 if wrote else 0
    norm_expr = f"={expr}" if _NEG_LITERAL_RE.fullmatch(expr) else expr
    return apply_pclink_math(session, table_id, [(0, 0)], norm_expr)


def allow_compare_modes(session: RomSession | None) -> bool:
    """Return True when Compare / Delta / % Diff views have a meaningful baseline."""
    return session_allows_compare_view(session)


def compare_session_signature(
    session: RomSession | None, view_mode: TableViewMode
) -> tuple[object, ...]:
    """Build a render-tick change signature covering compare state and view mode."""
    if session is None:
        return (0, -1, 0, "", view_mode)
    cmp_sess = session.compare_session
    return (
        id(cmp_sess) if cmp_sess is not None else 0,
        cmp_sess.revision if cmp_sess is not None else -1,
        id(session.compare_bytes) if session.compare_bytes is not None else 0,
        session.compare_label,
        view_mode,
    )


def filter_toggle_btn_style(theme: ThemeTokens, *, checked: bool, accent: str) -> str:
    """Build compact monospace toggle-button stylesheet for Mod / Cmp filter buttons."""
    fs = scaled_px(10)
    if checked:
        return (
            f"color: {accent}; border: 1px solid {accent}; padding: 0 8px; "
            f"font-family: {MONO_CSS}; font-size: {fs}px; font-weight: 600;"
        )
    return (
        f"color: {theme.muted}; padding: 0 8px; "
        f"font-family: {MONO_CSS}; font-size: {fs}px; font-weight: 600;"
    )


def apply_cmp_badge(badge: QLabel, pres: BadgePresentation) -> None:
    """Apply or hide a compact row compare pill badge."""
    if not pres.text:
        badge.setText("")
        badge.setToolTip("")
        badge.hide()
        badge.updateGeometry()
        return
    badge.setText(pres.text)
    badge.setToolTip(pres.tooltip)
    badge.setFixedHeight(scaled_px(16))
    badge.setStyleSheet(
        f"color: {pres.accent}; border: 1px solid {pres.accent}; border-radius: 3px; "
        f"background: transparent; padding: 0px 4px; font-family: {MONO_CSS}; "
        f"font-size: {scaled_px(9)}px; font-weight: 700;"
    )
    badge.show()
    badge.updateGeometry()


def apply_switch_combo_state(
    combo: QComboBox,
    *,
    state_name: str | None,
    unknown_label: str,
    enabled: bool,
) -> None:
    """Synchronize a switch QComboBox selection (with unknown/N/A fallback) and enablement."""
    with QSignalBlocker(combo):
        unk_idx = combo.findData(None)
        matched_idx = -1
        if state_name is not None:
            matched_idx = combo.findData(state_name)
            if matched_idx < 0:
                cf = state_name.casefold()
                for i in range(combo.count()):
                    data = combo.itemData(i)
                    if isinstance(data, str) and data.casefold() == cf:
                        matched_idx = i
                        break
        if matched_idx >= 0:
            if unk_idx >= 0:
                combo.removeItem(unk_idx)
                if matched_idx > unk_idx:
                    matched_idx -= 1
            if combo.currentIndex() != matched_idx:
                combo.setCurrentIndex(matched_idx)
        else:
            if unk_idx < 0:
                combo.insertItem(0, unknown_label, None)
                unk_idx = 0
            else:
                combo.setItemText(unk_idx, unknown_label)
            combo.setCurrentIndex(unk_idx)
    combo.setEnabled(enabled)


def sync_compare_bar_controls(
    cmp_btn: QPushButton,
    mode_btn: QPushButton,
    session: RomSession | None,
    view_mode: TableViewMode,
    theme: ThemeTokens,
) -> None:
    """Sync Cmp filter button visibility/check state and Compare View mode toolbar button."""
    has_rom = session is not None
    has_cmp = bool(session is not None and session.has_compare)
    if not has_cmp and cmp_btn.isChecked():
        with QSignalBlocker(cmp_btn):
            cmp_btn.setChecked(False)
        cmp_btn.setStyleSheet(filter_toggle_btn_style(theme, checked=False, accent=theme.cyan))
    cmp_btn.setVisible(has_cmp)
    has_mods = session_has_stock_diff(session)
    sync_view_mode_button(
        mode_btn,
        view_mode,
        has_rom=has_rom,
        has_compare=has_cmp,
        has_mods=has_mods,
    )


def _build_numeric_compare_info(
    cur_val: float, base_val: float, scaling: ScalingDef
) -> ParamCompareInfo:
    cur_fin = math.isfinite(cur_val)
    base_fin = math.isfinite(base_val)
    if not (cur_fin and base_fin):
        differs = (cur_fin != base_fin) or (
            not (math.isnan(cur_val) and math.isnan(base_val)) and cur_val != base_val
        )
        return ParamCompareInfo(
            available=True,
            differs=differs,
            compare_display=scaling.format_value(base_val),
            delta_display="--",
            pct_diff_display="--",
            compare_value=base_val if base_fin else None,
        )
    delta = cur_val - base_val
    pct_val: float | None
    if abs(base_val) < 1e-12:
        pct_val = 0.0 if abs(delta) < 1e-12 else None
    else:
        pct_candidate = (delta / abs(base_val)) * 100.0
        pct_val = pct_candidate if math.isfinite(pct_candidate) else None
    return ParamCompareInfo(
        available=True,
        differs=abs(delta) > 1e-9,
        compare_display=scaling.format_value(base_val),
        delta_display=format_delta_value(delta, scaling, mode="delta"),
        pct_diff_display=format_delta_value(pct_val, scaling, mode="pct_diff"),
        compare_value=base_val,
        delta_value=delta if math.isfinite(delta) else None,
        pct_diff_value=pct_val,
    )


def _read_stock_switch_info(session: RomSession, tbl: TableDef) -> ParamCompareInfo:
    try:
        cur_name, cur_raw = session.read_switch_state(tbl.id, source="current")
        stk_name, stk_raw = session.read_switch_state(tbl.id, source="stock")
    except (IndexError, ValueError) as exc:
        return ParamCompareInfo(available=False, differs=False, unavailable_reason=str(exc))
    differs = (
        cur_name != stk_name
        if (cur_name is not None or stk_name is not None)
        else cur_raw != stk_raw
    )
    disp = stk_name if stk_name is not None else stk_raw.hex(" ").upper()
    return ParamCompareInfo(
        available=True, differs=differs, compare_display=disp, compare_state=stk_name
    )


def _read_stock_bitwise_info(session: RomSession, tbl: TableDef) -> ParamCompareInfo:
    try:
        cur_bits = session.read_bitwise_state(tbl.id, source="current")
        stk_bits = session.read_bitwise_state(tbl.id, source="stock")
    except (IndexError, ValueError) as exc:
        return ParamCompareInfo(available=False, differs=False, unavailable_reason=str(exc))
    diff_names = frozenset(k for k, v in cur_bits.items() if stk_bits.get(k) != v)
    n_diff = len(diff_names)
    if n_diff == 0 and same_rom_bitwise_bytes_differ(session, session.stock_bytes, tbl):
        return ParamCompareInfo(
            available=True,
            differs=True,
            compare_display="Mirror diff",
            compare_bits=dict(stk_bits),
            differing_bits=frozenset(),
        )
    disp = f"{n_diff}/{len(cur_bits)} bit(s) differ" if n_diff else "Matches stock"
    return ParamCompareInfo(
        available=True,
        differs=n_diff > 0,
        compare_display=disp,
        compare_bits=dict(stk_bits),
        differing_bits=diff_names,
    )


def _read_stock_raw_info(session: RomSession, tbl: TableDef) -> ParamCompareInfo:
    try:
        cur_raw = session.read_table_raw_bytes(tbl.id, source="current")
        stk_raw = session.read_table_raw_bytes(tbl.id, source="stock")
    except (IndexError, ValueError) as exc:
        return ParamCompareInfo(available=False, differs=False, unavailable_reason=str(exc))
    return ParamCompareInfo(
        available=True,
        differs=cur_raw != stk_raw,
        compare_display=stk_raw.hex(" ").upper() or "--",
    )


def _read_stock_numeric_info(session: RomSession, tbl: TableDef) -> ParamCompareInfo:
    scaling = session.active_scaling(tbl.id)
    try:
        cur_val = session.read_cell(tbl.id, 0, 0, source="current")
        stk_val = session.read_cell(tbl.id, 0, 0, source="stock")
    except (IndexError, ValueError) as exc:
        return ParamCompareInfo(available=False, differs=False, unavailable_reason=str(exc))
    return _build_numeric_compare_info(cur_val, stk_val, scaling)


def read_param_stock_compare_info(session: RomSession, table_id: str) -> ParamCompareInfo:
    """Compute Stock-baseline ``ParamCompareInfo`` when no Compare ROM is loaded."""
    try:
        tbl = session.table(table_id)
    except KeyError as exc:
        return ParamCompareInfo(available=False, differs=False, unavailable_reason=str(exc))
    if tbl.is_switch:
        return _read_stock_switch_info(session, tbl)
    if tbl.is_bitwise and tbl.bits is not None and len(tbl.bits) > 0:
        return _read_stock_bitwise_info(session, tbl)
    if tbl.is_bitwise or tbl.storage_type == "bloblist":
        return _read_stock_raw_info(session, tbl)
    return _read_stock_numeric_info(session, tbl)


def resolve_param_compare_info(
    session: RomSession, table_id: str, view_mode: TableViewMode
) -> ParamCompareInfo | None:
    """Return Compare ROM info when attached, or Stock info for non-current views."""
    if session.has_compare:
        try:
            return read_param_compare_info(session, table_id)
        except KeyError as exc:
            return ParamCompareInfo(available=False, differs=False, unavailable_reason=str(exc))
    if view_mode != "current":
        return read_param_stock_compare_info(session, table_id)
    return None


def _scalar_view_value_color(
    ctx: ScalarRowContext, info: ParamCompareInfo, theme: ThemeTokens
) -> str:
    if not info.differs:
        return theme.muted if ctx.view_mode in ("delta", "pct_diff") else theme.text
    if ctx.view_mode == "compare":
        return theme.cyan if ctx.has_compare else theme.amber
    dv = info.delta_value
    if dv is not None and dv > 0:
        return theme.green
    if dv is not None and dv < 0:
        return theme.red
    return theme.cyan if ctx.has_compare else theme.amber


def _current_scalar_badge(
    ctx: ScalarRowContext,
    info: ParamCompareInfo | None,
    theme: ThemeTokens,
) -> BadgePresentation:
    if not (ctx.has_compare and info is not None):
        return BadgePresentation("", "", theme.cyan)
    if not info.available and ctx.is_patch_only:
        return BadgePresentation("N/A", info.unavailable_reason or "Unavailable", theme.muted)
    if info.available and info.differs:
        fb_sfx = f" {COMPARE_FALLBACK_SYMBOL}" if info.via_base_fallback else ""
        base_lbl = info.compare_table_name or info.compare_table_id
        fb_tip = f" (vs Stock base: {base_lbl})" if info.via_base_fallback else ""
        return BadgePresentation(
            text=f"\u0394{info.delta_display}{fb_sfx}",
            tooltip=(
                f"Compare: {info.compare_display}{fb_tip} \u00b7 "
                f"Delta: {info.delta_display} ({info.pct_diff_display})"
            ),
            accent=theme.cyan,
        )
    if info.available and info.via_base_fallback:
        base_lbl = info.compare_table_name or info.compare_table_id
        return BadgePresentation(
            COMPARE_FALLBACK_SYMBOL, f"Matches Stock base ({base_lbl})", theme.muted
        )
    return BadgePresentation("", "", theme.cyan)


def resolve_scalar_presentation(
    ctx: ScalarRowContext,
    info: ParamCompareInfo | None,
    theme: ThemeTokens,
) -> ScalarPresentation:
    """Resolve display value, editability, tooltip, color, and badge for a 1D scalar row."""
    if ctx.view_mode == "current":
        badge = _current_scalar_badge(ctx, info, theme)
        tip = (
            "Read-only scaling (no inverse expression)"
            if not ctx.scaling_writable
            else "Enter value (-10, 42) or math (=V, +V, - V, *V, /V, +V%, -V%)"
        )
        return ScalarPresentation(
            display_text=ctx.cur_txt,
            read_only=not ctx.scaling_writable,
            tooltip=tip,
            value_color=theme.amber if ctx.is_modified else theme.text,
            badge=badge,
            show_units=True,
        )

    mode_lbl = COMPARE_VIEW_LABELS.get(ctx.view_mode, ctx.view_mode)
    base_lbl = (
        "Stock base"
        if (ctx.has_compare and info is not None and info.via_base_fallback)
        else ("Compare" if ctx.has_compare else "Stock")
    )
    show_units = ctx.view_mode != "pct_diff"
    if info is None or not info.available:
        reason = (
            info.unavailable_reason if (info is not None and info.unavailable_reason) else "N/A"
        )
        return ScalarPresentation(
            display_text="--",
            read_only=True,
            tooltip=f"Read-only in {mode_lbl} view ({reason})",
            value_color=theme.muted,
            badge=BadgePresentation("N/A", reason, theme.muted),
            show_units=show_units,
        )

    if ctx.view_mode == "compare":
        disp = info.compare_display or "--"
    elif ctx.view_mode == "delta":
        disp = info.delta_display or "--"
    else:
        disp = info.pct_diff_display or "--"

    summary = (
        f"Current: {ctx.cur_txt} \u00b7 {base_lbl}: {info.compare_display} \u00b7 "
        f"Delta: {info.delta_display} ({info.pct_diff_display})"
    )
    if info.differs:
        fb_sfx = f" {COMPARE_FALLBACK_SYMBOL}" if info.via_base_fallback else ""
        badge = BadgePresentation(
            text=f"Cur {ctx.cur_txt}{fb_sfx}",
            tooltip=summary,
            accent=theme.cyan if ctx.has_compare else theme.amber,
        )
    elif info.via_base_fallback:
        badge = BadgePresentation(COMPARE_FALLBACK_SYMBOL, summary, theme.cyan)
    else:
        badge = BadgePresentation("", "", theme.cyan)
    return ScalarPresentation(
        display_text=disp,
        read_only=True,
        tooltip=f"Read-only in {mode_lbl} view \u00b7 {summary}",
        value_color=_scalar_view_value_color(ctx, info, theme),
        badge=badge,
        show_units=show_units,
    )


def resolve_non_scalar_badge(
    kind: str,
    view_mode: TableViewMode,
    cmp_info: ParamCompareInfo | None,
    theme: ThemeTokens,
    *,
    is_patch_only: bool = False,
) -> BadgePresentation:
    """Resolve compare badge for Switch, BitwiseSwitch, and raw_hex rows."""
    empty = BadgePresentation("", "", theme.cyan)
    if cmp_info is None:
        return empty
    if not cmp_info.available:
        return (
            BadgePresentation("N/A", cmp_info.unavailable_reason, theme.muted)
            if (view_mode != "current" or is_patch_only)
            else empty
        )
    if not cmp_info.differs:
        if cmp_info.via_base_fallback:
            base_name = cmp_info.compare_table_name or cmp_info.compare_table_id
            return BadgePresentation(
                COMPARE_FALLBACK_SYMBOL, f"Matches Stock base ({base_name})", theme.muted
            )
        return empty
    if kind in ("switch_seg", "switch_combo"):
        text = f"Cmp: {cmp_info.compare_display}"
    elif kind == "bitwise":
        text = cmp_info.compare_display
    else:
        text = "Diff"
    fb_sfx = f" {COMPARE_FALLBACK_SYMBOL}" if cmp_info.via_base_fallback else ""
    base_lbl = "Stock base" if cmp_info.via_base_fallback else "Compare"
    return BadgePresentation(
        text=f"{text}{fb_sfx}",
        tooltip=f"{base_lbl}: {cmp_info.compare_display}",
        accent=theme.cyan,
    )


def _resolve_compare_switch_display(
    session: RomSession,
    table_id: str,
    cmp_info: ParamCompareInfo | None,
) -> tuple[str | None, str]:
    if session.has_compare:
        if cmp_info is None or not cmp_info.available:
            return None, "(N/A)"
        if cmp_info.compare_state is not None:
            return cmp_info.compare_state, f"({cmp_info.compare_display})"
        return None, f"(unknown: {cmp_info.compare_display})"
    try:
        stk_name, stk_raw = session.read_switch_state(table_id, source="stock")
    except (ValueError, IndexError, KeyError):
        return None, "(N/A)"
    return stk_name, f"(unknown: {stk_raw.hex(' ').upper()})"


def resolve_switch_display_state(
    session: RomSession,
    table_id: str,
    view_mode: TableViewMode,
    cmp_info: ParamCompareInfo | None,
) -> tuple[str | None, str]:
    """Return ``(state_name, fallback_label)`` to display for a Switch row."""
    if view_mode == "compare":
        return _resolve_compare_switch_display(session, table_id, cmp_info)
    try:
        cur_name, cur_raw = session.read_switch_state(table_id, source="current")
    except (ValueError, IndexError, KeyError):
        return None, "(unknown)"
    return cur_name, f"(unknown: {cur_raw.hex(' ').upper()})"


def resolve_bitwise_display_states(
    session: RomSession,
    table_id: str,
    view_mode: TableViewMode,
    cmp_info: ParamCompareInfo | None,
) -> dict[str, bool]:
    """Return ``{bit_name: checked}`` to display for a BitwiseSwitch row."""
    try:
        cur_bits = session.read_bitwise_state(table_id, source="current")
    except (ValueError, IndexError, KeyError):
        cur_bits = {}
    if view_mode != "compare":
        return cur_bits
    if session.has_compare:
        if cmp_info is not None and cmp_info.available and cmp_info.compare_bits is not None:
            return {**cur_bits, **cmp_info.compare_bits}
        return cur_bits
    try:
        return session.read_bitwise_state(table_id, source="stock")
    except (ValueError, IndexError, KeyError):
        return cur_bits


def sync_bitwise_row(  # noqa: PLR0913
    session: RomSession,
    tid: str,
    *,
    ref: Mapping[str, Any],
    view_mode: TableViewMode,
    cmp_info: ParamCompareInfo | None,
    theme: ThemeTokens,
    query: str = "",
) -> None:
    """Sync one BitwiseSwitch row in place using current, stock, and compare states."""
    _sync_bitwise_row_impl(
        session,
        tid,
        checks=ref.get("checks", []),
        check_labels=ref.get("check_labels"),
        tbl=ref["tbl"],
        view_mode=view_mode,
        cmp_info=cmp_info,
        theme=theme,
        display_states=resolve_bitwise_display_states(session, tid, view_mode, cmp_info),
        query=query,
    )


def resolve_raw_hex_display(
    session: RomSession,
    table_id: str,
    view_mode: TableViewMode,
    cmp_info: ParamCompareInfo | None,
) -> str:
    """Return formatted raw hex string for a raw_hex / bloblist parameter row."""
    if view_mode == "compare":
        if session.has_compare:
            if cmp_info is not None and cmp_info.available:
                return cmp_info.compare_display or "--"
            return "--"
        try:
            return session.read_table_raw_bytes(table_id, source="stock").hex(" ").upper() or "--"
        except (ValueError, IndexError, KeyError):
            return "--"
    try:
        return session.read_table_raw_bytes(table_id, source="current").hex(" ").upper() or "--"
    except (ValueError, IndexError, KeyError):
        return "--"


def sync_scalar_row_widgets(  # noqa: PLR0913
    session: RomSession,
    tid: str,
    ref: _ParamRowRef,
    cmp_info: ParamCompareInfo | None,
    *,
    view_mode: TableViewMode,
    theme: ThemeTokens,
    help_text: str,
    style_fn: Callable[..., str],
) -> None:
    """Synchronize one 1D scalar parameter row in place without rebuilding widgets."""
    edit = ref["edit"]
    tbl = ref["tbl"]
    is_mod = ref["modified"]
    scaling = session.active_scaling(tid)
    ref["scaling"] = scaling
    ref["name_lbl"].setToolTip(help_text)
    ref["help_btn"].setToolTip(help_text)
    cur_txt = scaling.format_value(session.read_cell(tid, 0, 0))
    pres = resolve_scalar_presentation(
        ScalarRowContext(
            cur_txt=cur_txt,
            scaling_writable=scaling.is_writable,
            is_modified=is_mod,
            has_compare=session.has_compare,
            view_mode=view_mode,
            is_patch_only=tbl.feature_id is not None,
        ),
        cmp_info,
        theme,
    )
    edit.setReadOnly(pres.read_only)
    edit.setToolTip(pres.tooltip)
    unit_lbl = ref.get("unit_lbl")
    if unit_lbl is not None:
        if unit_lbl.text() != scaling.units:
            unit_lbl.setText(scaling.units)
        unit_lbl.setVisible(bool(scaling.units) and pres.show_units)
    if edit.text() != pres.display_text:
        with QSignalBlocker(edit):
            edit.setText(pres.display_text)
    edit.setStyleSheet(style_fn(is_modified=is_mod, color_override=pres.value_color))
    apply_cmp_badge(ref["cmp_badge"], pres.badge)


def build_param_inspector_parts(session: RomSession | None, tbl: TableDef) -> list[str]:
    """Build inspector footer segments for a scalar, switch, or bitwise parameter."""
    if tbl.is_1d and tbl.storage_type != "bloblist":
        try:
            scaling = (
                session.active_scaling(tbl.id)
                if session is not None
                else (tbl.scaling or ScalingDef())
            )
        except KeyError:
            scaling = tbl.scaling or ScalingDef()
        step = scaling.fine_step()
        unit_sfx = f" {scaling.units}" if scaling.units else ""
        parts = [f"Step {format_axis_value(step, step)}{unit_sfx}"]
        if session is not None:
            try:
                stock_val = session.read_cell(tbl.id, 0, 0, source="stock")
            except (KeyError, ValueError, IndexError):
                stock_val = None
            if stock_val is not None:
                parts.append(f"Stock {scaling.format_value(stock_val)}{unit_sfx}")
            if session.has_compare:
                parts.extend(format_inspector_compare_parts(session, tbl, unit_sfx=unit_sfx))
        if tbl.mirrors:
            parts.append(f"{tbl.copy_count}x synced")
        parts.append("\u2191/\u2193 step \u00b7 math: = + - * / %")
        return parts
    parts = (
        [tbl.name, f"{len(tbl.bits or ())} flags"]
        if tbl.is_multi_address_bitwise
        else [
            tbl.name,
            f"0x{tbl.address:06X}",
            *([tbl.storage_type] if tbl.storage_type else []),
        ]
    )
    if tbl.mirrors:
        parts.append(f"{tbl.copy_count}x synced")
    if session is not None and session.has_compare:
        parts.extend(format_inspector_compare_parts(session, tbl))
    return parts


def format_inspector_compare_parts(
    session: RomSession,
    tbl: TableDef,
    *,
    unit_sfx: str = "",
) -> list[str]:
    """Format Compare ROM details appended to the bottom parameter inspector bar."""
    try:
        cmp_info = read_param_compare_info(session, tbl.id)
    except KeyError as exc:
        return [f"Compare: N/A ({exc})"]
    if not cmp_info.available:
        return [f"Compare: N/A ({cmp_info.unavailable_reason})"]
    base_lbl = "Stock base" if cmp_info.via_base_fallback else "Compare"
    if tbl.is_1d and tbl.storage_type != "bloblist":
        delta_part = f"\u0394 {cmp_info.delta_display}"
        if cmp_info.pct_diff_display and cmp_info.pct_diff_display != "--":
            delta_part = f"{delta_part} ({cmp_info.pct_diff_display})"
        return [f"{base_lbl} {cmp_info.compare_display}{unit_sfx}", delta_part]
    return [f"{base_lbl} {cmp_info.compare_display}"]


def populate_param_unit_menu(
    menu: QMenu,
    session: RomSession,
    active_tid: str,
    on_select: Callable[[str, int | str], None],
) -> None:
    """Populate the Active Parameter Units submenu for a 1D parameter."""
    try:
        active_tbl = session.table(active_tid)
    except KeyError:
        return
    if not active_tbl.is_1d:
        return
    units_sub = menu.addMenu("Active Parameter Units")
    active_sc = session.active_scaling(active_tbl.id)
    avail = list(active_tbl.available_scalings)
    has_raw = any(
        s.expression.strip().lower() in ("", "x")
        and (s.units.strip().lower() == "raw" or s.name.strip().lower() == "raw")
        for s in avail
    )
    for idx, sc in enumerate(avail):
        act = units_sub.addAction(sc.units or sc.name or f"Scaling {idx + 1}")
        act.setCheckable(True)
        act.setChecked(sc == active_sc)
        act.triggered.connect(lambda _c=False, tid=active_tbl.id, i=idx: on_select(tid, i))
    if not has_raw:
        ra = units_sub.addAction("Raw (unscaled)")
        ra.setCheckable(True)
        ra.setChecked(
            active_sc.expression.strip().lower() in ("", "x")
            and active_sc.units.strip().lower() == "raw"
        )
        ra.triggered.connect(lambda _c=False, tid=active_tbl.id: on_select(tid, "raw"))


__all__ = [
    "BadgePresentation",
    "ClickableBitLabel",
    "ScalarPresentation",
    "ScalarRowContext",
    "allow_compare_modes",
    "apply_cmp_badge",
    "apply_scalar_expression",
    "apply_switch_combo_state",
    "build_bitwise_bit_row",
    "build_param_inspector_parts",
    "compare_session_signature",
    "filter_toggle_btn_style",
    "format_bitwise_checkbox_presentation",
    "format_inspector_compare_parts",
    "populate_param_unit_menu",
    "read_param_stock_compare_info",
    "resolve_bitwise_display_states",
    "resolve_non_scalar_badge",
    "resolve_param_compare_info",
    "resolve_raw_hex_display",
    "resolve_scalar_presentation",
    "resolve_switch_display_state",
    "sync_bitwise_checkboxes",
    "sync_bitwise_row",
    "sync_compare_bar_controls",
    "sync_scalar_row_widgets",
    "table_byte_ranges",
]
