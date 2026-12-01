"""Pure QPainter ROM calibration widgets: rom3d (heatmap + 3D surface), rom2d (curve + table), romparams."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.rom.dialogs import AxisSetupDialog, PclinkMathDialog
from tools.can_dashboard.qt_ui.theme import (
    DARK_THEME,
    MONO_CSS,
    MONO_FONT_FAMILIES,
    ThemeTokens,
)
from tools.can_dashboard.rom.defs import ScalingDef, TableDef


def _rom_mono_font(px: int, *, bold: bool = False) -> QFont:
    font = QFont(MONO_FONT_FAMILIES[0])
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPixelSize(max(8, int(px)))
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return font


def _set_tb_active(btn: QPushButton, active: bool) -> None:
    val = "true" if active else "false"
    if btn.property("active") != val:
        btn.setProperty("active", val)
        btn.style().unpolish(btn)
        btn.style().polish(btn)
from tools.can_dashboard.rom.engine import RomSession
from tools.can_dashboard.rom.ops import (
    TableViewMode,
    compute_view_matrix,
    copy_selection_tsv,
    export_table_csv,
    extrapolate_horizontal,
    extrapolate_vertical,
    fill_selection,
    interpolate_2d,
    interpolate_horizontal,
    interpolate_vertical,
    nudge_selection,
    paste_selection_tsv,
    smooth_selection,
)
from tools.can_dashboard.rom.tracker import MapTrackingState, RomLiveTracker
from tools.can_dashboard.workspace import WidgetSpec


def heatmap_color(t: float, theme: ThemeTokens, *, ramp: str = "ign") -> QColor:
    """PCLink-style high-contrast pastel stops: coral-red -> peach -> soft yellow -> fresh green."""
    u = max(0.0, min(1.0, float(t)))
    if ramp == "afr":
        u = 1.0 - u
    stops = (
        (244, 152, 152),
        (248, 198, 146),
        (244, 240, 156),
        (154, 238, 154),
    )
    pos = u * (len(stops) - 1)
    idx = min(len(stops) - 2, int(pos))
    frac = pos - idx
    c0, c1 = stops[idx], stops[idx + 1]
    return QColor(
        int(round(c0[0] + (c1[0] - c0[0]) * frac)),
        int(round(c0[1] + (c1[1] - c0[1]) * frac)),
        int(round(c0[2] + (c1[2] - c0[2]) * frac)),
    )


def delta_color(delta: float, scale: float, theme: ThemeTokens) -> QColor:
    """Diverging pastel green (positive) / neutral / coral-red (negative) for Delta / % Diff."""
    if abs(delta) < 1e-6 or scale <= 1e-9:
        return QColor(theme.cell)
    mag = min(1.0, abs(delta) / scale)
    lo = (216, 245, 220) if delta > 0 else (251, 218, 218)
    hi = (130, 232, 138) if delta > 0 else (244, 152, 152)
    return QColor(
        int(round(lo[0] + (hi[0] - lo[0]) * mag)),
        int(round(lo[1] + (hi[1] - lo[1]) * mag)),
        int(round(lo[2] + (hi[2] - lo[2]) * mag)),
    )


class _RomTableCanvas(QWidget):
    """Pure QPainter 3D/2D heatmap table with multi-cell selection, keyboard editing, and live overlay."""

    selection_changed = Signal()
    edited = Signal()
    math_requested = Signal()
    axis_setup_requested = Signal()

    def __init__(
        self,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        table_id: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_session = get_session
        self._get_tracker = get_tracker
        self._table_id = table_id
        self._theme: ThemeTokens = DARK_THEME
        self._view_mode: TableViewMode = "current"
        self._overlay_mode: str = "hits"  # "live" | "hits" | "avg" | "off"
        self._gradient: bool = True
        self._crosshair: bool = True
        self._snake_trail: bool = True
        self._hit_mode: str = "hits"  # "hits" | "avg" | "off"

        self._anchor: tuple[int, int] = (0, 0)
        self._cursor: tuple[int, int] = (0, 0)
        self._selected: set[tuple[int, int]] = {(0, 0)}
        self._selecting = False
        self._rail_w = 18.0
        self._header_w = 46.0
        self._header_h = 20.0

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._open_context_menu)
        self.setMinimumHeight(80)

    def set_table_id(self, table_id: str) -> None:
        self._table_id = table_id
        self._anchor = (0, 0)
        self._cursor = (0, 0)
        self._selected = {(0, 0)}
        self.update()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_view_mode(self, mode: TableViewMode) -> None:
        self._view_mode = mode
        self.update()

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
        self.update()

    def set_gradient(self, enabled: bool) -> None:
        self._gradient = bool(enabled)
        self.update()

    def set_crosshair(self, enabled: bool) -> None:
        self._crosshair = bool(enabled)
        self.update()

    def set_snake_trail(self, enabled: bool) -> None:
        self._snake_trail = bool(enabled)
        self.update()

    def set_hit_mode(self, mode: str) -> None:
        self._hit_mode = mode if mode in ("hits", "avg", "off") else "hits"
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
        r = int((pos.y() - top) / cell_h)
        if 0 <= r < tbl.rows and 0 <= c < tbl.cols:
            return (r, c)
        return None

    def _set_rect_selection(self, a: tuple[int, int], b: tuple[int, int]) -> None:
        r0, r1 = min(a[0], b[0]), max(a[0], b[0])
        c0, c1 = min(a[1], b[1]), max(a[1], b[1])
        self._selected = {
            (r, c) for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)
        }
        self._cursor = b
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
                self.math_requested.emit()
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

        # Navigation.
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            dr = -1 if key == Qt.Key.Key_Up else 1 if key == Qt.Key.Key_Down else 0
            dc = -1 if key == Qt.Key.Key_Left else 1 if key == Qt.Key.Key_Right else 0
            nr = max(0, min(tbl.rows - 1, self._cursor[0] + dr))
            nc = max(0, min(tbl.cols - 1, self._cursor[1] + dc))
            if shift:
                self._set_rect_selection(self._anchor, (nr, nc))
            else:
                self._anchor = (nr, nc)
                self._set_rect_selection((nr, nc), (nr, nc))
            event.accept()
            return

        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.math_requested.emit()
            event.accept()
            return
        if key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            if nudge_selection(session, tbl.id, self._selected, steps=1, coarse=shift):
                self.edited.emit()
                self.update()
            event.accept()
            return
        if key == Qt.Key.Key_Minus:
            if nudge_selection(session, tbl.id, self._selected, steps=-1, coarse=shift):
                self.edited.emit()
                self.update()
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
            if session.undo() is not None:
                self.edited.emit()
                self.update()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_Y:
            if session.redo() is not None:
                self.edited.emit()
                self.update()
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_H:
            if interpolate_horizontal(session, tbl.id, self._selected):
                self.edited.emit()
                self.update()
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_V:
            if interpolate_vertical(session, tbl.id, self._selected):
                self.edited.emit()
                self.update()
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_B:
            if interpolate_2d(session, tbl.id, self._selected):
                self.edited.emit()
                self.update()
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_K:
            if smooth_selection(session, tbl.id, self._selected):
                self.edited.emit()
                self.update()
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_O:
            if session.undo_short_term(tbl.id):
                self.edited.emit()
                self.update()
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_X:
            if session.revert_selection(tbl.id, self._selected):
                self.edited.emit()
                self.update()
            event.accept()
            return
        super().keyPressEvent(event)

    def _copy_tsv(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        text = copy_selection_tsv(session, self._table_id, self._selected)
        if text:
            QApplication.clipboard().setText(text)

    def _paste_tsv(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        text = QApplication.clipboard().text()
        if text and paste_selection_tsv(session, self._table_id, self._anchor, text) > 0:
            self.edited.emit()
            self.update()

    def _export_csv(self) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            f"Export {tbl.name} as CSV",
            f"{tbl.name.replace(' ', '_')}.csv",
            "CSV (*.csv)",
        )
        if chosen:
            Path(chosen).write_text(export_table_csv(session, tbl.id), encoding="utf-8")

    def _open_context_menu(self, pos: QPoint) -> None:
        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            return
        menu = QMenu(self)
        menu.addAction("Enter New Value (Enter)...", self.math_requested.emit)
        menu.addSeparator()
        menu.addAction("Interpolate Horizontal (H)", lambda: self._run_op(interpolate_horizontal))
        if tbl.is_3d:
            menu.addAction("Interpolate Vertical (V)", lambda: self._run_op(interpolate_vertical))
            menu.addAction("Interpolate 2D Bilinear (B)", lambda: self._run_op(interpolate_2d))
        menu.addAction("Extrapolate Horizontal", lambda: self._run_op(extrapolate_horizontal))
        if tbl.is_3d:
            menu.addAction("Extrapolate Vertical", lambda: self._run_op(extrapolate_vertical))
        menu.addAction("Smooth 3x3 (K)", lambda: self._run_op(smooth_selection))
        menu.addSeparator()
        menu.addAction("Copy TSV (Ctrl+C)", self._copy_tsv)
        menu.addAction("Paste TSV (Ctrl+V)", self._paste_tsv)
        menu.addAction("Export Table CSV...", self._export_csv)
        menu.addSeparator()
        menu.addAction("Axis Setup...", self.axis_setup_requested.emit)
        menu.addSeparator()
        menu.addAction(
            "Undo Short Term Changes (O)",
            lambda: self._run_session_bool(lambda: session.undo_short_term(tbl.id)),
        )
        menu.addAction(
            "Revert Selection to Stock (X)",
            lambda: self._run_session_bool(lambda: session.revert_selection(tbl.id, self._selected)),
        )
        menu.addAction(
            "Revert Table to Stock",
            lambda: self._run_session_bool(lambda: session.revert_table(tbl.id)),
        )
        menu.addSeparator()
        tracker = self._get_tracker()
        menu.addAction(
            "Reset Map Trail",
            lambda: (tracker.reset(tbl.id, scope="trail"), self.update()),
        )
        menu.addAction(
            "Reset Map Hit Counts",
            lambda: (tracker.reset(tbl.id, scope="hits"), self.update()),
        )
        menu.exec(self.mapToGlobal(pos))

    def _run_op(self, fn) -> None:
        session = self._get_session()
        if session is not None and fn(session, self._table_id, self._selected):
            self.edited.emit()
            self.update()

    def _run_session_bool(self, fn: Callable[[], bool]) -> None:
        if fn():
            self.edited.emit()
            self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        t = self._theme
        painter.fillRect(self.rect(), QColor(t.bg))

        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Open a ROM (.bin) to edit")
            painter.end()
            return

        left, top, cell_w, cell_h = self._grid_geometry(tbl)
        rail_w = self._rail_w if tbl.is_3d else 0.0
        matrix = compute_view_matrix(session, tbl.id, self._view_mode)
        scaling = tbl.scaling or ScalingDef()
        modified = session.modified_cells(tbl.id)
        x_vals = session.read_axis_values(tbl.id, "x")
        y_vals = session.read_axis_values(tbl.id, "y") if tbl.is_3d else []

        finite_vals = [
            v for row in matrix for v in row if v is not None and math.isfinite(v)
        ]
        vmin = min(finite_vals) if finite_vals else 0.0
        vmax = max(finite_vals) if finite_vals else 1.0
        vspan = (vmax - vmin) if abs(vmax - vmin) > 1e-9 else 1.0
        max_abs = max((abs(v) for v in finite_vals), default=1.0) or 1.0
        is_afr = "afr" in tbl.name.lower() or "a/f" in tbl.name.lower() or scaling.units.strip() in (":1", "AFR")
        ramp = "afr" if is_afr else "ign"

        tracker = self._get_tracker()
        state: MapTrackingState | None = None
        if tracker.session is session:
            try:
                state = tracker.state_for(tbl.id)
            except KeyError:
                state = None

        live_c = int(round(state.fx)) if (state is not None and state.fx is not None) else -1
        live_r = int(round(state.fy)) if (state is not None and state.fy is not None) else -1
        sel_rows = {r for r, _c in self._selected}
        sel_cols = {c for _r, c in self._selected}

        axis_bg = QColor("#2e3238" if t.is_dark else "#e8ecf1")
        axis_sel_bg = QColor("#2b6fd6" if t.is_dark else "#0a5da8")
        axis_ink = QColor("#e4e4e4" if t.is_dark else "#141414")
        cross_col = QColor("#00e5ff" if t.is_dark else "#0067a5")
        heat_ink = QColor("#101216")
        sel_ring = QColor("#388bff" if t.is_dark else "#0a5da8")
        mod_dot = QColor("#ff9f1c" if t.is_dark else "#b45309")
        grid_line = QColor("#22262c" if t.is_dark else "#c8ced6")

        # Vertical Y-axis title rail on left (matches prototype .rom-y-rail).
        if tbl.is_3d:
            painter.fillRect(QRectF(0, 0, rail_w, self.height()), QColor(t.bg))
            painter.setPen(QPen(QColor(t.thin), 1.0))
            painter.drawLine(QPointF(rail_w, 0), QPointF(rail_w, self.height()))
            y_title = tbl.y_axis.name if (tbl.y_axis is not None and tbl.y_axis.name) else "Y"
            if tbl.y_axis is not None and tbl.y_axis.scaling.units:
                y_title = f"{y_title} ({tbl.y_axis.scaling.units})"
            painter.save()
            painter.translate(rail_w * 0.5, top + (self.height() - top) * 0.5)
            painter.rotate(-90.0)
            painter.setFont(_rom_mono_font(9, bold=False))
            painter.setPen(QColor(t.muted))
            painter.drawText(
                QRectF(-(self.height() - top) * 0.5, -rail_w * 0.5, self.height() - top, rail_w),
                Qt.AlignmentFlag.AlignCenter,
                y_title,
            )
            painter.restore()

            # Corner cell.
            corner = QRectF(rail_w, 0, left - rail_w, top)
            painter.fillRect(corner, axis_bg)
            painter.setPen(QPen(grid_line, 0.8))
            painter.drawRect(corner)
            painter.setFont(_rom_mono_font(9, bold=False))
            painter.setPen(QColor(t.muted))
            painter.drawText(corner, Qt.AlignmentFlag.AlignCenter, "\u2193")

        # Draw X-axis headers (matches prototype axis highlight + live cyan outline).
        hdr_px = max(8, min(11, int(min(cell_h, cell_w * 0.34, 15) * 0.72)))
        painter.setFont(_rom_mono_font(hdr_px, bold=True))
        for c in range(tbl.cols):
            rect = QRectF(left + c * cell_w, 0, cell_w, top)
            is_sel_c = c in sel_cols
            painter.fillRect(rect, axis_sel_bg if is_sel_c else axis_bg)
            painter.setPen(QPen(grid_line, 0.8))
            painter.drawRect(rect)
            if self._crosshair and c == live_c:
                painter.setPen(QPen(cross_col, 1.8))
                painter.drawRect(rect.adjusted(1.0, 1.0, -1.0, -1.0))
            xv = x_vals[c] if c < len(x_vals) else c
            label = (
                tbl.x_axis.scaling.format_value(xv)
                if (tbl.x_axis is not None and isinstance(xv, (int, float)))
                else str(xv)
            )
            painter.setPen(QColor("#ffffff") if is_sel_c else axis_ink)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)

        # Draw Y-axis headers.
        if tbl.is_3d:
            for r in range(tbl.rows):
                rect = QRectF(rail_w, top + r * cell_h, left - rail_w, cell_h)
                is_sel_r = r in sel_rows
                painter.fillRect(rect, axis_sel_bg if is_sel_r else axis_bg)
                painter.setPen(QPen(grid_line, 0.8))
                painter.drawRect(rect)
                if self._crosshair and r == live_r:
                    painter.setPen(QPen(cross_col, 1.8))
                    painter.drawRect(rect.adjusted(1.0, 1.0, -1.0, -1.0))
                yv = y_vals[r] if r < len(y_vals) else r
                label = (
                    tbl.y_axis.scaling.format_value(yv)
                    if (tbl.y_axis is not None and isinstance(yv, (int, float)))
                    else str(yv)
                )
                painter.setPen(QColor("#ffffff") if is_sel_r else axis_ink)
                painter.drawText(
                    rect.adjusted(2, 0, -4, 0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                    label,
                )

        # Draw table cells with PCLink high-contrast pastel heatmap + dark ink.
        cell_px = max(8, min(11, int(min(cell_h * 0.62, cell_w * 0.34))))
        cell_font = _rom_mono_font(cell_px, bold=True)
        hit_font = _rom_mono_font(max(7, cell_px - 3), bold=False)

        border_pen = QPen(grid_line, 0.7)
        sel_pen = QPen(sel_ring, 2.0)

        for r in range(tbl.rows):
            for c in range(tbl.cols):
                rect = QRectF(left + c * cell_w, top + r * cell_h, cell_w, cell_h)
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

                painter.fillRect(rect, bg)
                painter.setPen(border_pen)
                painter.drawRect(rect)

                painter.setFont(cell_font)
                painter.setPen(heat_ink if use_heat_ink else QColor(t.text))
                painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, txt)

                # Prototype corner hit/avg sub-badge (never overwrites the map cell value).
                if state is not None and self._hit_mode == "hits":
                    hits = state.hits[r][c]
                    if hits > 0 and cell_w >= 24 and cell_h >= 14:
                        painter.setFont(hit_font)
                        sub_col = QColor(heat_ink if use_heat_ink else t.muted)
                        sub_col.setAlpha(185)
                        painter.setPen(sub_col)
                        htxt = f"{hits // 1000}k" if hits >= 10000 else str(hits)
                        painter.drawText(
                            rect.adjusted(1, 0, -2, -1),
                            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
                            htxt,
                        )
                elif state is not None and self._hit_mode == "avg":
                    mean = state.overlay_mean(r, c)
                    if mean is not None and cell_w >= 26 and cell_h >= 14:
                        painter.setFont(hit_font)
                        painter.setPen(QColor("#8b0000" if mean < 0 else (heat_ink if use_heat_ink else t.muted)))
                        painter.drawText(
                            rect.adjusted(1, 0, -2, -1),
                            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
                            f"{mean:+.1f}",
                        )

                # Modified cell corner triangle indicator.
                if (r, c) in modified:
                    tri = QPolygonF([
                        QPointF(rect.right(), rect.top()),
                        QPointF(rect.right() - 5.0, rect.top()),
                        QPointF(rect.right(), rect.top() + 5.0),
                    ])
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(mod_dot)
                    painter.drawPolygon(tri)
                    painter.setBrush(Qt.BrushStyle.NoBrush)

                if (r, c) in self._selected:
                    painter.setPen(sel_pen)
                    painter.drawRect(rect.adjusted(1.0, 1.0, -1.0, -1.0))

        # Live operating point crosshair + snake trail overlay.
        if state is not None and state.fx is not None and (self._crosshair or self._snake_trail):
            self._paint_live_overlay(painter, state, left, top, cell_w, cell_h, tbl.rows, tbl.cols)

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
                    y0 = top + (p0.fy + 0.5) * cell_h
                    x1 = left + (p1.fx + 0.5) * cell_w
                    y1 = top + (p1.fy + 0.5) * cell_h
                    painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))

        if self._crosshair and state.fx is not None:
            fy = state.fy if state.fy is not None else 0.0
            cx = left + (state.fx + 0.5) * cell_w
            cy = top + (fy + 0.5) * cell_h
            grid_w = cols * cell_w
            grid_h = rows * cell_h
            # Full-span dashed cyan crosshairs (matches prototype SVG overlay).
            painter.setPen(QPen(cross_col, 1.3, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(left, cy), QPointF(left + grid_w, cy))
            painter.drawLine(QPointF(cx, top), QPointF(cx, top + grid_h))
            # Highlighted active cell box.
            rc = max(0, min(cols - 1, int(round(state.fx))))
            rr = max(0, min(rows - 1, int(round(fy))))
            cell_rect = QRectF(left + rc * cell_w, top + rr * cell_h, cell_w, cell_h)
            painter.setPen(QPen(cross_col, 2.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(cell_rect.adjusted(1.0, 1.0, -1.0, -1.0))
            # Live point marker.
            painter.setPen(QPen(QColor("#ffffff"), 1.2))
            painter.setBrush(trail_col)
            painter.drawEllipse(QPointF(cx, cy), 3.6, 3.6)
            painter.setBrush(Qt.BrushStyle.NoBrush)


class _Rom3DSurfaceCanvas(QWidget):
    """Interactive pure-QPainter 3D surface viewer supporting Persp/Iso and Orbit/Edit Z-drag."""

    edited = Signal()

    def __init__(
        self,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        table_id: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_session = get_session
        self._get_tracker = get_tracker
        self._table_id = table_id
        self._theme: ThemeTokens = DARK_THEME
        self._projection: str = "persp"  # "persp" | "iso"
        self._mode: str = "orbit"  # "orbit" | "edit"
        self._yaw = -0.68
        self._pitch = 0.55
        self._drag_last: QPoint | None = None
        self._edit_node: tuple[int, int] | None = None
        self._edit_start_val: float = 0.0
        self._edit_start_y: float = 0.0
        self._projected_nodes: dict[tuple[int, int], QPointF] = {}
        self.setMinimumHeight(140)

    def set_table_id(self, table_id: str) -> None:
        self._table_id = table_id
        self._edit_node = None
        self.update()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_projection(self, proj: str) -> None:
        self._projection = "iso" if proj == "iso" else "persp"
        self.update()

    def set_interaction_mode(self, mode: str) -> None:
        self._mode = "edit" if mode == "edit" else "orbit"
        self.update()

    def _project_point(
        self, nx: float, ny: float, nz: float, w: float, h: float
    ) -> QPointF:
        # Center coordinates in [-1, 1] x [-1, 1] x [0, 1].
        cx = nx * 2.0 - 1.0
        cy = ny * 2.0 - 1.0
        cz = nz * 1.15 - 0.45
        cos_y, sin_y = math.cos(self._yaw), math.sin(self._yaw)
        cos_p, sin_p = math.cos(self._pitch), math.sin(self._pitch)

        rx = cx * cos_y - cy * sin_y
        ry = cx * sin_y + cy * cos_y
        rz = cz * cos_p - ry * sin_p
        depth = cz * sin_p + ry * cos_p

        scale = min(w, h) * 0.34
        if self._projection == "persp":
            persp = 3.2 / max(1.2, 3.2 - depth * 0.85)
            scale *= persp
        return QPointF(w * 0.5 + rx * scale, h * 0.56 - rz * scale)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        pt = event.position().toPoint()
        if self._mode == "edit":
            # Pick nearest projected node within 14 px.
            best: tuple[int, int] | None = None
            best_dist = 14.0
            for coord, scr in self._projected_nodes.items():
                d = math.hypot(scr.x() - pt.x(), scr.y() - pt.y())
                if d < best_dist:
                    best_dist = d
                    best = coord
            session = self._get_session()
            if best is not None and session is not None:
                self._edit_node = best
                self._edit_start_val = session.read_cell(self._table_id, best[0], best[1])
                self._edit_start_y = float(pt.y())
                event.accept()
                return
        self._drag_last = pt
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            return
        pt = event.position().toPoint()
        if self._edit_node is not None:
            session = self._get_session()
            if session is not None:
                tbl = session.table(self._table_id)
                scaling = tbl.scaling or ScalingDef()
                dy = self._edit_start_y - float(pt.y())
                delta = (dy / 12.0) * scaling.fine_step()
                if session.write_table_cells(
                    self._table_id,
                    {self._edit_node: self._edit_start_val + delta},
                    label="3D surface drag",
                ):
                    self.edited.emit()
                    self.update()
            event.accept()
            return
        if self._drag_last is not None:
            dx = pt.x() - self._drag_last.x()
            dy = pt.y() - self._drag_last.y()
            self._yaw += dx * 0.012
            self._pitch = max(0.15, min(1.35, self._pitch + dy * 0.01))
            self._drag_last = pt
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_last = None
        self._edit_node = None
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        t = self._theme
        painter.fillRect(self.rect(), QColor(t.surface))

        session = self._get_session()
        if session is None or not self._table_id:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Open a ROM (.bin) for 3D surface")
            painter.end()
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            painter.end()
            return

        mat = session.read_table_matrix(tbl.id)
        rows, cols = tbl.rows, tbl.cols
        vals = [v for row in mat for v in row]
        vmin = min(vals) if vals else 0.0
        vmax = max(vals) if vals else 1.0
        vspan = (vmax - vmin) if abs(vmax - vmin) > 1e-9 else 1.0

        w, h = float(self.width()), float(self.height())
        pts: list[list[QPointF]] = []
        self._projected_nodes.clear()
        for r in range(rows):
            ny = r / max(1, rows - 1)
            row_pts: list[QPointF] = []
            for c in range(cols):
                nx = c / max(1, cols - 1)
                nz = (mat[r][c] - vmin) / vspan
                p = self._project_point(nx, ny, nz, w, h)
                row_pts.append(p)
                self._projected_nodes[(r, c)] = p
            pts.append(row_pts)

        # Draw filled quad mesh back-to-front via average y screen order.
        quads = []
        for r in range(rows - 1):
            for c in range(cols - 1):
                avg_val = 0.25 * (
                    mat[r][c] + mat[r][c + 1] + mat[r + 1][c] + mat[r + 1][c + 1]
                )
                poly = QPolygonF([
                    pts[r][c],
                    pts[r][c + 1],
                    pts[r + 1][c + 1],
                    pts[r + 1][c],
                ])
                sort_y = 0.25 * (
                    pts[r][c].y() + pts[r][c + 1].y() + pts[r + 1][c + 1].y() + pts[r + 1][c].y()
                )
                quads.append((sort_y, (avg_val - vmin) / vspan, poly))
        quads.sort(key=lambda item: item[0])

        wire_pen = QPen(QColor(t.line), 0.8)
        for _sy, norm_v, poly in quads:
            fill = heatmap_color(norm_v, t)
            fill.setAlpha(215)
            painter.setBrush(fill)
            painter.setPen(wire_pen)
            painter.drawPolygon(poly)

        # Live operating point & 3D trail.
        tracker = self._get_tracker()
        hud = f"{self._projection.upper()} · {self._mode.upper()} · [{vmin:.1f} .. {vmax:.1f}]"
        if tracker.session is session:
            state = tracker.state_for(tbl.id)
            if state.fx is not None and state.fy is not None and state.interpolated_output is not None:
                trail_pts = []
                for tp in state.trail:
                    nx = tp.fx / max(1, cols - 1)
                    ny = tp.fy / max(1, rows - 1)
                    nz = (state.interpolated_output - vmin) / vspan
                    trail_pts.append(self._project_point(nx, ny, nz, w, h))
                if len(trail_pts) >= 2:
                    painter.setPen(QPen(QColor(t.cyan), 2.0))
                    for i in range(len(trail_pts) - 1):
                        painter.drawLine(trail_pts[i], trail_pts[i + 1])
                lx = state.fx / max(1, cols - 1)
                ly = state.fy / max(1, rows - 1)
                lz = (state.interpolated_output - vmin) / vspan
                lp = self._project_point(lx, ly, lz, w, h)
                painter.setPen(QPen(QColor(t.green), 2.0))
                painter.setBrush(QColor(t.green))
                painter.drawEllipse(lp, 4.5, 4.5)
                hud += f" · Live Z={state.interpolated_output:.2f}"

        if self._edit_node is not None:
            r, c = self._edit_node
            hud += f" · Editing ({r},{c})={mat[r][c]:.2f}"

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QColor(t.soft))
        painter.drawText(QRectF(8, 4, w - 16, 18), Qt.AlignmentFlag.AlignLeft, hud)
        painter.end()


class Rom3DWidgetCard(WidgetCardBase):
    """3D ROM calibration widget card matching the prototype's compact chips, axis captions, and live readout."""

    def __init__(
        self,
        spec: WidgetSpec,
        *,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        get_catalog: Callable[[], object | None],
        on_rom_edited: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(spec, parent)
        self._get_session = get_session
        self._get_tracker = get_tracker
        self._get_catalog = get_catalog
        self._on_rom_edited = on_rom_edited
        self._table_id = str(spec.options.get("table_id", ""))
        self._hit_cycle = ("hits", "avg", "off")
        self._hit_idx = 0

        vbox = QVBoxLayout(self.body)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        # Prototype .rom-toolbar: [3D] [Heat] [Cross] [Trail] [Hits] ... unit *N live_readout
        self._toolbar_wrap = QWidget(self.body)
        bar = QHBoxLayout(self._toolbar_wrap)
        bar.setContentsMargins(6, 3, 6, 3)
        bar.setSpacing(3)

        self.surface_btn = QPushButton("3D", self._toolbar_wrap)
        self.surface_btn.setObjectName("RomTbBtn")
        self.surface_btn.setCheckable(True)
        self.surface_btn.setToolTip("Toggle 3D Surface / Table view")
        self.surface_btn.toggled.connect(self._on_surface_toggled)
        bar.addWidget(self.surface_btn)

        self.heat_btn = QPushButton("Heat", self._toolbar_wrap)
        self.heat_btn.setObjectName("RomTbBtn")
        self.heat_btn.setCheckable(True)
        self.heat_btn.setChecked(True)
        self.heat_btn.setToolTip("Toggle heatmap gradient")
        self.heat_btn.toggled.connect(self._on_heat_toggled)
        bar.addWidget(self.heat_btn)

        self.cross_btn = QPushButton("Cross", self._toolbar_wrap)
        self.cross_btn.setObjectName("RomTbBtn")
        self.cross_btn.setCheckable(True)
        self.cross_btn.setChecked(True)
        self.cross_btn.setToolTip("Logged value crosshairs")
        self.cross_btn.toggled.connect(self._on_cross_toggled)
        bar.addWidget(self.cross_btn)

        self.trail_btn = QPushButton("Trail", self._toolbar_wrap)
        self.trail_btn.setObjectName("RomTbBtn")
        self.trail_btn.setCheckable(True)
        self.trail_btn.setChecked(True)
        self.trail_btn.setToolTip("Snake trail")
        self.trail_btn.toggled.connect(self._on_trail_toggled)
        bar.addWidget(self.trail_btn)

        self.hits_btn = QPushButton("Hits", self._toolbar_wrap)
        self.hits_btn.setObjectName("RomTbBtn")
        self.hits_btn.setToolTip("Cycle cell overlay: Hits / Log Avg / Off")
        self.hits_btn.clicked.connect(self._cycle_hits)
        bar.addWidget(self.hits_btn)

        # 3D surface mode controls (visible only when 3D surface is active).
        self.proj_btn = QPushButton("Persp", self._toolbar_wrap)
        self.proj_btn.setObjectName("RomTbBtn")
        self.proj_btn.setCheckable(True)
        self.proj_btn.setToolTip("Toggle Perspective / Isometric projection")
        self.proj_btn.toggled.connect(self._on_proj_toggled)
        self.proj_btn.hide()
        bar.addWidget(self.proj_btn)

        self.edit_mode_btn = QPushButton("Orbit", self._toolbar_wrap)
        self.edit_mode_btn.setObjectName("RomTbBtn")
        self.edit_mode_btn.setCheckable(True)
        self.edit_mode_btn.setToolTip("Toggle Orbit / Edit Z drag mode")
        self.edit_mode_btn.toggled.connect(self._on_edit_mode_toggled)
        self.edit_mode_btn.hide()
        bar.addWidget(self.edit_mode_btn)

        bar.addStretch(1)

        self.cmp_pill = QLabel("", self._toolbar_wrap)
        self.cmp_pill.hide()
        bar.addWidget(self.cmp_pill)

        self.unit_label = QLabel("", self._toolbar_wrap)
        bar.addWidget(self.unit_label)

        self.dirty_label = QLabel("", self._toolbar_wrap)
        self.dirty_label.hide()
        bar.addWidget(self.dirty_label)

        self.live_readout = QLabel("", self._toolbar_wrap)
        bar.addWidget(self.live_readout)

        vbox.addWidget(self._toolbar_wrap)

        # Prototype .rom-axis-caption: Table (unit) on left, X-axis name on right.
        self._caption_wrap = QWidget(self.body)
        cap = QHBoxLayout(self._caption_wrap)
        cap.setContentsMargins(8, 2, 8, 2)
        cap.setSpacing(6)
        self._cap_left = QLabel("", self._caption_wrap)
        self._cap_right = QLabel("", self._caption_wrap)
        cap.addWidget(self._cap_left, 1)
        cap.addWidget(self._cap_right)
        vbox.addWidget(self._caption_wrap)

        self.stack = QStackedWidget(self.body)
        self.table_canvas = _RomTableCanvas(get_session, get_tracker, self._table_id, self.stack)
        self.table_canvas.edited.connect(self._handle_edited)
        self.table_canvas.math_requested.connect(self.open_math_dialog)
        self.table_canvas.axis_setup_requested.connect(self.open_axis_dialog)

        self.surface_canvas = _Rom3DSurfaceCanvas(
            get_session, get_tracker, self._table_id, self.stack
        )
        self.surface_canvas.edited.connect(self._handle_edited)

        self.stack.addWidget(self.table_canvas)
        self.stack.addWidget(self.surface_canvas)
        vbox.addWidget(self.stack, 1)

        self._sync_tb_styles()
        self._ensure_watched()
        self._update_meta()

    def extra_menu_actions(self, menu: QMenu) -> None:
        menu.addAction("PCLink Math Editor...", self.open_math_dialog)
        menu.addAction("Axis Setup...", self.open_axis_dialog)
        menu.addSeparator()
        for label, mode in (
            ("View: Current", "current"),
            ("View: Compare ROM", "compare"),
            ("View: Delta", "delta"),
            ("View: % Diff", "pct_diff"),
        ):
            menu.addAction(label, lambda m=mode: self._set_view_mode(m))
        menu.addSeparator()
        menu.addAction("Reset Live Trail & Hits", self._reset_tracking)

    def _set_view_mode(self, mode: TableViewMode) -> None:
        self.table_canvas.set_view_mode(mode)
        self._update_meta()

    def _sync_tb_styles(self) -> None:
        _set_tb_active(self.surface_btn, self.surface_btn.isChecked())
        _set_tb_active(self.heat_btn, self.heat_btn.isChecked())
        _set_tb_active(self.cross_btn, self.cross_btn.isChecked())
        _set_tb_active(self.trail_btn, self.trail_btn.isChecked())
        _set_tb_active(self.hits_btn, self._hit_cycle[self._hit_idx] != "off")
        _set_tb_active(self.proj_btn, self.proj_btn.isChecked())
        _set_tb_active(self.edit_mode_btn, self.edit_mode_btn.isChecked())

    def _on_heat_toggled(self, checked: bool) -> None:
        self.table_canvas.set_gradient(checked)
        self._sync_tb_styles()

    def _on_cross_toggled(self, checked: bool) -> None:
        self.table_canvas.set_crosshair(checked)
        self._sync_tb_styles()

    def _on_trail_toggled(self, checked: bool) -> None:
        self.table_canvas.set_snake_trail(checked)
        self._sync_tb_styles()

    def _cycle_hits(self) -> None:
        self._hit_idx = (self._hit_idx + 1) % len(self._hit_cycle)
        mode = self._hit_cycle[self._hit_idx]
        self.hits_btn.setText("Hits" if mode == "hits" else ("Log Avg" if mode == "avg" else "Hits:Off"))
        self.table_canvas.set_hit_mode(mode)
        self._sync_tb_styles()

    def _on_proj_toggled(self, checked: bool) -> None:
        self.proj_btn.setText("Iso" if checked else "Persp")
        self.surface_canvas.set_projection("iso" if checked else "persp")
        self._sync_tb_styles()

    def _on_edit_mode_toggled(self, checked: bool) -> None:
        self.edit_mode_btn.setText("Edit Z" if checked else "Orbit")
        self.surface_canvas.set_interaction_mode("edit" if checked else "orbit")
        self._sync_tb_styles()

    def _ensure_watched(self) -> None:
        session = self._get_session()
        tracker = self._get_tracker()
        if session is not None and self._table_id and tracker.session is session:
            try:
                tracker.watch_table(self._table_id)
            except KeyError:
                pass

    def _on_surface_toggled(self, checked: bool) -> None:
        self.surface_btn.setText("Table" if checked else "3D")
        self.stack.setCurrentIndex(1 if checked else 0)
        self._caption_wrap.setVisible(not checked)
        self.proj_btn.setVisible(checked)
        self.edit_mode_btn.setVisible(checked)
        self._sync_tb_styles()

    def _handle_edited(self) -> None:
        self._on_rom_edited()
        self._update_meta()
        self.table_canvas.update()
        self.surface_canvas.update()

    def _reset_tracking(self) -> None:
        if self._table_id:
            self._get_tracker().reset(self._table_id, scope="all")
            self.table_canvas.update()
            self.surface_canvas.update()

    def _update_meta(self) -> None:
        t = self._theme
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            return
        unit = tbl.scaling.units if tbl.scaling else ""
        self.unit_label.setText(unit)
        self.unit_label.setStyleSheet(f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px;")

        cap_l = f"{tbl.name} ({unit})" if unit else tbl.name
        x_name = tbl.x_axis.name if tbl.x_axis else ""
        if tbl.x_axis and tbl.x_axis.scaling.units:
            x_name = f"{x_name} ({tbl.x_axis.scaling.units})"
        self._cap_left.setText(cap_l)
        self._cap_right.setText(x_name)

        vm = self.table_canvas._view_mode
        if vm != "current":
            pill_txt = {"compare": "CMP", "delta": "DELTA", "pct_diff": "%DIFF"}.get(vm, vm)
            self.cmp_pill.setText(pill_txt)
            self.cmp_pill.setStyleSheet(
                f"color: {t.amber}; border: 1px solid {t.amber}; border-radius: 2px; "
                f"padding: 0 4px; font-family: {MONO_CSS}; font-size: 9px; font-weight: 700;"
            )
            self.cmp_pill.show()
        else:
            self.cmp_pill.hide()

        mod_n = len(session.modified_cells(tbl.id))
        if mod_n > 0:
            self.dirty_label.setText(f"*{mod_n}")
            self.dirty_label.setStyleSheet(
                f"color: {t.amber}; font-family: {MONO_CSS}; font-size: 10px; font-weight: 700;"
            )
            self.dirty_label.show()
        else:
            self.dirty_label.hide()

        tracker = self._get_tracker()
        live_txt = ""
        if tracker.session is session:
            try:
                st = tracker.state_for(tbl.id)
                if st.x_val is not None and st.interpolated_output is not None:
                    yv = f" / {st.y_val:.1f}" if st.y_val is not None else ""
                    live_txt = f"{st.x_val:.0f}{yv} -> {st.interpolated_output:.1f}"
            except KeyError:
                pass
        self.live_readout.setText(live_txt)
        self.live_readout.setStyleSheet(
            f"color: {t.cyan}; font-family: {MONO_CSS}; font-size: 10px; font-weight: 600;"
        )

    def open_math_dialog(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        dlg = PclinkMathDialog(
            session, self._table_id, self.table_canvas.selected_cells, parent=self
        )
        if dlg.exec() == dlg.DialogCode.Accepted and dlg.applied_count > 0:
            self._handle_edited()

    def open_axis_dialog(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        dlg = AxisSetupDialog(
            session, self._get_tracker(), self._table_id, self._get_catalog(), parent=self
        )
        if dlg.exec() == dlg.DialogCode.Accepted:
            self._handle_edited()

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._toolbar_wrap.setStyleSheet(
            f"background-color: {theme.panel_head}; border-bottom: 1px solid {theme.thin};"
        )
        self._caption_wrap.setStyleSheet(
            f"background-color: {theme.bg}; border-bottom: 1px solid {theme.thin};"
        )
        cap_style = f"color: {theme.soft}; font-family: {MONO_CSS}; font-size: 10px;"
        self._cap_left.setStyleSheet(cap_style)
        self._cap_right.setStyleSheet(cap_style)
        self.table_canvas.set_theme(theme)
        self.surface_canvas.set_theme(theme)
        self._update_meta()

    def refresh(self, ctx: WidgetRenderContext) -> None:
        super().refresh(ctx)
        self.render_tick(ctx)

    def render_tick(self, ctx: WidgetRenderContext) -> None:
        self._ensure_watched()
        self._update_meta()
        self.table_canvas.update()
        if self.stack.currentIndex() == 1:
            self.surface_canvas.update()


class _Rom2DCurveCanvas(QWidget):
    """Pure QPainter interactive 2D calibration curve with point drag, compare overlay, and live marker."""

    edited = Signal()

    def __init__(
        self,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        table_id: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_session = get_session
        self._get_tracker = get_tracker
        self._table_id = table_id
        self._theme: ThemeTokens = DARK_THEME
        self._drag_idx: int | None = None
        self._plot_rect = QRectF()
        self._vmin = 0.0
        self._vmax = 1.0
        self._point_coords: list[QPointF] = []
        self.setMinimumHeight(110)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._point_coords:
            pt = event.position()
            best = None
            best_d = 12.0
            for idx, p in enumerate(self._point_coords):
                d = math.hypot(p.x() - pt.x(), p.y() - pt.y())
                if d < best_d:
                    best_d = d
                    best = idx
            if best is not None:
                self._drag_idx = best
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_idx is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            session = self._get_session()
            if session is not None and self._plot_rect.height() > 1:
                rel = (self._plot_rect.bottom() - event.position().y()) / self._plot_rect.height()
                val = self._vmin + rel * (self._vmax - self._vmin)
                if session.write_table_cells(
                    self._table_id,
                    {(0, self._drag_idx): val},
                    label="2D curve drag",
                ):
                    self.edited.emit()
                    self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_idx = None
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        t = self._theme
        painter.fillRect(self.rect(), QColor(t.bg))

        session = self._get_session()
        if session is None or not self._table_id:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Open a ROM (.bin) for 2D curve")
            painter.end()
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            painter.end()
            return

        cur_vals = session.read_table_matrix(tbl.id)[0]
        x_vals = session.read_axis_values(tbl.id, "x")
        cmp_vals = (
            session.read_table_matrix(tbl.id, source="compare")[0]
            if session.compare_bytes is not None
            else session.read_table_matrix(tbl.id, source="stock")[0]
        )
        all_vals = [*cur_vals, *cmp_vals]
        lo = min(all_vals) if all_vals else 0.0
        hi = max(all_vals) if all_vals else 1.0
        pad = max(1e-3, (hi - lo) * 0.14)
        self._vmin = lo - pad
        self._vmax = hi + pad

        left_pad = 40.0
        rect = QRectF(left_pad, 10.0, max(20.0, self.width() - left_pad - 12.0), max(20.0, self.height() - 28.0))
        self._plot_rect = rect

        # Subtle grid (matches prototype 2D curve canvas).
        painter.setPen(QPen(QColor(t.plot_rule), 0.8))
        painter.drawRect(rect)
        for frac in (0.33, 0.67):
            gy = rect.top() + frac * rect.height()
            painter.drawLine(QPointF(rect.left(), gy), QPointF(rect.right(), gy))

        n = len(cur_vals)
        def _to_pt(idx: int, val: float) -> QPointF:
            x = rect.left() + (idx / max(1, n - 1)) * rect.width()
            frac = (val - self._vmin) / max(1e-9, self._vmax - self._vmin)
            y = rect.bottom() - frac * rect.height()
            return QPointF(x, y)

        # Compare/stock dashed curve when modified or comparing.
        if cmp_vals and cmp_vals != cur_vals:
            path = QPainterPath()
            for i, v in enumerate(cmp_vals):
                p = _to_pt(i, v)
                if i == 0:
                    path.moveTo(p)
                else:
                    path.lineTo(p)
            painter.setPen(QPen(QColor(t.muted), 1.1, Qt.PenStyle.DashLine))
            painter.drawPath(path)

        # Current curve + draggable nodes (matches prototype crisp neutral line + highlighted active node).
        self._point_coords = [_to_pt(i, v) for i, v in enumerate(cur_vals)]
        sel_idx = self._drag_idx if self._drag_idx is not None else 0
        if self._point_coords:
            path = QPainterPath()
            path.moveTo(self._point_coords[0])
            for p in self._point_coords[1:]:
                path.lineTo(p)
            painter.setPen(QPen(QColor(t.soft), 1.6))
            painter.drawPath(path)

            for i, p in enumerate(self._point_coords):
                is_sel = i == sel_idx
                painter.setPen(QPen(QColor(t.cyan if is_sel else t.bg), 1.4))
                painter.setBrush(QColor(t.cyan if is_sel else t.trace_neutral))
                radius = 4.5 if is_sel else 2.8
                painter.drawEllipse(p, radius, radius)
            painter.setBrush(Qt.BrushStyle.NoBrush)

        # Selected point readout pill in upper-left (like prototype "-20 °C -> 1450 RPM").
        if cur_vals and 0 <= sel_idx < len(cur_vals):
            x_u = tbl.x_axis.scaling.units if tbl.x_axis else ""
            z_u = tbl.scaling.units if tbl.scaling else ""
            xv_txt = (
                tbl.x_axis.scaling.format_value(x_vals[sel_idx])
                if (tbl.x_axis and sel_idx < len(x_vals) and isinstance(x_vals[sel_idx], (int, float)))
                else str(sel_idx)
            )
            zv_txt = tbl.scaling.format_value(cur_vals[sel_idx]) if tbl.scaling else f"{cur_vals[sel_idx]:.1f}"
            badge_txt = f"{xv_txt}{' ' + x_u if x_u else ''} -> {zv_txt}{' ' + z_u if z_u else ''}"
            painter.setFont(_rom_mono_font(9, bold=True))
            bw = painter.fontMetrics().horizontalAdvance(badge_txt) + 10.0
            brect = QRectF(rect.left() + 6.0, rect.top() + 4.0, bw, 15.0)
            painter.setPen(QPen(QColor(t.cyan), 1.0))
            painter.setBrush(QColor(t.bg))
            painter.drawRoundedRect(brect, 2.0, 2.0)
            painter.setPen(QColor(t.cyan))
            painter.drawText(brect, Qt.AlignmentFlag.AlignCenter, badge_txt)

        # Live operating point marker (cyan crosshair + pink ring).
        if getattr(self, "_show_live", True):
            tracker = self._get_tracker()
            if tracker.session is session:
                state = tracker.state_for(tbl.id)
                if state.fx is not None and state.interpolated_output is not None:
                    lx = rect.left() + (state.fx / max(1, n - 1)) * rect.width()
                    frac = (state.interpolated_output - self._vmin) / max(
                        1e-9, self._vmax - self._vmin
                    )
                    ly = rect.bottom() - frac * rect.height()
                    cross_col = QColor("#00e5ff" if t.is_dark else "#0067a5")
                    trail_col = QColor("#ff4f79" if t.is_dark else "#d62849")
                    painter.setPen(QPen(cross_col, 1.2, Qt.PenStyle.DashLine))
                    painter.drawLine(QPointF(lx, rect.top()), QPointF(lx, rect.bottom()))
                    painter.drawLine(QPointF(rect.left(), ly), QPointF(rect.right(), ly))
                    painter.setPen(QPen(trail_col, 2.0))
                    painter.setBrush(QColor(t.bg))
                    painter.drawEllipse(QPointF(lx, ly), 4.5, 4.5)
                    painter.setBrush(Qt.BrushStyle.NoBrush)

        # Y min/max and X-axis tick labels.
        painter.setFont(_rom_mono_font(9, bold=False))
        painter.setPen(QColor(t.wb_axis))
        painter.drawText(QRectF(2, rect.top() - 4, left_pad - 6, 12), Qt.AlignmentFlag.AlignRight, f"{hi:.4g}")
        painter.drawText(QRectF(2, rect.bottom() - 8, left_pad - 6, 12), Qt.AlignmentFlag.AlignRight, f"{lo:.4g}")

        if n >= 2 and x_vals:
            step = max(1, n // max(2, int(rect.width() // 48)))
            indices = list(range(0, n, step))
            if (n - 1) not in indices:
                indices.append(n - 1)
            for idx in indices:
                px = rect.left() + (idx / max(1, n - 1)) * rect.width()
                xv = x_vals[idx] if idx < len(x_vals) else idx
                xlbl = (
                    tbl.x_axis.scaling.format_value(xv)
                    if (tbl.x_axis and isinstance(xv, (int, float)))
                    else str(xv)
                )
                painter.drawText(QRectF(px - 22, rect.bottom() + 2, 44, 14), Qt.AlignmentFlag.AlignCenter, xlbl)
        painter.end()


class Rom2DWidgetCard(WidgetCardBase):
    """2D ROM calibration widget card matching the prototype's [Table][Live] curve/table toggle."""

    def __init__(
        self,
        spec: WidgetSpec,
        *,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        get_catalog: Callable[[], object | None],
        on_rom_edited: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(spec, parent)
        self._get_session = get_session
        self._get_tracker = get_tracker
        self._get_catalog = get_catalog
        self._on_rom_edited = on_rom_edited
        self._table_id = str(spec.options.get("table_id", ""))

        vbox = QVBoxLayout(self.body)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        self._toolbar_wrap = QWidget(self.body)
        bar = QHBoxLayout(self._toolbar_wrap)
        bar.setContentsMargins(6, 3, 6, 3)
        bar.setSpacing(3)

        self.view_toggle_btn = QPushButton("Table", self._toolbar_wrap)
        self.view_toggle_btn.setObjectName("RomTbBtn")
        self.view_toggle_btn.setCheckable(True)
        self.view_toggle_btn.setToolTip("Switch between 2D curve and cell table")
        self.view_toggle_btn.toggled.connect(self._on_view_toggled)
        bar.addWidget(self.view_toggle_btn)

        self.live_btn = QPushButton("Live", self._toolbar_wrap)
        self.live_btn.setObjectName("RomTbBtn")
        self.live_btn.setCheckable(True)
        self.live_btn.setChecked(True)
        self.live_btn.setToolTip("Toggle live telemetry crosshair")
        self.live_btn.toggled.connect(self._on_live_toggled)
        bar.addWidget(self.live_btn)

        bar.addStretch(1)

        self.unit_label = QLabel("", self._toolbar_wrap)
        bar.addWidget(self.unit_label)

        self.live_readout = QLabel("", self._toolbar_wrap)
        bar.addWidget(self.live_readout)
        vbox.addWidget(self._toolbar_wrap)

        self.stack = QStackedWidget(self.body)
        self.curve_canvas = _Rom2DCurveCanvas(get_session, get_tracker, self._table_id, self.stack)
        self.curve_canvas._show_live = True
        self.curve_canvas.edited.connect(self._handle_edited)
        self.table_canvas = _RomTableCanvas(get_session, get_tracker, self._table_id, self.stack)
        self.table_canvas.edited.connect(self._handle_edited)
        self.table_canvas.math_requested.connect(self.open_math_dialog)
        self.table_canvas.axis_setup_requested.connect(self.open_axis_dialog)
        self.stack.addWidget(self.curve_canvas)
        self.stack.addWidget(self.table_canvas)
        vbox.addWidget(self.stack, 1)

        self._sync_tb_styles()
        self._ensure_watched()
        self._update_meta()

    def extra_menu_actions(self, menu: QMenu) -> None:
        menu.addAction("PCLink Math Editor...", self.open_math_dialog)
        menu.addAction("Axis Setup...", self.open_axis_dialog)
        menu.addSeparator()
        for label, mode in (
            ("View: Current", "current"),
            ("View: Compare ROM", "compare"),
            ("View: Delta", "delta"),
            ("View: % Diff", "pct_diff"),
        ):
            menu.addAction(label, lambda m=mode: self.table_canvas.set_view_mode(m))

    def _sync_tb_styles(self) -> None:
        _set_tb_active(self.view_toggle_btn, self.view_toggle_btn.isChecked())
        _set_tb_active(self.live_btn, self.live_btn.isChecked())

    def _on_view_toggled(self, checked: bool) -> None:
        self.view_toggle_btn.setText("Curve" if checked else "Table")
        self.stack.setCurrentIndex(1 if checked else 0)
        self._sync_tb_styles()

    def _on_live_toggled(self, checked: bool) -> None:
        self.curve_canvas._show_live = checked
        self.table_canvas.set_crosshair(checked)
        self.curve_canvas.update()
        self._sync_tb_styles()

    def _ensure_watched(self) -> None:
        session = self._get_session()
        tracker = self._get_tracker()
        if session is not None and self._table_id and tracker.session is session:
            try:
                tracker.watch_table(self._table_id)
            except KeyError:
                pass

    def _handle_edited(self) -> None:
        self._on_rom_edited()
        self._update_meta()
        self.curve_canvas.update()
        self.table_canvas.update()

    def _update_meta(self) -> None:
        t = self._theme
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            return
        unit = tbl.scaling.units if tbl.scaling else ""
        self.unit_label.setText(unit)
        self.unit_label.setStyleSheet(f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px;")

        live_txt = ""
        tracker = self._get_tracker()
        if tracker.session is session:
            try:
                st = tracker.state_for(tbl.id)
                if st.x_val is not None and st.interpolated_output is not None:
                    xu = tbl.x_axis.scaling.units if tbl.x_axis else ""
                    live_txt = f"{st.x_val:.0f}{' ' + xu if xu else ''} -> {st.interpolated_output:.1f}"
            except KeyError:
                pass
        self.live_readout.setText(live_txt)
        self.live_readout.setStyleSheet(
            f"color: {t.cyan}; font-family: {MONO_CSS}; font-size: 10px; font-weight: 600;"
        )

    def open_math_dialog(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        dlg = PclinkMathDialog(
            session, self._table_id, self.table_canvas.selected_cells, parent=self
        )
        if dlg.exec() == dlg.DialogCode.Accepted and dlg.applied_count > 0:
            self._handle_edited()

    def open_axis_dialog(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        dlg = AxisSetupDialog(
            session, self._get_tracker(), self._table_id, self._get_catalog(), parent=self
        )
        if dlg.exec() == dlg.DialogCode.Accepted:
            self._handle_edited()

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._toolbar_wrap.setStyleSheet(
            f"background-color: {theme.panel_head}; border-bottom: 1px solid {theme.thin};"
        )
        self.curve_canvas.set_theme(theme)
        self.table_canvas.set_theme(theme)
        self._update_meta()

    def refresh(self, ctx: WidgetRenderContext) -> None:
        super().refresh(ctx)
        self.render_tick(ctx)

    def render_tick(self, ctx: WidgetRenderContext) -> None:
        self._ensure_watched()
        self._update_meta()
        self.curve_canvas.update()
        self.table_canvas.update()


class RomParamsWidgetCard(WidgetCardBase):
    """Collapsible property grid matching the prototype's dense parameter rows and inspector footer."""

    def __init__(
        self,
        spec: WidgetSpec,
        *,
        get_session: Callable[[], RomSession | None],
        on_rom_edited: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(spec, parent)
        self._get_session = get_session
        self._on_rom_edited = on_rom_edited
        self._collapsed: set[str] = set()
        self._last_session_id: int | None = None
        self._last_mod_count: int = -1

        vbox = QVBoxLayout(self.body)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        self._search_wrap = QWidget(self.body)
        search_row = QHBoxLayout(self._search_wrap)
        search_row.setContentsMargins(6, 5, 6, 5)
        search_row.setSpacing(4)
        self.search_input = QLineEdit(self._search_wrap)
        self.search_input.setPlaceholderText("Filter params...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.rebuild_list)
        search_row.addWidget(self.search_input, 1)

        self.mod_only_btn = QPushButton("Mod", self._search_wrap)
        self.mod_only_btn.setCheckable(True)
        self.mod_only_btn.setFixedHeight(22)
        self.mod_only_btn.setToolTip("Show modified parameters only")
        self.mod_only_btn.toggled.connect(self._on_mod_toggled)
        search_row.addWidget(self.mod_only_btn)
        vbox.addWidget(self._search_wrap)

        self.scroll = QScrollArea(self.body)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._container = QWidget(self.scroll)
        self._container_layout = QVBoxLayout(self._container)
        self._container_layout.setContentsMargins(0, 0, 0, 0)
        self._container_layout.setSpacing(0)
        self.scroll.setWidget(self._container)
        vbox.addWidget(self.scroll, 1)

        self.inspector_label = QLabel("", self.body)
        self.inspector_label.setStyleSheet(
            f"padding: 3px 8px; font-family: {MONO_CSS}; font-size: 10px;"
        )
        vbox.addWidget(self.inspector_label)

        self.rebuild_list()

    def _on_mod_toggled(self, checked: bool) -> None:
        t = self._theme
        if checked:
            self.mod_only_btn.setStyleSheet(
                f"color: {t.amber}; border: 1px solid {t.amber}; font-family: {MONO_CSS}; font-size: 10px; font-weight: 600;"
            )
        else:
            self.mod_only_btn.setStyleSheet(
                f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px; font-weight: 600;"
            )
        self.rebuild_list()

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._search_wrap.setStyleSheet(
            f"background-color: {theme.surface}; border-bottom: 1px solid {theme.thin};"
        )
        self.inspector_label.setStyleSheet(
            f"color: {theme.muted}; background-color: {theme.panel_head}; "
            f"border-top: 1px solid {theme.thin}; padding: 3px 8px; "
            f"font-family: {MONO_CSS}; font-size: 10px;"
        )
        self._on_mod_toggled(self.mod_only_btn.isChecked())

    def rebuild_list(self) -> None:
        while self._container_layout.count():
            item = self._container_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        session = self._get_session()
        if session is None:
            lbl = QLabel("Open a ROM (.bin) to inspect parameters", self._container)
            lbl.setProperty("role", "muted")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setStyleSheet("padding: 14px;")
            self._container_layout.addWidget(lbl)
            self._container_layout.addStretch(1)
            self.inspector_label.setText("")
            self._last_session_id = None
            return

        self._last_session_id = id(session)
        self._last_mod_count = session.total_modified_cells()
        query = self.search_input.text().strip().lower()
        mod_only = self.mod_only_btn.isChecked()
        mod_counts = session.modified_table_counts()
        t = self._theme

        grouped: dict[str, list[TableDef]] = {}
        for tbl in session.definition.tables:
            if not tbl.is_param:
                continue
            if mod_only and mod_counts.get(tbl.id, 0) == 0:
                continue
            if query and query not in tbl.name.lower() and query not in tbl.category.lower():
                continue
            grouped.setdefault(tbl.category, []).append(tbl)

        # Collapse noisy Diagnostics / DTC section by default unless user is searching.
        if not query and not mod_only and not self._collapsed:
            for cat in grouped:
                if "dtc" in cat.lower() or "diagnostic" in cat.lower():
                    self._collapsed.add(cat)

        first_tbl: TableDef | None = None
        for category, tables in grouped.items():
            if first_tbl is None and tables:
                first_tbl = tables[0]
            is_collapsed = (category in self._collapsed) and not (query or mod_only)
            sec_wrap = QFrame(self._container)
            sec_wrap.setStyleSheet(
                f"background-color: {t.panel_head}; border-top: 1px solid {t.thin}; border-bottom: 1px solid {t.thin};"
            )
            sh = QHBoxLayout(sec_wrap)
            sh.setContentsMargins(8, 2, 8, 2)
            sh.setSpacing(4)
            caret = "\u25b8" if is_collapsed else "\u25be"
            sec_btn = QPushButton(
                f"{caret}  {category}",
                sec_wrap,
            )
            sec_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            sec_btn.setStyleSheet(
                f"text-align: left; border: none; background: transparent; padding: 1px 0; "
                f"color: {t.text}; font-size: 11px; font-weight: 600;"
            )
            sec_btn.clicked.connect(
                lambda _c=False, cat=category: self._toggle_section(cat)
            )
            sh.addWidget(sec_btn, 1)
            cnt_lbl = QLabel(str(len(tables)), sec_wrap)
            cnt_lbl.setStyleSheet(f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px;")
            sh.addWidget(cnt_lbl)
            self._container_layout.addWidget(sec_wrap)

            if is_collapsed:
                continue
            for tbl in tables:
                self._add_param_row(session, tbl, is_modified=mod_counts.get(tbl.id, 0) > 0)

        if first_tbl is not None:
            self._set_inspector(first_tbl)
        self._container_layout.addStretch(1)

    def _set_inspector(self, tbl: TableDef) -> None:
        raw_addr = getattr(tbl, "address", None)
        addr = f"0x{raw_addr:06X}" if isinstance(raw_addr, int) else ""
        st = getattr(tbl, "storagetype", "") or ""
        parts = [tbl.name]
        if addr:
            parts.append(addr)
        if st:
            parts.append(st)
        self.inspector_label.setText(" \u00b7 ".join(parts))

    def _toggle_section(self, category: str) -> None:
        if category in self._collapsed:
            self._collapsed.remove(category)
        else:
            self._collapsed.add(category)
        self.rebuild_list()

    def _add_param_row(
        self, session: RomSession, tbl: TableDef, *, is_modified: bool
    ) -> None:
        t = self._theme
        row_widget = QFrame(self._container)
        row_widget.setStyleSheet(
            f"QFrame {{ border-bottom: 1px solid {t.thin}; background: transparent; }}"
        )
        hbox = QHBoxLayout(row_widget)
        hbox.setContentsMargins(10, 3, 8, 3)
        hbox.setSpacing(6)

        star = "* " if is_modified else ""
        lbl = QLabel(f"{star}{tbl.name}", row_widget)
        lbl.setWordWrap(False)
        lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lbl.setStyleSheet(
            f"color: {t.amber if is_modified else t.soft}; font-size: 11px; "
            f"font-weight: {'600' if is_modified else '400'}; border: none;"
        )
        if tbl.description:
            lbl.setToolTip(tbl.description)
        hbox.addWidget(lbl, 1)

        if tbl.is_switch and tbl.states and len(tbl.states) == 2 and all(len(st.name) <= 9 for st in tbl.states):
            cur_name, _raw = session.read_switch_state(tbl.id)
            seg_box = QHBoxLayout()
            seg_box.setSpacing(1)
            for idx, st in enumerate(tbl.states):
                active = st.name == cur_name
                short_txt = "ON" if st.name.lower() in ("enabled", "on") else ("OFF" if st.name.lower() in ("disabled", "off") else st.name)
                b = QPushButton(short_txt, row_widget)
                b.setFixedHeight(20)
                is_on = short_txt == "ON" or (short_txt != "OFF" and idx == 0)
                col = t.green if (active and is_on) else (t.text if active else t.muted)
                border = t.green if (active and is_on) else (t.line if active else t.thin)
                b.setStyleSheet(
                    f"color: {col}; border: 1px solid {border}; border-radius: 2px; "
                    f"padding: 0 7px; font-family: {MONO_CSS}; font-size: 10px; font-weight: 600;"
                )
                b.clicked.connect(
                    lambda _c=False, tid=tbl.id, sname=st.name, tb=tbl: (
                        self._set_inspector(tb),
                        self._commit_switch(tid, sname),
                    )
                )
                seg_box.addWidget(b)
            hbox.addLayout(seg_box)
        elif tbl.is_switch and tbl.states:
            combo = QComboBox(row_widget)
            combo.setFixedHeight(21)
            combo.setMaximumWidth(135)
            cur_name, _raw = session.read_switch_state(tbl.id)
            for st in tbl.states:
                combo.addItem(st.name, st.name)
            if cur_name is not None:
                idx = combo.findData(cur_name)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            combo.currentIndexChanged.connect(
                lambda _i, tid=tbl.id, cb=combo, tb=tbl: (
                    self._set_inspector(tb),
                    self._commit_switch(tid, cb.currentData()),
                )
            )
            hbox.addWidget(combo)
        elif tbl.is_bitwise and tbl.bits:
            bits_box = QVBoxLayout()
            bits_box.setSpacing(2)
            state_map = session.read_bitwise_state(tbl.id)
            for bit in tbl.bits:
                chk = QCheckBox(bit.name, row_widget)
                chk.setChecked(state_map.get(bit.name, False))
                chk.toggled.connect(
                    lambda val, tid=tbl.id, bname=bit.name, tb=tbl: (
                        self._set_inspector(tb),
                        self._commit_bit(tid, bname, val),
                    )
                )
                bits_box.addWidget(chk)
            hbox.addLayout(bits_box)
        else:
            scaling = tbl.scaling or ScalingDef()
            val = session.read_cell(tbl.id, 0, 0)
            edit = QLineEdit(scaling.format_value(val), row_widget)
            edit.setAlignment(Qt.AlignmentFlag.AlignRight)
            edit.setFixedSize(76, 21)
            edit.setStyleSheet(
                f"border: none; border-bottom: 1px solid {t.thin}; background: transparent; "
                f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600; padding: 0 3px;"
            )
            edit.editingFinished.connect(
                lambda tid=tbl.id, ed=edit, tb=tbl: (
                    self._set_inspector(tb),
                    self._commit_scalar(tid, ed.text()),
                )
            )
            hbox.addWidget(edit)
            if scaling.units:
                unit_lbl = QLabel(scaling.units, row_widget)
                unit_lbl.setStyleSheet(
                    f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px; border: none;"
                )
                hbox.addWidget(unit_lbl)

        self._container_layout.addWidget(row_widget)

    def _commit_switch(self, table_id: str, state_name: str) -> None:
        session = self._get_session()
        if session is not None and state_name:
            if session.write_switch_state(table_id, state_name):
                self._on_rom_edited()
                self.rebuild_list()

    def _commit_bit(self, table_id: str, bit_name: str, enabled: bool) -> None:
        session = self._get_session()
        if session is not None:
            if session.write_bitwise_bit(table_id, bit_name, enabled):
                self._on_rom_edited()
                self.rebuild_list()

    def _commit_scalar(self, table_id: str, text: str) -> None:
        session = self._get_session()
        if session is None:
            return
        try:
            val = float(text.strip())
        except ValueError:
            return
        if session.write_table_cells(table_id, {(0, 0): val}, label="Edit parameter"):
            self._on_rom_edited()
            self.rebuild_list()

    def refresh(self, ctx: WidgetRenderContext) -> None:
        super().refresh(ctx)
        self.render_tick(ctx)

    def render_tick(self, ctx: WidgetRenderContext) -> None:
        session = self._get_session()
        cur_id = id(session) if session is not None else None
        cur_mod = session.total_modified_cells() if session is not None else -1
        if cur_id != self._last_session_id or cur_mod != self._last_mod_count:
            self.rebuild_list()
