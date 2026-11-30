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
    QSplitter,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.rom.dialogs import AxisSetupDialog, PclinkMathDialog
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens
from tools.can_dashboard.rom.defs import ScalingDef, TableDef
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


def heatmap_color(t: float, theme: ThemeTokens) -> QColor:
    """Return a high-contrast blue -> cyan -> green -> amber -> red cell background."""
    u = max(0.0, min(1.0, float(t)))
    dark = theme.is_dark
    stops = (
        (
            (0.00, (24, 48, 84)),
            (0.25, (22, 74, 96)),
            (0.50, (26, 86, 56)),
            (0.75, (112, 78, 22)),
            (1.00, (124, 34, 34)),
        )
        if dark
        else (
            (0.00, (198, 222, 248)),
            (0.25, (192, 236, 238)),
            (0.50, (200, 238, 206)),
            (0.75, (250, 228, 178)),
            (1.00, (246, 192, 192)),
        )
    )
    for idx in range(len(stops) - 1):
        t0, c0 = stops[idx]
        t1, c1 = stops[idx + 1]
        if u <= t1:
            f = 0.0 if t1 == t0 else (u - t0) / (t1 - t0)
            r = int(round(c0[0] + f * (c1[0] - c0[0])))
            g = int(round(c0[1] + f * (c1[1] - c0[1])))
            b = int(round(c0[2] + f * (c1[2] - c0[2])))
            return QColor(r, g, b)
    return QColor(*stops[-1][1])


