"""Pure QPainter 3D/2D heatmap table canvas with static-layer QPixmap cache and table context menu."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QPushButton, QWidget

from nulz.qt_ui.rom.heatmap import (
    delta_color,
    heatmap_color,
    rom_mono_font,
)
from nulz.qt_ui.rom.help_popover import show_help_popover
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from nulz.rom.defs import ScalingDef, TableDef
from nulz.rom.engine import RomSession
from nulz.rom.live_tuning import LiveSyncState
from nulz.rom.ops import (
    TableViewMode,
    compute_view_matrix,
    copy_selection_tsv,
    export_table_csv,
    extrapolate_horizontal,
    extrapolate_vertical,
    interpolate_2d,
    interpolate_horizontal,
    interpolate_vertical,
    nudge_selection,
    paste_selection_tsv,
    smooth_selection,
)
from nulz.rom.tracker import (
    TRAIL_LENGTH_CHOICES,
    MapTrackingState,
    RomLiveTracker,
)

LIVE_SYNC_INDICATOR_COLORS: dict[LiveSyncState, str] = {
    LiveSyncState.PENDING: "#f59e0b",
    LiveSyncState.SYNCED: "#22c55e",
    LiveSyncState.FAILED: "#ef4444",
}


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
    cap = meta.capability if meta is not None else "flash_only"
    if not is_live:
        if (is_modified and live_armed) or sync_state == LiveSyncState.FAILED:
            return (
                "LOCAL ONLY",
                theme.muted,
                "Edited locally only (flash-only table; requires flashing ROM to apply to ECU)",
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


class _RomTableCanvas(QWidget):
    """Pure QPainter 3D/2D heatmap table with static-layer cache, keyboard editing, and live overlay."""

    selection_changed = Signal()
    edited = Signal()
    math_requested = Signal(str)
    axis_setup_requested = Signal()
    view_toggle_requested = Signal()
    projection_requested = Signal(str)
    overlay_changed = Signal()

    def __init__(
        self,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        table_id: str,
        parent: QWidget | None = None,
        *,
        cell_live_state_fn: Callable[[int], LiveSyncState] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._get_session = get_session
        self._get_tracker = get_tracker
        self._cell_live_state_fn: Callable[[int], LiveSyncState] | None = cell_live_state_fn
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
        self._static_key: tuple | None = None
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
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._open_context_menu)
        self.setMinimumHeight(80)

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
        import textwrap

        tbl = self._table_def()
        if tbl is None or tbl.y_axis is None:
            return ""
        ax = tbl.y_axis
        session = self._get_session()
        y_sc = (
            session.active_axis_scaling(tbl.id, "y")
            if session is not None
            else ax.scaling
        )
        parts = [f"Y Axis: {ax.name}" + (f" ({y_sc.units})" if y_sc.units else "")]
        ax_desc = getattr(ax, "description", "")
        if ax_desc:
            parts.append(textwrap.fill(ax_desc, width=64))
        if ax.address is not None:
            y_addr = f"ROM 0x{ax.address:06X}"
            if ax.mirrors:
                y_addr += " + " + ", ".join(f"0x{m:06X}" for m in ax.mirrors)
            parts.append(f"{y_addr} \u00b7 {ax.length} breakpoints ({ax.storage_type})")
        else:
            parts.append(f"Static axis \u00b7 {ax.length} breakpoints")
        tracker = self._get_tracker()
        if tracker is not None:
            binding = tracker.binding_for(tbl.id)
            if binding.y_channel:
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
        x = max(1, int(round((self._rail_w - btn_s) * 0.5)))
        y = max(1, int(round((self._header_h - btn_s) * 0.5)))
        self._y_help_btn.move(x, y)
        self._y_help_btn.setAccessibleDescription(self.y_axis_tooltip())
        self._y_help_btn.show()
        self._y_help_btn.raise_()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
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

    def set_cell_live_state_fn(
        self, fn: Callable[[int], LiveSyncState] | None
    ) -> None:
        self._cell_live_state_fn = fn
        self.update()

    def _cell_live_state(self, tbl: TableDef, row: int, col: int) -> LiveSyncState:
        fn = self._cell_live_state_fn
        if fn is None:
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

    def set_gradient(self, enabled: bool) -> None:
        self._gradient = bool(enabled)
        self._invalidate_static()
        self.overlay_changed.emit()
        self.update()

    def set_reverse_y(self, enabled: bool) -> None:
        self._reverse_y = bool(enabled)
        self._invalidate_static()
        self.overlay_changed.emit()
        self.update()

    def set_crosshair(self, enabled: bool) -> None:
        self._crosshair = bool(enabled)
        self.overlay_changed.emit()
        self.update()

    def set_snake_trail(self, enabled: bool) -> None:
        self._snake_trail = bool(enabled)
        self.overlay_changed.emit()
        self.update()

    def set_hit_mode(self, mode: str) -> None:
        self._hit_mode = mode if mode in ("hits", "avg", "off") else "hits"
        self.overlay_changed.emit()
        self.update()

    @property
    def selected_cells(self) -> list[tuple[int, int]]:
        return sorted(self._selected)

    @property
    def cursor_cell(self) -> tuple[int, int]:
        return self._cursor

    def _table_def(self) -> TableDef | None:
        session = self._get_session()
        if session is None or not self._table_id:
            return None
        try:
            return session.table(self._table_id)
        except KeyError:
            return None

    def _disp_row(self, logical_r: int, rows: int, is_3d: bool) -> int:
        if is_3d and self._reverse_y:
            return (rows - 1) - logical_r
        return logical_r

    def _disp_row_f(self, fy: float, rows: int, is_3d: bool) -> float:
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
        self._selected = {
            (r, c) for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)
        }
        self._cursor = b
        self._invalidate_static()
        self.selection_changed.emit()
        self.update()

    def _clamp_selection(self, tbl: TableDef | None = None) -> set[tuple[int, int]]:
        if tbl is None:
            tbl = self._table_def()
        if tbl is None:
            return set()
        valid = {
            (r, c)
            for r, c in self._selected
            if 0 <= r < tbl.rows and 0 <= c < tbl.cols
        }
        if not valid:
            valid = {(0, 0)}
        if valid != self._selected:
            self._selected = valid
        ar, ac = self._anchor
        if not (0 <= ar < tbl.rows and 0 <= ac < tbl.cols):
            self._anchor = sorted(valid)[0]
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
            cleaned = {
                (r, c) for r, c in cells if 0 <= r < tbl.rows and 0 <= c < tbl.cols
            }
        else:
            cleaned = set(cells)
        if not cleaned:
            return
        self._selected = cleaned
        if anchor is not None and anchor in cleaned:
            self._anchor = anchor
            self._cursor = anchor
        else:
            first = sorted(cleaned)[0]
            self._anchor = first
            self._cursor = first
        self._invalidate_static()
        self.selection_changed.emit()
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            cell = self._cell_at(event.position().toPoint())
            if cell is not None:
                self.setFocus()
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self._set_rect_selection(self._anchor, cell)
                else:
                    self._anchor = cell
                    self._selecting = True
                    self._set_rect_selection(cell, cell)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._selecting and (event.buttons() & Qt.MouseButton.LeftButton):
            cell = self._cell_at(event.position().toPoint())
            if cell is not None:
                self._set_rect_selection(self._anchor, cell)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._selecting:
            self._selecting = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            cell = self._cell_at(event.position().toPoint())
            if cell is not None:
                self.math_requested.emit("")
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            super().keyPressEvent(event)
            return

        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier))
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)

        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            step_r = -1 if key == Qt.Key.Key_Up else 1 if key == Qt.Key.Key_Down else 0
            if tbl.is_3d and self._reverse_y:
                step_r = -step_r
            dc = -1 if key == Qt.Key.Key_Left else 1 if key == Qt.Key.Key_Right else 0
            nr = max(0, min(tbl.rows - 1, self._cursor[0] + step_r))
            nc = max(0, min(tbl.cols - 1, self._cursor[1] + dc))
            if shift:
                self._set_rect_selection(self._anchor, (nr, nc))
            else:
                self._anchor = (nr, nc)
                self._set_rect_selection((nr, nc), (nr, nc))
            event.accept()
            return

        if ctrl and key == Qt.Key.Key_A:
            self._anchor = (0, 0)
            self._set_rect_selection((0, 0), (tbl.rows - 1, tbl.cols - 1))
            event.accept()
            return

        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F2):
            self.math_requested.emit("")
            event.accept()
            return
        nudge = classify_nudge_key(event)
        if nudge is not None:
            steps, coarse = nudge
            self._run_op(
                lambda s, tid, cells, st=steps, co=coarse: nudge_selection(
                    s, tid, cells, steps=st, coarse=co
                )
            )
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_C:
            self._copy_tsv()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_V:
            self._paste_tsv()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_Z:
            if shift:
                if session.redo() is not None:
                    self._after_edit()
            elif session.undo() is not None:
                self._after_edit()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_Y:
            if session.redo() is not None:
                self._after_edit()
            event.accept()
            return
        if not ctrl and not alt:
            typed = event.text()
            if typed and len(typed) == 1 and (typed.isdigit() or typed in (".", "*", "/", "%")):
                self.math_requested.emit(typed)
                event.accept()
                return
        if not ctrl and key == Qt.Key.Key_H:
            if len(self._selected) > 1:
                self._run_op(interpolate_horizontal)
            else:
                self.set_gradient(not self._gradient)
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_V:
            self._run_op(interpolate_vertical)
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_B:
            self._run_op(interpolate_2d)
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_K:
            if len(self._selected) > 1:
                self._run_op(smooth_selection)
            else:
                self.view_toggle_requested.emit()
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_O:
            if len(self._selected) > 1:
                self._run_op(smooth_selection)
            elif session.undo_short_term(tbl.id):
                self._after_edit()
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_U:
            try:
                if session.revert_selection(tbl.id, self._clamp_selection(tbl)):
                    self._after_edit()
            except (KeyError, ValueError, IndexError):
                pass
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_X:
            if shift:
                try:
                    if session.revert_selection(tbl.id, self._clamp_selection(tbl)):
                        self._after_edit()
                except (KeyError, ValueError, IndexError):
                    pass
            else:
                self.axis_setup_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def _after_edit(self) -> None:
        self._invalidate_static()
        self.edited.emit()
        self.update()

    def _copy_tsv(self) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        try:
            text = copy_selection_tsv(session, tbl.id, self._clamp_selection(tbl))
        except (KeyError, ValueError, IndexError):
            return
        if text:
            QApplication.clipboard().setText(text)

    def _paste_tsv(self) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        sel = self._clamp_selection(tbl)
        top_left = (
            (min(r for r, _c in sel), min(c for _r, c in sel))
            if sel
            else self._anchor
        )
        text = QApplication.clipboard().text()
        if not text:
            return
        try:
            if paste_selection_tsv(session, tbl.id, top_left, text) > 0:
                self._after_edit()
        except (KeyError, ValueError, ZeroDivisionError, IndexError, OverflowError) as exc:
            win = self.window()
            if hasattr(win, "toasts"):
                win.toasts.push(f"Paste failed: {exc}")

    def _export_csv(self) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        win = self.window()
        base_dir = win.dialog_dir("export_csv") if hasattr(win, "dialog_dir") else ""
        safe_stem = "".join(
            "_" if ch in '/\\:*?"<>|\x00' else ch for ch in tbl.name
        ).replace(" ", "_").strip("._") or tbl.id
        default_name = f"{safe_stem}.csv"
        initial = str(Path(base_dir) / default_name) if base_dir else default_name
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            f"Export {tbl.name} as CSV",
            initial,
            "CSV (*.csv)",
        )
        if chosen:
            if hasattr(win, "remember_dialog_dir"):
                win.remember_dialog_dir("export_csv", chosen)
            try:
                Path(chosen).write_text(export_table_csv(session, tbl.id), encoding="utf-8")
            except (OSError, ValueError, IndexError, KeyError) as exc:
                if hasattr(win, "toasts"):
                    win.toasts.push(f"CSV export failed: {exc}")

    def _open_context_menu(self, pos: QPoint) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        tracker = self._get_tracker()
        multi = len(self._selected) > 1
        menu = QMenu(self)

        menu.addAction("Edit Value...\tEnter", lambda: self.math_requested.emit(""))
        undo_st = menu.addAction(
            "Undo Short Term Changes",
            lambda: self._run_session_bool(lambda: session.undo_short_term(tbl.id)),
        )
        undo_st.setEnabled(session.has_short_term_baseline(tbl.id))
        menu.addAction(
            "Revert Selected to Stock\tU",
            lambda: self._run_session_bool(lambda: session.revert_selection(tbl.id, self._selected)),
        )
        menu.addAction(
            "Revert Entire Table to Stock",
            lambda: self._run_session_bool(lambda: session.revert_table(tbl.id)),
        )

        menu.addSeparator()
        for label, fn in (
            ("Smooth Selection\tO", smooth_selection),
            ("Interpolate Horizontal\tH", interpolate_horizontal),
        ):
            act = menu.addAction(label, lambda f=fn: self._run_op(f))
            act.setEnabled(multi)
        if tbl.is_3d:
            for label, fn in (
                ("Interpolate Vertical\tV", interpolate_vertical),
                ("Interpolate 2D Bilinear\tB", interpolate_2d),
            ):
                act = menu.addAction(label, lambda f=fn: self._run_op(f))
                act.setEnabled(multi)
        ext_menu = menu.addMenu("Extrapolate")
        ext_menu.addAction("Extrapolate Horizontal", lambda: self._run_op(extrapolate_horizontal))
        if tbl.is_3d:
            ext_menu.addAction("Extrapolate Vertical", lambda: self._run_op(extrapolate_vertical))

        menu.addSeparator()
        menu.addAction("Axis Setup...\tX", self.axis_setup_requested.emit)
        if tbl.is_3d:
            grad_act = menu.addAction("Colour Gradient Visible\tH")
            grad_act.setCheckable(True)
            grad_act.setChecked(self._gradient)
            grad_act.triggered.connect(lambda checked=False: self.set_gradient(bool(checked)))

            rev_act = menu.addAction("Reverse Load Axis")
            rev_act.setCheckable(True)
            rev_act.setChecked(self._reverse_y)
            rev_act.triggered.connect(lambda checked=False: self.set_reverse_y(bool(checked)))

        menu.addSeparator()
        cross_act = menu.addAction("Logged Value Cross Hairs")
        cross_act.setCheckable(True)
        cross_act.setChecked(self._crosshair)
        cross_act.triggered.connect(lambda checked=False: self.set_crosshair(bool(checked)))

        trail_act = menu.addAction(f"Snake Trail ({tracker.trail_length} pts)")
        trail_act.setCheckable(True)
        trail_act.setChecked(self._snake_trail)
        trail_act.triggered.connect(lambda checked=False: self.set_snake_trail(bool(checked)))

        tlen_menu = menu.addMenu("Trail Length")
        for n_pts in TRAIL_LENGTH_CHOICES:
            ta = tlen_menu.addAction(f"{n_pts} pts")
            ta.setCheckable(True)
            ta.setChecked(tracker.trail_length == n_pts)
            ta.triggered.connect(
                lambda _c=False, n=n_pts: (tracker.set_trail_length(n), self.update())
            )
        menu.addAction(
            "Clear Snake Trail",
            lambda: (tracker.reset(tbl.id, scope="trail"), self.update()),
        )

        hit_menu = menu.addMenu("Hit Overlay")
        for hm_key, hm_lbl in (("off", "Off"), ("hits", "Hit Count"), ("avg", "Avg Log")):
            ha = hit_menu.addAction(hm_lbl)
            ha.setCheckable(True)
            ha.setChecked(self._hit_mode == hm_key)
            ha.triggered.connect(lambda _c=False, m=hm_key: self.set_hit_mode(m))
        menu.addAction(
            "Reset Hit Count",
            lambda: (tracker.reset(tbl.id, scope="hits"), self.update()),
        )

        menu.addSeparator()
        if tbl.is_3d:
            proj_menu = menu.addMenu("3D Projection")
            for pk, pl in (("persp", "Perspective"), ("iso", "Isometric")):
                pa = proj_menu.addAction(pl)
                pa.setCheckable(True)
                pa.setChecked(self._projection == pk)
                pa.triggered.connect(
                    lambda _c=False, p=pk: (self.set_projection_state(p), self.projection_requested.emit(p))
                )
        menu.addAction("Switch to Graphic View\tK", self.view_toggle_requested.emit)

        menu.addSeparator()
        menu.addAction("Copy TSV\tCtrl+C", self._copy_tsv)
        menu.addAction("Paste TSV\tCtrl+V", self._paste_tsv)
        menu.addAction("Export Table CSV...", self._export_csv)

        agent_plugin = getattr(self.window(), "agent_plugin", None)
        if agent_plugin is not None:
            menu.addSeparator()
            sel_cells = list(self.selected_cells)

            def _attach_rom(cells_arg=sel_cells) -> None:
                from nulz.qt_ui.agent.element_picker import build_rom_attachment

                att = build_rom_attachment(
                    self.window(), tbl.id, cells=cells_arg if cells_arg else None
                )
                if att is not None:
                    agent_plugin.attach_to_chat(att)

            lbl = (
                f"Attach Selected Cells ({len(sel_cells)}) to AI Chat"
                if sel_cells
                else "Attach Table to AI Chat"
            )
            menu.addAction(lbl, _attach_rom)

        menu.exec(self.mapToGlobal(pos))

    def _run_op(self, fn) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        try:
            if fn(session, tbl.id, self._clamp_selection(tbl)):
                self._after_edit()
        except (KeyError, ValueError, ZeroDivisionError, IndexError) as exc:
            win = self.window()
            if hasattr(win, "toasts"):
                win.toasts.push(f"Edit failed: {exc}")

    def _run_session_bool(self, fn: Callable[[], bool]) -> None:
        try:
            if fn():
                self._after_edit()
        except (KeyError, ValueError, IndexError):
            pass

    def _ensure_static_pixmap(
        self, session: RomSession, tbl: TableDef
    ) -> QPixmap:
        w, h = max(1, self.width()), max(1, self.height())
        dpr = max(1.0, float(self.devicePixelRatioF()))
        sel_key = frozenset(self._selected)
        cmp_sess = session.compare_session
        key = (
            id(session),
            session.revision,
            id(cmp_sess) if cmp_sess is not None else 0,
            cmp_sess.revision if cmp_sess is not None else -1,
            id(session.compare_bytes) if session.compare_bytes is not None else 0,
            tbl.id,
            w,
            h,
            dpr,
            self._view_mode,
            self._gradient,
            self._reverse_y,
            self._theme.name,
            sel_key,
        )
        if self._static_pixmap is not None and self._static_key == key:
            return self._static_pixmap

        pix = QPixmap(int(round(w * dpr)), int(round(h * dpr)))
        pix.setDevicePixelRatio(dpr)
        t = self._theme
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(QRectF(0, 0, w, h), QColor(t.bg))

        self._clamp_selection(tbl)
        left, top, cell_w, cell_h = self._grid_geometry(tbl)
        rail_w = self._rail_w if tbl.is_3d else 0.0
        try:
            matrix = (
                session.read_table_matrix_cached(tbl.id)
                if self._view_mode == "current"
                else compute_view_matrix(session, tbl.id, self._view_mode)
            )
            x_vals = session.read_axis_values_cached(tbl.id, "x")
            y_vals = session.read_axis_values_cached(tbl.id, "y") if tbl.is_3d else ()
        except (ValueError, IndexError) as exc:
            p.setPen(QColor(t.muted))
            p.drawText(QRectF(0, 0, w, h), Qt.AlignmentFlag.AlignCenter, f"Cannot render table: {exc}")
            p.end()
            self._static_pixmap = pix
            self._static_key = key
            return pix
        scaling = session.active_scaling(tbl.id)
        x_scaling = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
        y_scaling = session.active_axis_scaling(tbl.id, "y") if tbl.y_axis is not None else None
        modified = session._modified_cells_cached(tbl.id)

        finite_vals = [
            v for row in matrix for v in row if v is not None and math.isfinite(v)
        ]
        vmin = min(finite_vals) if finite_vals else 0.0
        vmax = max(finite_vals) if finite_vals else 1.0
        vspan = (vmax - vmin) if abs(vmax - vmin) > 1e-9 else 1.0
        max_abs = max((abs(v) for v in finite_vals), default=1.0) or 1.0
        is_afr = (
            "afr" in tbl.name.lower()
            or "a/f" in tbl.name.lower()
            or scaling.units.strip() in (":1", "AFR")
        )
        ramp = "afr" if is_afr else "ign"

        sel_rows = {r for r, _c in self._selected}
        sel_cols = {c for _r, c in self._selected}

        axis_bg = QColor("#2e3238" if t.is_dark else "#e8ecf1")
        axis_sel_bg = QColor("#2b6fd6" if t.is_dark else "#0a5da8")
        axis_ink = QColor("#e4e4e4" if t.is_dark else "#141414")
        heat_ink = QColor("#101216")
        sel_ring = QColor("#388bff" if t.is_dark else "#0a5da8")
        mod_dot = QColor("#ff9f1c" if t.is_dark else "#b45309")
        grid_line = QColor("#22262c" if t.is_dark else "#c8ced6")

        if tbl.is_3d:
            p.fillRect(QRectF(0, 0, rail_w, h), QColor(t.bg))
            p.setPen(QPen(QColor(t.thin), 1.0))
            p.drawLine(QPointF(rail_w, 0), QPointF(rail_w, h))

            y_title = tbl.y_axis.name if (tbl.y_axis is not None and tbl.y_axis.name) else "Y"
            if y_scaling is not None and y_scaling.units:
                y_title = f"{y_title} ({y_scaling.units})"
            p.save()
            p.translate(rail_w * 0.5, top + (h - top) * 0.5)
            p.rotate(-90.0)
            p.setFont(rom_mono_font(scaled_px(9), bold=False))
            p.setPen(QColor(t.muted))
            p.drawText(
                QRectF(-(h - top) * 0.5, -rail_w * 0.5, h - top, rail_w),
                Qt.AlignmentFlag.AlignCenter,
                y_title,
            )
            p.restore()
            corner = QRectF(rail_w, 0, left - rail_w, top)
            p.fillRect(corner, axis_bg)
            p.setPen(QPen(grid_line, 0.8))
            p.drawRect(corner)
            p.setFont(rom_mono_font(scaled_px(9), bold=False))
            p.setPen(QColor(t.muted))
            p.drawText(
                corner,
                Qt.AlignmentFlag.AlignCenter,
                "\u2191" if self._reverse_y else "\u2193",
            )
        self._sync_y_help_btn()

        hdr_px = max(8, min(11, int(min(cell_h, cell_w * 0.34, 15) * 0.72)))
        p.setFont(rom_mono_font(hdr_px, bold=True))
        for c in range(tbl.cols):
            rect = QRectF(left + c * cell_w, 0, cell_w, top)
            is_sel_c = c in sel_cols
            p.fillRect(rect, axis_sel_bg if is_sel_c else axis_bg)
            p.setPen(QPen(grid_line, 0.8))
            p.drawRect(rect)
            xv = x_vals[c] if c < len(x_vals) else c
            label = (
                x_scaling.format_value(xv)
                if (x_scaling is not None and isinstance(xv, (int, float)))
                else str(xv)
            )
            p.setPen(QColor("#ffffff") if is_sel_c else axis_ink)
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)

        if tbl.is_3d:
            for r in range(tbl.rows):
                disp_r = self._disp_row(r, tbl.rows, True)
                rect = QRectF(rail_w, top + disp_r * cell_h, left - rail_w, cell_h)
                is_sel_r = r in sel_rows
                p.fillRect(rect, axis_sel_bg if is_sel_r else axis_bg)
                p.setPen(QPen(grid_line, 0.8))
                p.drawRect(rect)
                yv = y_vals[r] if r < len(y_vals) else r
                label = (
                    y_scaling.format_value(yv)
                    if (y_scaling is not None and isinstance(yv, (int, float)))
                    else str(yv)
                )
                p.setPen(QColor("#ffffff") if is_sel_r else axis_ink)
                p.drawText(
                    rect.adjusted(2, 0, -4, 0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                    label,
                )

        sample_txt = scaling.format_value(vmax) if finite_vals else "0"
        max_chars = max(3, len(sample_txt), len(scaling.format_value(vmin)) if finite_vals else 3)
        by_width = int((cell_w - 4.0) / (max_chars * 0.72))
        cell_px = max(7, min(11, int(cell_h * 0.62), by_width))
        cell_font = rom_mono_font(cell_px, bold=True)
        border_pen = QPen(grid_line, 0.7)
        sel_pen = QPen(sel_ring, 2.0)

        heat_flags: list[list[bool]] = [[False] * tbl.cols for _ in range(tbl.rows)]
        for r in range(tbl.rows):
            disp_r = self._disp_row(r, tbl.rows, tbl.is_3d)
            for c in range(tbl.cols):
                rect = QRectF(left + c * cell_w, top + disp_r * cell_h, cell_w, cell_h)
                val = matrix[r][c]
                use_heat_ink = False
                if val is None or not math.isfinite(val):
                    bg = QColor(t.cell)
                    txt = "--"
                elif self._view_mode in ("delta", "pct_diff"):
                    bg = delta_color(val, max_abs, t)
                    use_heat_ink = abs(val) >= 1e-6
                    txt = f"{val:+.1f}%" if self._view_mode == "pct_diff" else f"{val:+.2g}"
                else:
                    if self._gradient:
                        bg = heatmap_color((val - vmin) / vspan, t, ramp=ramp)
                        use_heat_ink = True
                    else:
                        bg = QColor(t.cell)
                    txt = scaling.format_value(val)
                heat_flags[r][c] = use_heat_ink

                p.fillRect(rect, bg)
                p.setPen(border_pen)
                p.drawRect(rect)

                p.setFont(cell_font)
                p.setPen(heat_ink if use_heat_ink else QColor(t.text))
                p.drawText(rect, Qt.AlignmentFlag.AlignCenter, txt)

                if (r, c) in modified:
                    tri = QPolygonF([
                        QPointF(rect.right(), rect.top()),
                        QPointF(rect.right() - 5.0, rect.top()),
                        QPointF(rect.right(), rect.top() + 5.0),
                    ])
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(mod_dot)
                    p.drawPolygon(tri)
                    p.setBrush(Qt.BrushStyle.NoBrush)

                if (r, c) in self._selected:
                    p.setPen(sel_pen)
                    p.drawRect(rect.adjusted(1.0, 1.0, -1.0, -1.0))

        p.end()
        self._static_pixmap = pix
        self._static_key = key
        self._heat_flags = heat_flags
        return pix

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        t = self._theme

        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            self._y_help_btn.hide()
            painter.fillRect(self.rect(), QColor(t.bg))
            painter.setPen(QColor(t.muted))
            msg = "Open a ROM (.bin) to edit" if session is None else "Table not in loaded ROM"
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, msg)
            painter.end()
            return

        pix = self._ensure_static_pixmap(session, tbl)
        painter.drawPixmap(0, 0, pix)

        left, top, cell_w, cell_h = self._grid_geometry(tbl)
        rail_w = self._rail_w if tbl.is_3d else 0.0

        # Per-cell Live Tuning RAM sync corner triangle (top-left, matching top-right modified triangle).
        is_live_tbl = bool(tbl.live_tuning is not None and tbl.live_tuning.is_live_tunable)
        if is_live_tbl and self._cell_live_state_fn is not None and cell_w >= 8 and cell_h >= 8:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            tri_sz = min(6.0, max(4.5, min(cell_w, cell_h) * 0.28))
            halo = QColor("#101216" if t.is_dark else "#ffffff")
            halo.setAlpha(185)
            halo_pen = QPen(halo, 0.8)
            for r in range(tbl.rows):
                disp_r = self._disp_row(r, tbl.rows, tbl.is_3d)
                for c in range(tbl.cols):
                    live_st = self._cell_live_state(tbl, r, c)
                    col_hex = LIVE_SYNC_INDICATOR_COLORS.get(live_st)
                    if col_hex is None:
                        continue
                    x0 = left + c * cell_w
                    y0 = top + disp_r * cell_h
                    tri = QPolygonF([
                        QPointF(x0, y0),
                        QPointF(x0 + tri_sz, y0),
                        QPointF(x0, y0 + tri_sz),
                    ])
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(col_hex))
                    painter.drawPolygon(tri)
                    painter.setPen(halo_pen)
                    painter.drawLine(QPointF(x0 + tri_sz, y0), QPointF(x0, y0 + tri_sz))
            painter.setBrush(Qt.BrushStyle.NoBrush)

        tracker = self._get_tracker()
        state: MapTrackingState | None = None
        if tracker.session is session:
            try:
                state = tracker.state_for(tbl.id)
            except KeyError:
                state = None

        if state is None:
            painter.end()
            return

        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Hit counts / avg log corner badges painted over cached cells.
        if self._hit_mode != "off" and cell_w >= 24 and cell_h >= 14:
            cell_px = max(8, min(11, int(min(cell_h * 0.62, cell_w * 0.34))))
            painter.setFont(rom_mono_font(max(7, cell_px - 3), bold=False))
            heat_ink = QColor("#101216")
            if self._hit_mode == "hits":
                for r in range(tbl.rows):
                    row_hits = state.hits[r]
                    disp_r = self._disp_row(r, tbl.rows, tbl.is_3d)
                    for c in range(tbl.cols):
                        hits = row_hits[c]
                        if hits <= 0:
                            continue
                        use_heat = (
                            r < len(self._heat_flags)
                            and c < len(self._heat_flags[r])
                            and self._heat_flags[r][c]
                        )
                        sub_col = QColor(heat_ink if use_heat else t.muted)
                        sub_col.setAlpha(185)
                        painter.setPen(sub_col)
                        rect = QRectF(left + c * cell_w, top + disp_r * cell_h, cell_w, cell_h)
                        htxt = f"{hits // 1000}k" if hits >= 10000 else str(hits)
                        painter.drawText(
                            rect.adjusted(1, 0, -2, -1),
                            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
                            htxt,
                        )
            elif self._hit_mode == "avg" and cell_w >= 26:
                for r in range(tbl.rows):
                    disp_r = self._disp_row(r, tbl.rows, tbl.is_3d)
                    for c in range(tbl.cols):
                        mean = state.overlay_mean(r, c)
                        if mean is None:
                            continue
                        use_heat = (
                            r < len(self._heat_flags)
                            and c < len(self._heat_flags[r])
                            and self._heat_flags[r][c]
                        )
                        painter.setPen(
                            QColor("#8b0000" if mean < 0 else (heat_ink if use_heat else t.muted))
                        )
                        rect = QRectF(left + c * cell_w, top + disp_r * cell_h, cell_w, cell_h)
                        painter.drawText(
                            rect.adjusted(1, 0, -2, -1),
                            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
                            f"{mean:+.1f}",
                        )

        # Live cyan axis highlight outlines + crosshair + snake trail.
        if state.fx is not None and (self._crosshair or self._snake_trail):
            cross_col = QColor("#00e5ff" if t.is_dark else "#0067a5")
            if self._crosshair:
                live_c = max(0, min(tbl.cols - 1, int(round(state.fx))))
                x_rect = QRectF(left + live_c * cell_w, 0, cell_w, top)
                painter.setPen(QPen(cross_col, 1.8))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(x_rect.adjusted(1.0, 1.0, -1.0, -1.0))
                if tbl.is_3d and state.fy is not None:
                    live_r = max(0, min(tbl.rows - 1, int(round(state.fy))))
                    disp_live_r = self._disp_row(live_r, tbl.rows, True)
                    y_rect = QRectF(rail_w, top + disp_live_r * cell_h, left - rail_w, cell_h)
                    painter.drawRect(y_rect.adjusted(1.0, 1.0, -1.0, -1.0))

            self._paint_live_overlay(
                painter, state, left, top, cell_w, cell_h, tbl.rows, tbl.cols, tbl.is_3d
            )

        painter.end()

    def _paint_live_overlay(
        self,
        painter: QPainter,
        state: MapTrackingState,
        left: float,
        top: float,
        cell_w: float,
        cell_h: float,
        rows: int,
        cols: int,
        is_3d: bool,
    ) -> None:
        t = self._theme
        cross_col = QColor("#00e5ff" if t.is_dark else "#0067a5")
        trail_col = QColor("#ff4f79" if t.is_dark else "#d62849")

        if self._snake_trail:
            pts = list(state.trail)
            if len(pts) >= 2:
                for idx in range(len(pts) - 1):
                    p0 = pts[idx]
                    p1 = pts[idx + 1]
                    alpha = int(50 + 195 * ((idx + 1) / len(pts)))
                    col = QColor(trail_col)
                    col.setAlpha(alpha)
                    painter.setPen(QPen(col, 2.0))
                    x0 = left + (p0.fx + 0.5) * cell_w
                    y0 = top + (self._disp_row_f(p0.fy, rows, is_3d) + 0.5) * cell_h
                    x1 = left + (p1.fx + 0.5) * cell_w
                    y1 = top + (self._disp_row_f(p1.fy, rows, is_3d) + 0.5) * cell_h
                    painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))

        if self._crosshair and state.fx is not None:
            fy = state.fy if state.fy is not None else 0.0
            disp_fy = self._disp_row_f(fy, rows, is_3d)
            cx = left + (state.fx + 0.5) * cell_w
            cy = top + (disp_fy + 0.5) * cell_h
            grid_w = cols * cell_w
            grid_h = rows * cell_h
            painter.setPen(QPen(cross_col, 1.3, Qt.PenStyle.DashLine))
            if is_3d:
                painter.drawLine(QPointF(left, cy), QPointF(left + grid_w, cy))
            painter.drawLine(QPointF(cx, top), QPointF(cx, top + grid_h))

            rc = max(0, min(cols - 1, int(round(state.fx))))
            rr = max(0, min(rows - 1, int(round(fy))))
            disp_rr = self._disp_row(rr, rows, is_3d)
            cell_rect = QRectF(left + rc * cell_w, top + disp_rr * cell_h, cell_w, cell_h)
            painter.setPen(QPen(cross_col, 2.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(cell_rect.adjusted(1.0, 1.0, -1.0, -1.0))

            painter.setPen(QPen(QColor("#ffffff"), 1.2))
            painter.setBrush(trail_col)
            painter.drawEllipse(QPointF(cx, cy), 3.6, 3.6)
            painter.setBrush(Qt.BrushStyle.NoBrush)
