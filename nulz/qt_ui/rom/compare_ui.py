"""Shared Compare View controls, labels, and popup menu helpers for ROM cards."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from PySide6.QtWidgets import QMenu, QPushButton

from nulz.qt_ui.rom.heatmap import set_tb_active
from nulz.rom.ops import compute_diff_summary, read_compare_axis_values

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.rom.defs import ScalingDef
    from nulz.rom.engine import RomSession
    from nulz.rom.ops import TableViewMode

COMPARE_VIEW_LABELS: dict[TableViewMode, str] = {
    "current": "Current",
    "compare": "Compare ROM",
    "delta": "Delta",
    "pct_diff": "% Diff",
}

COMPARE_VIEW_SHORT: dict[TableViewMode, str] = {
    "current": "Cur",
    "compare": "Cmp",
    "delta": "Delta",
    "pct_diff": "%Diff",
}

COMPARE_VIEW_PILL: dict[TableViewMode, str] = {
    "compare": "CMP",
    "delta": "DELTA",
    "pct_diff": "%DIFF",
}

COMPARE_VIEW_MENU_ITEMS: tuple[tuple[str, TableViewMode], ...] = (
    ("View: Current", "current"),
    ("View: Compare ROM", "compare"),
    ("View: Delta", "delta"),
    ("View: % Diff", "pct_diff"),
)

VALID_VIEW_MODES: frozenset[str] = frozenset({"current", "compare", "delta", "pct_diff"})


def parse_view_mode(raw: str) -> TableViewMode:
    """Coerce an arbitrary signal string into a valid ``TableViewMode``."""
    if raw == "compare":
        return "compare"
    if raw == "delta":
        return "delta"
    if raw == "pct_diff":
        return "pct_diff"
    return "current"


def populate_compare_view_menu(
    menu: QMenu,
    current_mode: TableViewMode,
    on_select: Callable[[TableViewMode], None],
    *,
    allow_compare_modes: bool = True,
) -> None:
    """Populate a menu with checkable Current / Compare / Delta / % Diff actions."""
    for label, mode in COMPARE_VIEW_MENU_ITEMS:
        act = menu.addAction(label)
        act.setCheckable(True)
        act.setChecked(current_mode == mode)
        act.setEnabled(mode == "current" or allow_compare_modes)
        act.triggered.connect(lambda _c=False, m=mode: on_select(m))


def sync_view_mode_button(
    btn: QPushButton,
    mode: TableViewMode,
    *,
    has_rom: bool,
    has_compare: bool,
    has_mods: bool,
) -> None:
    """Update toolbar compare-view button label, active state, enablement, and tooltip."""
    can_compare = has_rom and (has_compare or has_mods)
    btn.setText(COMPARE_VIEW_SHORT.get(mode, "Cur"))
    btn.setEnabled(has_rom and (can_compare or mode != "current"))
    set_tb_active(btn, active=mode != "current")
    mode_lbl = COMPARE_VIEW_LABELS.get(mode, mode)
    if has_compare:
        tip = (
            f"Compare view: {mode_lbl} "
            "(click to switch between Current, Compare ROM, Delta, and % Diff)"
        )
    elif has_mods:
        tip = (
            f"Compare view: {mode_lbl} "
            "(comparing against original Stock image; click to switch mode)"
        )
    else:
        tip = "Compare view (load a Compare ROM or edit cells to enable Compare / Delta / % Diff)"
    btn.setToolTip(tip)


def open_view_mode_popup(
    btn: QPushButton,
    current_mode: TableViewMode,
    on_select: Callable[[TableViewMode], None],
    *,
    allow_compare_modes: bool,
) -> None:
    """Open a dropdown menu anchored to ``btn`` for selecting a ``TableViewMode``."""
    menu = QMenu(btn)
    populate_compare_view_menu(
        menu,
        current_mode,
        on_select,
        allow_compare_modes=allow_compare_modes,
    )
    menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))


def session_has_stock_diff(session: RomSession | None) -> bool:
    """Return True when working bytes differ from stock (including axis/raw edits)."""
    if session is None:
        return False
    return session.total_modified_cells() > 0 or session.working != session.stock_bytes


def session_allows_compare_view(session: RomSession | None) -> bool:
    """Return True when Compare / Delta / % Diff views have a meaningful baseline."""
    return session is not None and (session.has_compare or session_has_stock_diff(session))


def stock_diff_badge_count(session: RomSession | None, mod_cells: int) -> int:
    """Return modified cell count, or differing table count when only axes/raw bytes changed."""
    if mod_cells > 0:
        return mod_cells
    if session is not None and session.working != session.stock_bytes:
        return len(compute_diff_summary(session, against="stock"))
    return 0


def format_axis_tick(
    values: Sequence[float | str],
    idx: int,
    scaling: ScalingDef | None,
) -> str:
    """Format an axis breakpoint label, returning ``'--'`` when ``idx`` is out of bounds."""
    if not (0 <= idx < len(values)):
        return "--"
    raw = values[idx]
    if scaling is not None and isinstance(raw, (int, float)):
        return scaling.format_value(raw)
    if isinstance(raw, float) and raw.is_integer():
        return str(int(raw))
    return str(raw)


def read_baseline_axis_values(
    session: RomSession,
    table_id: str,
    axis: Literal["x", "y"],
) -> Sequence[float | str] | None:
    """Return compare-ROM axis breakpoints when loaded, else stock axis breakpoints."""
    if session.has_compare:
        return read_compare_axis_values(session, table_id, axis)
    try:
        return session.read_axis_values_cached(table_id, axis, source="stock")
    except (IndexError, ValueError):
        return None


__all__ = [
    "COMPARE_VIEW_LABELS",
    "COMPARE_VIEW_MENU_ITEMS",
    "COMPARE_VIEW_PILL",
    "COMPARE_VIEW_SHORT",
    "VALID_VIEW_MODES",
    "format_axis_tick",
    "open_view_mode_popup",
    "parse_view_mode",
    "populate_compare_view_menu",
    "read_baseline_axis_values",
    "session_allows_compare_view",
    "session_has_stock_diff",
    "stock_diff_badge_count",
    "sync_view_mode_button",
]