def delta_color(delta: float, scale: float, theme: ThemeTokens) -> QColor:
    """Diverging blue (negative) / neutral / red-amber (positive) color for Delta / % Diff."""
    if abs(delta) < 1e-9 or scale <= 1e-9:
        return QColor(theme.cell)
    u = max(-1.0, min(1.0, delta / scale))
    dark = theme.is_dark
    if u > 0:
        base = (128, 42, 36) if dark else (246, 190, 184)
    else:
        base = (28, 68, 122) if dark else (188, 218, 248)
    bg = QColor(theme.cell)
    a = abs(u) * 0.85
    r = int(round(bg.red() * (1 - a) + base[0] * a))
    g = int(round(bg.green() * (1 - a) + base[1] * a))
    b = int(round(bg.blue() * (1 - a) + base[2] * a))
    return QColor(r, g, b)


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
        self._overlay_mode: str = "live"  # "live" | "hits" | "avg" | "off"

        self._anchor: tuple[int, int] = (0, 0)
        self._cursor: tuple[int, int] = (0, 0)
        self._selected: set[tuple[int, int]] = {(0, 0)}
        self._selecting = False
        self._header_w = 54.0
        self._header_h = 22.0

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._open_context_menu)
        self.setMinimumHeight(90)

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
        left = self._header_w if tbl.is_3d else 4.0
        top = self._header_h
        avail_w = max(20.0, self.width() - left - 2.0)
        avail_h = max(20.0, self.height() - top - 2.0)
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
        painter.fillRect(self.rect(), QColor(t.surface))

        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Open a ROM (.bin) to edit")
            painter.end()
            return

        left, top, cell_w, cell_h = self._grid_geometry(tbl)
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

        # Draw axis headers.
        hdr_font = QFont(self.font())
        hdr_font.setPointSize(max(7, min(9, int(min(cell_h, 16) * 0.65))))
        painter.setFont(hdr_font)
        painter.fillRect(QRectF(0, 0, self.width(), top), QColor(t.cell))
        if tbl.is_3d:
            painter.fillRect(QRectF(0, top, left, self.height() - top), QColor(t.cell))

        painter.setPen(QColor(t.soft))
        for c in range(tbl.cols):
            rect = QRectF(left + c * cell_w, 0, cell_w, top)
            xv = x_vals[c] if c < len(x_vals) else c
            label = (
                tbl.x_axis.scaling.format_value(xv)
                if (tbl.x_axis is not None and isinstance(xv, (int, float)))
                else str(xv)
            )
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)

        if tbl.is_3d:
            for r in range(tbl.rows):
                rect = QRectF(0, top + r * cell_h, left - 2, cell_h)
                yv = y_vals[r] if r < len(y_vals) else r
                label = (
                    tbl.y_axis.scaling.format_value(yv)
                    if (tbl.y_axis is not None and isinstance(yv, (int, float)))
                    else str(yv)
                )
                painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, label)

        # Draw table cells.
        tracker = self._get_tracker()
        state: MapTrackingState | None = None
        if tracker.session is session:
            try:
                state = tracker.state_for(tbl.id)
            except KeyError:
                state = None

        cell_font = QFont(self.font())
        cell_font.setPointSize(max(7, min(10, int(min(cell_h, cell_w * 0.45) * 0.52))))
        painter.setFont(cell_font)

        border_pen = QPen(QColor(t.line), 0.7)
        sel_pen = QPen(QColor(t.cyan), 1.8)
        mod_color = QColor(t.amber)
        max_hits = state.max_hits() if state is not None else 0

        for r in range(tbl.rows):
            for c in range(tbl.cols):
                rect = QRectF(left + c * cell_w, top + r * cell_h, cell_w, cell_h)
                val = matrix[r][c]
                if val is None or not math.isfinite(val):
                    bg = QColor(t.cell)
                    txt = "--"
                elif self._view_mode in ("delta", "pct_diff"):
                    bg = delta_color(val, max_abs, t)
                    txt = f"{val:+.1f}%" if self._view_mode == "pct_diff" else f"{val:+.2g}"
                else:
                    bg = heatmap_color((val - vmin) / vspan, t)
                    txt = scaling.format_value(val)

                painter.fillRect(rect, bg)
                painter.setPen(border_pen)
                painter.drawRect(rect)

                # Overlay hits/avg badge when requested.
                if state is not None and self._overlay_mode == "hits" and max_hits > 0:
                    hits = state.hits[r][c]
                    if hits > 0:
                        ov = QColor(t.cyan)
                        ov.setAlpha(int(40 + 140 * (hits / max_hits)))
                        painter.fillRect(rect.adjusted(1, 1, -1, -1), ov)
                        txt = str(hits)
                elif state is not None and self._overlay_mode == "avg":
                    mean = state.overlay_mean(r, c)
                    if mean is not None:
                        txt = f"{mean:+.1f}"

                painter.setPen(QColor(t.text))
                painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, txt)

                # Modified cell corner triangle indicator.
                if (r, c) in modified:
                    tri = QPolygonF([
                        QPointF(rect.right(), rect.top()),
                        QPointF(rect.right() - 5.0, rect.top()),
                        QPointF(rect.right(), rect.top() + 5.0),
                    ])
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(mod_color)
                    painter.drawPolygon(tri)
                    painter.setBrush(Qt.BrushStyle.NoBrush)

                if (r, c) in self._selected:
                    painter.setPen(sel_pen)
                    painter.drawRect(rect.adjusted(1.0, 1.0, -1.0, -1.0))

        # Live operating point crosshair + snake trail overlay (no geometry rebuild).
        if state is not None and self._overlay_mode != "off" and state.fx is not None:
            self._paint_live_overlay(painter, state, left, top, cell_w, cell_h)

        painter.end()

    def _paint_live_overlay(
        self,
        painter: QPainter,
        state: MapTrackingState,
        left: float,
        top: float,
        cell_w: float,
        cell_h: float,
    ) -> None:
        t = self._theme
        pts = list(state.trail)
        if len(pts) >= 2:
            for idx in range(len(pts) - 1):
                p0 = pts[idx]
                p1 = pts[idx + 1]
                alpha = int(45 + 185 * ((idx + 1) / len(pts)))
                col = QColor(t.cyan)
                col.setAlpha(alpha)
                painter.setPen(QPen(col, 2.0))
                x0 = left + (p0.fx + 0.5) * cell_w
                y0 = top + (p0.fy + 0.5) * cell_h
                x1 = left + (p1.fx + 0.5) * cell_w
                y1 = top + (p1.fy + 0.5) * cell_h
                painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))

        assert state.fx is not None
        fy = state.fy if state.fy is not None else 0.0
        cx = left + (state.fx + 0.5) * cell_w
        cy = top + (fy + 0.5) * cell_h
        ring = QColor(t.green)
        painter.setPen(QPen(ring, 2.0))
        painter.drawLine(QPointF(cx - 8, cy), QPointF(cx + 8, cy))
        painter.drawLine(QPointF(cx, cy - 8), QPointF(cx, cy + 8))
        painter.setBrush(QColor(t.surface))
        painter.drawEllipse(QPointF(cx, cy), 4.5, 4.5)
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
    """3D ROM calibration widget card with Heatmap Table and interactive 3D Surface."""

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
        vbox.setSpacing(4)

        bar = QHBoxLayout()
        bar.setSpacing(4)

        self.surface_btn = QToolButton(self.body)
        self.surface_btn.setText("3D")
        self.surface_btn.setCheckable(True)
        self.surface_btn.setToolTip("Toggle Table / 3D Surface view")
        self.surface_btn.toggled.connect(self._on_surface_toggled)
        bar.addWidget(self.surface_btn)

        self.proj_combo = QComboBox(self.body)
        self.proj_combo.addItem("Persp", "persp")
        self.proj_combo.addItem("Iso", "iso")
        self.proj_combo.currentIndexChanged.connect(
            lambda _i: self.surface_canvas.set_projection(self.proj_combo.currentData())
        )
        self.proj_combo.hide()
        bar.addWidget(self.proj_combo)

        self.surf_mode_combo = QComboBox(self.body)
        self.surf_mode_combo.addItem("Orbit", "orbit")
        self.surf_mode_combo.addItem("Edit Z", "edit")
        self.surf_mode_combo.currentIndexChanged.connect(
            lambda _i: self.surface_canvas.set_interaction_mode(self.surf_mode_combo.currentData())
        )
        self.surf_mode_combo.hide()
        bar.addWidget(self.surf_mode_combo)

        self.view_combo = QComboBox(self.body)
        for label, mode in (
            ("Current", "current"),
            ("Compare", "compare"),
            ("Delta", "delta"),
            ("% Diff", "pct_diff"),
        ):
            self.view_combo.addItem(label, mode)
        self.view_combo.currentIndexChanged.connect(
            lambda _i: self.table_canvas.set_view_mode(self.view_combo.currentData())
        )
        bar.addWidget(self.view_combo)

        self.overlay_combo = QComboBox(self.body)
        for label, mode in (("Live", "live"), ("Hits", "hits"), ("Avg", "avg"), ("Off", "off")):
            self.overlay_combo.addItem(label, mode)
        self.overlay_combo.currentIndexChanged.connect(
            lambda _i: self.table_canvas.set_overlay_mode(self.overlay_combo.currentData())
        )
        bar.addWidget(self.overlay_combo)

        bar.addStretch(1)

        self.math_btn = QToolButton(self.body)
        self.math_btn.setText("Math")
        self.math_btn.clicked.connect(self.open_math_dialog)
        bar.addWidget(self.math_btn)

        self.axis_btn = QToolButton(self.body)
        self.axis_btn.setText("Axis")
        self.axis_btn.clicked.connect(self.open_axis_dialog)
        bar.addWidget(self.axis_btn)

        self.reset_btn = QToolButton(self.body)
        self.reset_btn.setText("Clr")
        self.reset_btn.setToolTip("Reset live trail and hit counts for this map")
        self.reset_btn.clicked.connect(self._reset_tracking)
        bar.addWidget(self.reset_btn)

        vbox.addLayout(bar)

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

        self._ensure_watched()

    def _ensure_watched(self) -> None:
        session = self._get_session()
        tracker = self._get_tracker()
        if session is not None and self._table_id and tracker.session is session:
            try:
                tracker.watch_table(self._table_id)
            except KeyError:
                pass

    def _on_surface_toggled(self, checked: bool) -> None:
        self.stack.setCurrentIndex(1 if checked else 0)
        self.proj_combo.setVisible(checked)
        self.surf_mode_combo.setVisible(checked)

    def _handle_edited(self) -> None:
        self._on_rom_edited()
        self.table_canvas.update()
        self.surface_canvas.update()

    def _reset_tracking(self) -> None:
        if self._table_id:
            self._get_tracker().reset(self._table_id, scope="all")
            self.table_canvas.update()
            self.surface_canvas.update()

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
        self.table_canvas.set_theme(theme)
        self.surface_canvas.set_theme(theme)

    def render_tick(self, ctx: WidgetRenderContext) -> None:
        self._ensure_watched()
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
        painter.fillRect(self.rect(), QColor(t.surface))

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
        cmp_vals = (
            session.read_table_matrix(tbl.id, source="compare")[0]
            if session.compare_bytes is not None
            else session.read_table_matrix(tbl.id, source="stock")[0]
        )
        all_vals = [*cur_vals, *cmp_vals]
        lo = min(all_vals) if all_vals else 0.0
        hi = max(all_vals) if all_vals else 1.0
        pad = max(1e-3, (hi - lo) * 0.12)
        self._vmin = lo - pad
        self._vmax = hi + pad

        rect = QRectF(42, 10, max(20, self.width() - 52), max(20, self.height() - 28))
        self._plot_rect = rect
        painter.setPen(QPen(QColor(t.line), 1.0))
        painter.drawRect(rect)

        n = len(cur_vals)
        def _to_pt(idx: int, val: float) -> QPointF:
            x = rect.left() + (idx / max(1, n - 1)) * rect.width()
            frac = (val - self._vmin) / max(1e-9, self._vmax - self._vmin)
            y = rect.bottom() - frac * rect.height()
            return QPointF(x, y)

        # Compare/stock dashed curve.
        if cmp_vals:
            path = QPainterPath()
            for i, v in enumerate(cmp_vals):
                p = _to_pt(i, v)
                if i == 0:
                    path.moveTo(p)
                else:
                    path.lineTo(p)
            painter.setPen(QPen(QColor(t.muted), 1.2, Qt.PenStyle.DashLine))
            painter.drawPath(path)

        # Current curve + draggable nodes.
        self._point_coords = [_to_pt(i, v) for i, v in enumerate(cur_vals)]
        if self._point_coords:
            path = QPainterPath()
            path.moveTo(self._point_coords[0])
            for p in self._point_coords[1:]:
                path.lineTo(p)
            painter.setPen(QPen(QColor(t.cyan), 2.0))
            painter.drawPath(path)

            painter.setBrush(QColor(t.cyan))
            for i, p in enumerate(self._point_coords):
                radius = 4.5 if i == self._drag_idx else 3.0
                painter.drawEllipse(p, radius, radius)
            painter.setBrush(Qt.BrushStyle.NoBrush)

        # Live operating point marker.
        tracker = self._get_tracker()
        if tracker.session is session:
            state = tracker.state_for(tbl.id)
            if state.fx is not None and state.interpolated_output is not None:
                lx = rect.left() + (state.fx / max(1, n - 1)) * rect.width()
                frac = (state.interpolated_output - self._vmin) / max(
                    1e-9, self._vmax - self._vmin
                )
                ly = rect.bottom() - frac * rect.height()
                painter.setPen(QPen(QColor(t.green), 1.5, Qt.PenStyle.DotLine))
                painter.drawLine(QPointF(lx, rect.top()), QPointF(lx, rect.bottom()))
                painter.setPen(QPen(QColor(t.green), 2.0))
                painter.setBrush(QColor(t.green))
                painter.drawEllipse(QPointF(lx, ly), 4.5, 4.5)
                painter.setBrush(Qt.BrushStyle.NoBrush)

        # Y min/max labels.
        painter.setPen(QColor(t.soft))
        painter.drawText(QRectF(2, rect.top() - 4, 38, 14), Qt.AlignmentFlag.AlignRight, f"{hi:.1f}")
        painter.drawText(QRectF(2, rect.bottom() - 10, 38, 14), Qt.AlignmentFlag.AlignRight, f"{lo:.1f}")
        painter.end()


