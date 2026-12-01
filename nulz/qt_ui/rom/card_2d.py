"""2D ROM calibration card: interactive curve canvas, table view toggle, and live marker."""

from __future__ import annotations

import math
from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.rom.dialogs import AxisSetupDialog, PclinkMathDialog
from tools.can_dashboard.qt_ui.rom.heatmap import rom_mono_font, set_tb_active
from tools.can_dashboard.qt_ui.rom.table_canvas import _RomTableCanvas
from tools.can_dashboard.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens
from tools.can_dashboard.rom.engine import RomSession
from tools.can_dashboard.rom.ops import TableViewMode
from tools.can_dashboard.rom.tracker import RomLiveTracker
from tools.can_dashboard.workspace import WidgetSpec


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
        self._show_live: bool = True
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

        cur_vals = session.read_table_matrix_cached(tbl.id)[0]
        x_vals = session.read_axis_values_cached(tbl.id, "x")
        cmp_vals = (
            session.read_table_matrix_cached(tbl.id, source="compare")[0]
            if session.compare_bytes is not None
            else session.read_table_matrix_cached(tbl.id, source="stock")[0]
        )
        all_vals = [*cur_vals, *cmp_vals]
        lo = min(all_vals) if all_vals else 0.0
        hi = max(all_vals) if all_vals else 1.0
        pad = max(1e-3, (hi - lo) * 0.14)
        self._vmin = lo - pad
        self._vmax = hi + pad

        left_pad = 40.0
        rect = QRectF(
            left_pad,
            10.0,
            max(20.0, self.width() - left_pad - 12.0),
            max(20.0, self.height() - 28.0),
        )
        self._plot_rect = rect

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
            painter.setFont(rom_mono_font(9, bold=True))
            bw = painter.fontMetrics().horizontalAdvance(badge_txt) + 10.0
            brect = QRectF(rect.left() + 6.0, rect.top() + 4.0, bw, 15.0)
            painter.setPen(QPen(QColor(t.cyan), 1.0))
            painter.setBrush(QColor(t.bg))
            painter.drawRoundedRect(brect, 2.0, 2.0)
            painter.setPen(QColor(t.cyan))
            painter.drawText(brect, Qt.AlignmentFlag.AlignCenter, badge_txt)

        if self._show_live:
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

        painter.setFont(rom_mono_font(9, bold=False))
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
        self._last_meta_sig: tuple | None = None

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
        self.view_toggle_btn.setToolTip("Switch between 2D curve and cell table (K)")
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
        self.curve_canvas.edited.connect(self._handle_edited)
        self.table_canvas = _RomTableCanvas(get_session, get_tracker, self._table_id, self.stack)
        self.table_canvas.edited.connect(self._handle_edited)
        self.table_canvas.math_requested.connect(self.open_math_dialog)
        self.table_canvas.axis_setup_requested.connect(self.open_axis_dialog)
        self.table_canvas.view_toggle_requested.connect(
            lambda: self.view_toggle_btn.setChecked(not self.view_toggle_btn.isChecked())
        )
        self.stack.addWidget(self.curve_canvas)
        self.stack.addWidget(self.table_canvas)
        vbox.addWidget(self.stack, 1)

        self._sync_tb_styles()
        self._ensure_watched()
        self._update_meta()

    def set_view_mode(self, mode: TableViewMode) -> None:
        self.table_canvas.set_view_mode(mode)

    def extra_menu_actions(self, menu: QMenu) -> None:
        menu.addAction("Edit Value...\tEnter", self.open_math_dialog)
        menu.addAction("Axis Setup...\tX", self.open_axis_dialog)
        menu.addSeparator()
        menu.addAction(
            "Switch to Curve View\tK" if self.view_toggle_btn.isChecked() else "Switch to Table View\tK",
            lambda: self.view_toggle_btn.setChecked(not self.view_toggle_btn.isChecked()),
        )
        live_act = menu.addAction("Logged Value Cross Hairs")
        live_act.setCheckable(True)
        live_act.setChecked(self.live_btn.isChecked())
        live_act.triggered.connect(self.live_btn.setChecked)
        menu.addSeparator()
        cur_vm = self.table_canvas._view_mode
        for label, mode in (
            ("View: Current", "current"),
            ("View: Compare ROM", "compare"),
            ("View: Delta", "delta"),
            ("View: % Diff", "pct_diff"),
        ):
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(cur_vm == mode)
            act.triggered.connect(lambda _c=False, m=mode: self.set_view_mode(m))
        menu.addSeparator()
        menu.addAction("Reset Live Trail & Hits", self._reset_tracking)
        menu.addAction("Revert Entire Table to Stock", self._revert_table)

    def _sync_tb_styles(self) -> None:
        set_tb_active(self.view_toggle_btn, self.view_toggle_btn.isChecked())
        set_tb_active(self.live_btn, self.live_btn.isChecked())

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
        self._last_meta_sig = None
        self._update_meta()
        self.curve_canvas.update()
        self.table_canvas.update()

    def _revert_table(self) -> None:
        session = self._get_session()
        if session is not None and self._table_id and session.revert_table(self._table_id):
            self._handle_edited()

    def _reset_tracking(self) -> None:
        if self._table_id:
            self._get_tracker().reset(self._table_id, scope="all")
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
        sig = (id(session), session.revision, t.name, live_txt)
        if sig == self._last_meta_sig:
            return
        self._last_meta_sig = sig

        unit = tbl.scaling.units if tbl.scaling else ""
        self.unit_label.setText(unit)
        self.unit_label.setStyleSheet(f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px;")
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
        self._last_meta_sig = None
        self._update_meta()

    def refresh(self, ctx: WidgetRenderContext) -> None:
        super().refresh(ctx)
        self.render_tick(ctx)

    def render_tick(self, ctx: WidgetRenderContext) -> None:
        self._ensure_watched()
        self._update_meta()
        if self.stack.currentIndex() == 0:
            self.curve_canvas.update()
        else:
            self.table_canvas.update()
