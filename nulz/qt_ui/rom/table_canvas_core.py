"""Core state, geometry, selection, and clipboard/CSV helpers for ``_RomTableCanvas``."""

from __future__ import annotations

import contextlib
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QPoint, Qt, Signal
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from nulz.qt_ui.rom.help_popover import show_help_popover
from nulz.qt_ui.rom.ui_helpers import (
    push_window_toast,
    remember_window_dialog_dir,
    window_dialog_dir,
)
from nulz.qt_ui.services import resolve_dialog_service
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from nulz.rom.live_tuning import LiveSyncState
from nulz.rom.ops import (
    TableViewMode,
    copy_selection_tsv,
    export_table_csv,
    paste_selection_tsv,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QKeyEvent, QPixmap, QResizeEvent

    from nulz.qt_ui.services import DialogService
    from nulz.rom.defs import TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.tracker import RomLiveTracker

LIVE_SYNC_INDICATOR_COLORS: dict[LiveSyncState, str] = {
    LiveSyncState.PENDING: "#f59e0b",
    LiveSyncState.SYNCED: "#22c55e",
    LiveSyncState.FAILED: "#ef4444",
}

_StaticCacheKey = tuple[
    int,
    int,
    int,
    int,
    int,
    str,
    int,
    int,
    float,
    TableViewMode,
    bool,
    bool,
    str,
    frozenset[tuple[int, int]],
]


def live_badge_presentation(
    tbl: TableDef,
    sync_state: LiveSyncState,
    theme: ThemeTokens,
    *,
    is_modified: bool = False,
    live_armed: bool = False,
) -> tuple[str, str, str]:
    """Return ``(label, accent_hex, tooltip)`` for a table/param live-tuning badge."""
    meta = tbl.live_tuning
    is_live = bool(meta is not None and meta.is_live_tunable)
    cap = meta.mode if meta is not None else "flash_only"
    if not is_live:
        if (is_modified and live_armed) or sync_state == LiveSyncState.FAILED:
            return (
                "LOCAL ONLY",
                theme.amber,
                "Edited locally in ROM buffer only (not written to ECU RAM; flash ROM to apply)",
            )
        return ("FLASH-ONLY", theme.muted, "Flash-only: changes require flashing ROM to ECU")
    if sync_state == LiveSyncState.FAILED:
        accent = "#ef4444" if theme.is_dark else "#dc2626"
        return ("FAILED", accent, f"Live sync FAILED ({cap})")
    if sync_state == LiveSyncState.PENDING:
        accent = "#f59e0b" if theme.is_dark else "#b45309"
        return ("PENDING", accent, f"Live RAM write pending ({cap})")
    if sync_state == LiveSyncState.SYNCED:
        accent = "#22c55e" if theme.is_dark else "#15803d"
        return ("SYNCED", accent, f"Synced to ECU live RAM ({cap})")
    return ("LIVE", theme.cyan, f"Live tunable in ECU RAM ({cap})")


def classify_nudge_key(event: QKeyEvent) -> tuple[int, bool] | None:
    """Classify table/curve/surface nudge shortcuts into ``(steps, coarse)``.

    - Plain ``-`` / Numpad ``-`` -> ``(-1, False)`` (fine decrement)
    - ``Shift+-`` / ``_`` / ``Shift+Numpad -`` -> ``(-1, True)`` (coarse decrement)
    - Plain ``=`` / Numpad ``+`` / unshifted ``+`` -> ``(+1, False)`` (fine increment)
    - ``Shift+=`` / ``Shift++`` / ``Shift+Numpad +`` -> ``(+1, True)`` (coarse increment)
    - ``PageUp`` / ``PageDown`` -> ``(+1, True)`` / ``(-1, True)``
    """
    mods = event.modifiers()
    if mods & (
        Qt.KeyboardModifier.ControlModifier
        | Qt.KeyboardModifier.MetaModifier
        | Qt.KeyboardModifier.AltModifier
    ):
        return None
    key = event.key()
    shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
    if key == Qt.Key.Key_PageUp:
        return (1, True)
    if key == Qt.Key.Key_PageDown:
        return (-1, True)
    if key in (Qt.Key.Key_Equal, Qt.Key.Key_Plus):
        return (1, shift)
    if key in (Qt.Key.Key_Minus, Qt.Key.Key_Underscore):
        return (-1, shift or key == Qt.Key.Key_Underscore)
    return None


class _RomTableCanvasBase(QWidget):
    """State, geometry, selection, and table-op foundation for ``_RomTableCanvas``."""

    selection_changed = Signal()
    edited = Signal()
    math_requested = Signal(str)
    axis_setup_requested = Signal()
    view_toggle_requested = Signal()
    view_mode_requested = Signal(str)
    projection_requested = Signal(str)
    overlay_changed = Signal()

    def __init__(  # noqa: PLR0913
        self,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        table_id: str,
        parent: QWidget | None = None,
        *,
        cell_live_state_fn: Callable[[int], LiveSyncState] | None = None,
        get_dialogs: Callable[[], DialogService] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._get_session = get_session
        self._get_tracker = get_tracker
        self._cell_live_state_fn: Callable[[int], LiveSyncState] | None = cell_live_state_fn
        self._live_tuning_active: bool = True
        self._get_dialogs: Callable[[], DialogService] | None = get_dialogs
        self._table_id = table_id
        self._theme: ThemeTokens = DARK_THEME
        self._view_mode: TableViewMode = "current"
        self._overlay_mode: str = "hits"
        self._gradient: bool = True
        self._reverse_y: bool = False
        self._crosshair: bool = True
        self._snake_trail: bool = True
        self._hit_mode: str = "hits"  # "hits" | "avg" | "off"
        self._projection: str = "iso"

        self._anchor: tuple[int, int] = (0, 0)
        self._cursor: tuple[int, int] = (0, 0)
        self._selected: set[tuple[int, int]] = {(0, 0)}
        self._selecting = False
        self._rail_w = float(max(20, scaled_px(20)))
        self._header_w = float(max(46, scaled_px(46)))
        self._header_h = float(max(20, scaled_px(20)))

        self._static_pixmap: QPixmap | None = None
        self._static_key: _StaticCacheKey | None = None
        self._heat_flags: list[list[bool]] = []

        self._y_help_btn = QPushButton("?", self)
        self._y_help_btn.setObjectName("HelpBadgeBtn")
        btn_s = scaled_px(16)
        self._y_help_btn.setFixedSize(btn_s, btn_s)
        self._y_help_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._y_help_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._y_help_btn.clicked.connect(self._show_y_axis_help)
        self._y_help_btn.hide()

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setMinimumHeight(80)

    @property
    def gradient_enabled(self) -> bool:
        return self._gradient

    @property
    def reverse_y_enabled(self) -> bool:
        return self._reverse_y

    @property
    def crosshair_enabled(self) -> bool:
        return self._crosshair

    @property
    def snake_trail_enabled(self) -> bool:
        return self._snake_trail

    @property
    def hit_mode(self) -> str:
        return self._hit_mode

    @property
    def projection_mode(self) -> str:
        return self._projection

    @property
    def view_mode(self) -> TableViewMode:
        return self._view_mode

    def clamp_selection(self) -> set[tuple[int, int]]:
        return self._clamp_selection()

    def invalidate_static(self) -> None:
        self._invalidate_static()

    @property
    def selected_cells(self) -> list[tuple[int, int]]:
        return sorted(self._selected)

    @property
    def cursor_cell(self) -> tuple[int, int]:
        return self._cursor

    def preferred_size(self) -> tuple[int, int]:
        """Return comfortable minimum pixel dimensions for overscroll table mode."""
        tbl = self._table_def()
        if tbl is None:
            return (320, 180)
        left = int(self._rail_w + self._header_w) if tbl.is_3d else 4
        top = int(self._header_h)
        min_cell_w = 44 if tbl.is_3d else 48
        min_cell_h = 22 if tbl.is_3d else 28
        return (left + tbl.cols * min_cell_w + 2, top + tbl.rows * min_cell_h + 2)

    def y_axis_tooltip(self) -> str:
        tbl = self._table_def()
        if tbl is None or tbl.y_axis is None:
            return ""
        ax = tbl.y_axis
        session = self._get_session()
        y_sc = session.active_axis_scaling(tbl.id, "y") if session is not None else ax.scaling
        parts = [f"Y Axis: {ax.name}" + (f" ({y_sc.units})" if y_sc.units else "")]
        if ax.description:
            parts.append(textwrap.fill(ax.description, width=64))
        if ax.address is not None:
            y_addr = f"ROM 0x{ax.address:06X}"
            if ax.mirrors:
                y_addr += " + " + ", ".join(f"0x{m:06X}" for m in ax.mirrors)
            parts.append(f"{y_addr} \u00b7 {ax.length} breakpoints ({ax.storage_type})")
        else:
            parts.append(f"Static axis \u00b7 {ax.length} breakpoints")
        tracker = self._get_tracker()
        binding = tracker.binding_for(tbl.id)
        if binding.y_channel is not None and binding.y_channel:
            parts.append(f"Live channel: {binding.y_channel}")
        return "\n".join(parts)

    def event(self, ev: QEvent) -> bool:
        return super().event(ev)

    def _invalidate_static(self) -> None:
        self._static_key = None

    def _show_y_axis_help(self) -> None:
        tip = self.y_axis_tooltip()
        if tip:
            show_help_popover(self._y_help_btn, tip, theme=self._theme)

    def _sync_y_help_btn(self) -> None:
        tbl = self._table_def()
        if tbl is None or not tbl.is_3d or tbl.y_axis is None:
            self._y_help_btn.hide()
            return
        btn_s = scaled_px(16)
        self._y_help_btn.setFixedSize(btn_s, btn_s)
        x = max(1, round((self._rail_w - btn_s) * 0.5))
        y = max(1, round((self._header_h - btn_s) * 0.5))
        self._y_help_btn.move(x, y)
        self._y_help_btn.setAccessibleDescription(self.y_axis_tooltip())
        self._y_help_btn.show()
        self._y_help_btn.raise_()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_y_help_btn()

    def set_table_id(self, table_id: str) -> None:
        self._table_id = table_id
        self._anchor = (0, 0)
        self._cursor = (0, 0)
        self._selected = {(0, 0)}
        self._invalidate_static()
        self._sync_y_help_btn()
        self.update()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._rail_w = float(max(20, scaled_px(20)))
        self._header_w = float(max(46, scaled_px(46)))
        self._header_h = float(max(20, scaled_px(20)))
        self._y_help_btn.setStyleSheet("")
        self._sync_y_help_btn()
        self._invalidate_static()
        self.update()

    def set_cell_live_state_fn(self, fn: Callable[[int], LiveSyncState] | None) -> None:
        self._cell_live_state_fn = fn
        self.update()

    def set_live_tuning_active(self, *, active: bool) -> None:
        flag = bool(active)
        if flag != self._live_tuning_active:
            self._live_tuning_active = flag
            self.update()

    def _cell_live_state(self, tbl: TableDef, row: int, col: int) -> LiveSyncState:
        fn = self._cell_live_state_fn
        if not self._live_tuning_active or fn is None:
            return LiveSyncState.IDLE
        width = max(1, tbl.element_width)
        rel = tbl.storage_index(row, col) * width
        has_pending = False
        has_synced = False
        for base in tbl.all_addresses:
            for b in range(width):
                st = fn(base + rel + b)
                if st == LiveSyncState.FAILED:
                    return LiveSyncState.FAILED
                if st == LiveSyncState.PENDING:
                    has_pending = True
                elif st == LiveSyncState.SYNCED:
                    has_synced = True
        if has_pending:
            return LiveSyncState.PENDING
        if has_synced:
            return LiveSyncState.SYNCED
        return LiveSyncState.IDLE

    def set_view_mode(self, mode: TableViewMode) -> None:
        self._view_mode = mode
        self._invalidate_static()
        self.update()

    def set_projection_state(self, proj: str) -> None:
        self._projection = "iso" if proj == "iso" else "persp"

    def set_overlay_mode(self, mode: str) -> None:
        self._overlay_mode = mode
        if mode == "off":
            self._crosshair = False
            self._snake_trail = False
            self._hit_mode = "off"
        elif mode == "live":
            self._crosshair = True
            self._snake_trail = True
            self._hit_mode = "off"
        elif mode == "hits":
            self._crosshair = True
            self._snake_trail = True
            self._hit_mode = "hits"
        elif mode == "avg":
            self._crosshair = True
            self._snake_trail = True
            self._hit_mode = "avg"
        self.overlay_changed.emit()
        self.update()

    def set_gradient(self, enabled: bool) -> None:  # noqa: FBT001
        self._gradient = bool(enabled)
        self._invalidate_static()
        self.overlay_changed.emit()
        self.update()

    def set_reverse_y(self, enabled: bool) -> None:  # noqa: FBT001
        self._reverse_y = bool(enabled)
        self._invalidate_static()
        self.overlay_changed.emit()
        self.update()

    def set_crosshair(self, enabled: bool) -> None:  # noqa: FBT001
        self._crosshair = bool(enabled)
        self.overlay_changed.emit()
        self.update()

    def set_snake_trail(self, enabled: bool) -> None:  # noqa: FBT001
        self._snake_trail = bool(enabled)
        self.overlay_changed.emit()
        self.update()

    def set_hit_mode(self, mode: str) -> None:
        self._hit_mode = mode if mode in ("hits", "avg", "off") else "hits"
        self.overlay_changed.emit()
        self.update()

    def _table_def(self) -> TableDef | None:
        session = self._get_session()
        if session is None or not self._table_id:
            return None
        try:
            return session.table(self._table_id)
        except KeyError:
            return None

    def _disp_row(self, logical_r: int, rows: int, *, is_3d: bool) -> int:
        if is_3d and self._reverse_y:
            return (rows - 1) - logical_r
        return logical_r

    def _disp_row_f(self, fy: float, rows: int, *, is_3d: bool) -> float:
        if is_3d and self._reverse_y:
            return float(rows - 1) - fy
        return fy

    def _grid_geometry(self, tbl: TableDef) -> tuple[float, float, float, float]:
        left = (self._rail_w + self._header_w) if tbl.is_3d else 4.0
        top = self._header_h
        avail_w = max(20.0, self.width() - left - 1.0)
        avail_h = max(20.0, self.height() - top - 1.0)
        cell_w = avail_w / max(1, tbl.cols)
        cell_h = avail_h / max(1, tbl.rows)
        return left, top, cell_w, cell_h

    def _cell_at(self, pos: QPoint) -> tuple[int, int] | None:
        tbl = self._table_def()
        if tbl is None:
            return None
        left, top, cell_w, cell_h = self._grid_geometry(tbl)
        if pos.x() < left or pos.y() < top:
            return None
        c = int((pos.x() - left) / cell_w)
        disp_r = int((pos.y() - top) / cell_h)
        if 0 <= disp_r < tbl.rows and 0 <= c < tbl.cols:
            r = (tbl.rows - 1 - disp_r) if (tbl.is_3d and self._reverse_y) else disp_r
            return (r, c)
        return None

    def _set_rect_selection(self, a: tuple[int, int], b: tuple[int, int]) -> None:
        r0, r1 = min(a[0], b[0]), max(a[0], b[0])
        c0, c1 = min(a[1], b[1]), max(a[1], b[1])
        self._selected = {(r, c) for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)}
        self._cursor = b
        self._invalidate_static()
        self.selection_changed.emit()
        self.update()

    def _clamp_selection(self, tbl: TableDef | None = None) -> set[tuple[int, int]]:
        if tbl is None:
            tbl = self._table_def()
        if tbl is None:
            return set()
        valid = {(r, c) for r, c in self._selected if 0 <= r < tbl.rows and 0 <= c < tbl.cols}
        if not valid:
            valid = {(0, 0)}
        if valid != self._selected:
            self._selected = valid
        ar, ac = self._anchor
        if not (0 <= ar < tbl.rows and 0 <= ac < tbl.cols):
            self._anchor = min(valid)
        cr, cc = self._cursor
        if not (0 <= cr < tbl.rows and 0 <= cc < tbl.cols):
            self._cursor = self._anchor
        return valid

    def select_cells(
        self,
        cells: list[tuple[int, int]] | set[tuple[int, int]],
        *,
        anchor: tuple[int, int] | None = None,
    ) -> None:
        tbl = self._table_def()
        if tbl is not None:
            cleaned = {(r, c) for r, c in cells if 0 <= r < tbl.rows and 0 <= c < tbl.cols}
        else:
            cleaned = set(cells)
        if not cleaned:
            return
        self._selected = cleaned
        if anchor is not None and anchor in cleaned:
            self._anchor = anchor
            self._cursor = anchor
        else:
            first = min(cleaned)
            self._anchor = first
            self._cursor = first
        self._invalidate_static()
        self.selection_changed.emit()
        self.update()

    def _after_edit(self) -> None:
        self._invalidate_static()
        self.edited.emit()
        self.update()

    def _ensure_editable_view(self) -> bool:
        if self._view_mode != "current":
            push_window_toast(self, "Switch to Current view to edit cells")
            return False
        return True

    def _copy_tsv(self) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        try:
            text = copy_selection_tsv(
                session,
                tbl.id,
                self._clamp_selection(tbl),
                mode=self._view_mode,
            )
        except (KeyError, ValueError, IndexError):
            return
        if text:
            QApplication.clipboard().setText(text)

    def _paste_tsv(self) -> None:
        if not self._ensure_editable_view():
            return
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        sel = self._clamp_selection(tbl)
        top_left = (min(r for r, _c in sel), min(c for _r, c in sel)) if sel else self._anchor
        text = QApplication.clipboard().text()
        if not text:
            return
        try:
            if paste_selection_tsv(session, tbl.id, top_left, text) > 0:
                self._after_edit()
        except (KeyError, ValueError, ZeroDivisionError, IndexError, OverflowError) as exc:
            push_window_toast(self, f"Paste failed: {exc}")

    def _export_csv(self) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        base_dir = window_dialog_dir(self, "export_csv")
        safe_stem = (
            "".join("_" if ch in '/\\:*?"<>|\x00' else ch for ch in tbl.name)
            .replace(" ", "_")
            .strip("._")
            or tbl.id
        )
        default_name = f"{safe_stem}.csv"
        initial = str(Path(base_dir) / default_name) if base_dir else default_name
        dialogs = (
            self._get_dialogs() if self._get_dialogs is not None else resolve_dialog_service(self)
        )
        chosen, _ = dialogs.save_file(
            self,
            f"Export {tbl.name} as CSV",
            initial,
            "CSV (*.csv)",
        )
        if chosen:
            remember_window_dialog_dir(self, "export_csv", chosen)
            try:
                Path(chosen).write_text(export_table_csv(session, tbl.id), encoding="utf-8")
            except (OSError, ValueError, IndexError, KeyError) as exc:
                push_window_toast(self, f"CSV export failed: {exc}")

    def _run_op(self, fn: Callable[[RomSession, str, set[tuple[int, int]]], object]) -> None:
        if not self._ensure_editable_view():
            return
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        try:
            if fn(session, tbl.id, self._clamp_selection(tbl)):
                self._after_edit()
        except (KeyError, ValueError, ZeroDivisionError, IndexError) as exc:
            push_window_toast(self, f"Edit failed: {exc}")

    def _run_session_bool(self, fn: Callable[[], bool]) -> None:
        if not self._ensure_editable_view():
            return
        with contextlib.suppress(KeyError, ValueError, IndexError):
            if fn():
                self._after_edit()