class Rom2DWidgetCard(WidgetCardBase):
    """2D ROM calibration widget card combining interactive curve and cell table."""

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
        vbox.setSpacing(4)

        bar = QHBoxLayout()
        bar.setSpacing(4)
        self.view_combo = QComboBox(self.body)
        for label, mode in (
            ("Current", "current"),
            ("Compare", "compare"),
            ("Delta", "delta"),
            ("% Diff", "pct_diff"),
        ):
            self.view_combo.addItem(label, mode)
        self.view_combo.currentIndexChanged.connect(
            lambda _i: self.table_canvas.set_view_mode(self.view_combo.currentData())
        )
        bar.addWidget(self.view_combo)
        bar.addStretch(1)

        self.math_btn = QToolButton(self.body)
        self.math_btn.setText("Math")
        self.math_btn.clicked.connect(self.open_math_dialog)
        bar.addWidget(self.math_btn)

        self.axis_btn = QToolButton(self.body)
        self.axis_btn.setText("Axis")
        self.axis_btn.clicked.connect(self.open_axis_dialog)
        bar.addWidget(self.axis_btn)
        vbox.addLayout(bar)

        self.splitter = QSplitter(Qt.Orientation.Vertical, self.body)
        self.curve_canvas = _Rom2DCurveCanvas(get_session, get_tracker, self._table_id, self.splitter)
        self.curve_canvas.edited.connect(self._handle_edited)
        self.table_canvas = _RomTableCanvas(get_session, get_tracker, self._table_id, self.splitter)
        self.table_canvas.edited.connect(self._handle_edited)
        self.table_canvas.math_requested.connect(self.open_math_dialog)
        self.table_canvas.axis_setup_requested.connect(self.open_axis_dialog)
        self.splitter.addWidget(self.curve_canvas)
        self.splitter.addWidget(self.table_canvas)
        self.splitter.setSizes([140, 80])
        vbox.addWidget(self.splitter, 1)

        self._ensure_watched()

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
        self.curve_canvas.update()
        self.table_canvas.update()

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
        self.curve_canvas.set_theme(theme)
        self.table_canvas.set_theme(theme)

    def render_tick(self, ctx: WidgetRenderContext) -> None:
        self._ensure_watched()
        self.curve_canvas.update()
        self.table_canvas.update()


class RomParamsWidgetCard(WidgetCardBase):
    """Collapsible property grid for 1D scalars, Switch, and BitwiseSwitch ROM parameters."""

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
        vbox.setSpacing(4)

        search_row = QHBoxLayout()
        search_row.setSpacing(4)
        self.search_input = QLineEdit(self.body)
        self.search_input.setPlaceholderText("Filter parameters...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.rebuild_list)
        search_row.addWidget(self.search_input, 1)

        self.mod_only_btn = QToolButton(self.body)
        self.mod_only_btn.setText("*")
        self.mod_only_btn.setCheckable(True)
        self.mod_only_btn.setToolTip("Show modified parameters only")
        self.mod_only_btn.toggled.connect(self.rebuild_list)
        search_row.addWidget(self.mod_only_btn)
        vbox.addLayout(search_row)

        self.scroll = QScrollArea(self.body)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._container = QWidget(self.scroll)
        self._container_layout = QVBoxLayout(self._container)
        self._container_layout.setContentsMargins(2, 2, 2, 2)
        self._container_layout.setSpacing(4)
        self.scroll.setWidget(self._container)
        vbox.addWidget(self.scroll, 1)

        self.rebuild_list()

    def rebuild_list(self) -> None:
        while self._container_layout.count():
            item = self._container_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()

        session = self._get_session()
        if session is None:
            lbl = QLabel("Open a ROM (.bin) to inspect parameters", self._container)
            lbl.setProperty("role", "muted")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._container_layout.addWidget(lbl)
            self._container_layout.addStretch(1)
            self._last_session_id = None
            return

        self._last_session_id = id(session)
        self._last_mod_count = session.total_modified_cells()
        query = self.search_input.text().strip().lower()
        mod_only = self.mod_only_btn.isChecked()
        mod_counts = session.modified_table_counts()

        grouped: dict[str, list[TableDef]] = {}
        for tbl in session.definition.tables:
            if not tbl.is_param:
                continue
            if mod_only and mod_counts.get(tbl.id, 0) == 0:
                continue
            if query and query not in tbl.name.lower() and query not in tbl.category.lower():
                continue
            grouped.setdefault(tbl.category, []).append(tbl)

        for category, tables in grouped.items():
            is_collapsed = category in self._collapsed
            sec_btn = QPushButton(
                f"{'▸' if is_collapsed else '▾'} {category} ({len(tables)})",
                self._container,
            )
            sec_btn.setFlat(True)
            sec_btn.setStyleSheet("text-align: left; font-weight: 600; padding: 2px 4px;")
            sec_btn.clicked.connect(
                lambda _c=False, cat=category: self._toggle_section(cat)
            )
            self._container_layout.addWidget(sec_btn)
            if is_collapsed:
                continue

            for tbl in tables:
                self._add_param_row(session, tbl, is_modified=mod_counts.get(tbl.id, 0) > 0)

        self._container_layout.addStretch(1)

    def _toggle_section(self, category: str) -> None:
        if category in self._collapsed:
            self._collapsed.remove(category)
        else:
            self._collapsed.add(category)
        self.rebuild_list()

    def _add_param_row(
        self, session: RomSession, tbl: TableDef, *, is_modified: bool
    ) -> None:
        row_widget = QWidget(self._container)
        hbox = QHBoxLayout(row_widget)
        hbox.setContentsMargins(10, 2, 4, 2)
        hbox.setSpacing(6)

        star = "* " if is_modified else ""
        lbl = QLabel(f"{star}{tbl.name}", row_widget)
        lbl.setWordWrap(False)
        if is_modified:
            lbl.setStyleSheet(f"color: {self._theme.amber}; font-weight: 600;")
        hbox.addWidget(lbl, 1)

        if tbl.description:
            help_lbl = QLabel("?", row_widget)
            help_lbl.setToolTip(tbl.description)
            help_lbl.setProperty("role", "chip")
            hbox.addWidget(help_lbl)

        if tbl.is_switch and tbl.states:
            combo = QComboBox(row_widget)
            cur_name, _raw = session.read_switch_state(tbl.id)
            for st in tbl.states:
                combo.addItem(st.name, st.name)
            if cur_name is not None:
                idx = combo.findData(cur_name)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            combo.currentIndexChanged.connect(
                lambda _i, tid=tbl.id, cb=combo: self._commit_switch(tid, cb.currentData())
            )
            hbox.addWidget(combo)
        elif tbl.is_bitwise and tbl.bits:
            bits_box = QHBoxLayout()
            bits_box.setSpacing(4)
            state_map = session.read_bitwise_state(tbl.id)
            for bit in tbl.bits:
                chk = QCheckBox(bit.name, row_widget)
                chk.setChecked(state_map.get(bit.name, False))
                chk.toggled.connect(
                    lambda val, tid=tbl.id, bname=bit.name: self._commit_bit(tid, bname, val)
                )
                bits_box.addWidget(chk)
            hbox.addLayout(bits_box)
        else:
            scaling = tbl.scaling or ScalingDef()
            val = session.read_cell(tbl.id, 0, 0)
            edit = QLineEdit(scaling.format_value(val), row_widget)
            edit.setFixedWidth(92)
            edit.editingFinished.connect(
                lambda tid=tbl.id, ed=edit: self._commit_scalar(tid, ed.text())
            )
            hbox.addWidget(edit)
            unit_lbl = QLabel(scaling.units, row_widget)
            unit_lbl.setProperty("role", "muted")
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

    def render_tick(self, ctx: WidgetRenderContext) -> None:
        session = self._get_session()
        cur_id = id(session) if session is not None else None
        cur_mod = session.total_modified_cells() if session is not None else -1
        if cur_id != self._last_session_id or cur_mod != self._last_mod_count:
            self.rebuild_list()
