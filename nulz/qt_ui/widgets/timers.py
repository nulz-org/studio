"""Acceleration timers widget bound to VEHICLE SPEED with configurable from-to km/h ranges."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nulz.acceleration import range_name
from nulz.controller_types import resolve_catalog_speed_candidates
from nulz.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px
from nulz.qt_ui.widgets._common import as_controller
from nulz.workspace import WidgetSpec, sanitize_timer_ranges

if TYPE_CHECKING:
    from nulz.acceleration import SpeedRun
    from nulz.controller import DashboardController


class AccelTimersWidgetCard(WidgetCardBase):
    """Displays Last, Best, live elapsed, ARMED/RUNNING badges, and Reset for speed intervals."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._controller: DashboardController | None = None
        self._theme: ThemeTokens = DARK_THEME
        self._rows: dict[str, tuple[QLabel, QLabel, QLabel, QLabel]] = {}
        self._hdr_labels: list[QLabel] = []
        self._row_render_cache: dict[str, tuple[str, str, str, str, bool]] = {}
        self._last_speed_html: str = ""

        root = QVBoxLayout(self.body)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(6)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        self._speed_label = QLabel("")
        self._speed_label.setTextFormat(Qt.TextFormat.RichText)
        top.addWidget(self._speed_label, 1, Qt.AlignmentFlag.AlignVCenter)

        self.reset_btn = QPushButton("Reset")
        self.reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reset_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.reset_btn.clicked.connect(self._on_reset)
        top.addWidget(self.reset_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(top)

        self._divider = QFrame(self.body)
        self._divider.setFrameShape(QFrame.Shape.HLine)
        self._divider.setFixedHeight(1)
        root.addWidget(self._divider)

        self._grid_container = QWidget(self.body)
        self._grid = QGridLayout(self._grid_container)
        self._grid.setContentsMargins(0, 2, 0, 0)
        self._grid.setHorizontalSpacing(10)
        self._grid.setVerticalSpacing(5)
        self._grid.setColumnStretch(0, 3)
        self._grid.setColumnStretch(1, 2)
        self._grid.setColumnStretch(2, 2)
        self._grid.setColumnStretch(3, 2)
        root.addWidget(self._grid_container, 0)
        root.addStretch(1)

        self._rebuild_rows()
        self._apply_styles()

    def update_spec(self, spec: WidgetSpec) -> None:
        super().update_spec(spec)
        self._rebuild_rows()
        self._apply_styles()

    def _range_names(self) -> tuple[str, ...]:
        ranges = sanitize_timer_ranges(self.spec.options.get("ranges"))
        return tuple(range_name(item.from_kph, item.to_kph) for item in ranges)

    def _rebuild_rows(self) -> None:
        while self._grid.count():
            item = self._grid.takeAt(0)
            if item is None:
                break
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._rows.clear()
        self._hdr_labels.clear()
        self._row_render_cache.clear()

        headers = (
            ("Interval", Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            ("State", Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            ("Last", Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            ("Best", Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
        )
        for col, (title, align) in enumerate(headers):
            hdr = QLabel(title)
            hdr.setProperty("role", "muted")
            hdr.setAlignment(align)
            self._hdr_labels.append(hdr)
            self._grid.addWidget(hdr, 0, col)

        ranges = sanitize_timer_ranges(self.spec.options.get("ranges"))
        for row_idx, tr in enumerate(ranges, start=1):
            rname = range_name(tr.from_kph, tr.to_kph)
            name_lbl = QLabel(f"{rname} km/h")
            name_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

            state_lbl = QLabel("IDLE")
            state_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            state_lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

            last_lbl = QLabel("--")
            last_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            best_lbl = QLabel("--")
            best_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            self._grid.addWidget(name_lbl, row_idx, 0)
            self._grid.addWidget(state_lbl, row_idx, 1, Qt.AlignmentFlag.AlignCenter)
            self._grid.addWidget(last_lbl, row_idx, 2)
            self._grid.addWidget(best_lbl, row_idx, 3)
            self._rows[rname] = (name_lbl, state_lbl, last_lbl, best_lbl)

    def _apply_styles(self) -> None:
        t = self._theme
        hdr_fs = scaled_px(10)
        val_fs = scaled_px(12)
        btn_h = scaled_px(22)
        self.reset_btn.setFixedHeight(btn_h)
        self.reset_btn.setStyleSheet(
            f"QPushButton {{ background: {t.cell}; color: {t.soft}; "
            f"border: 1px solid {t.line}; border-radius: 4px; "
            f"padding: 0px {scaled_px(10)}px; font-size: {scaled_px(10)}px; font-weight: 600; }}"
            f"QPushButton:hover {{ border-color: {t.cyan}; color: {t.text}; }}"
        )
        self._divider.setStyleSheet(f"background-color: {t.thin}; border: none;")
        for hdr in self._hdr_labels:
            hdr.setStyleSheet(
                f"color: {t.muted}; font-size: {hdr_fs}px; font-weight: 600; letter-spacing: 0.4px;"
            )
        for name_lbl, state_lbl, last_lbl, best_lbl in self._rows.values():
            name_lbl.setStyleSheet(f"color: {t.text}; font-size: {val_fs}px; font-weight: 600;")
            last_lbl.setStyleSheet(
                f"color: {t.text}; font-family: {MONO_CSS}; "
                f"font-size: {val_fs}px; font-weight: 600;"
            )
            best_lbl.setStyleSheet(
                f"color: {t.muted}; font-family: {MONO_CSS}; "
                f"font-size: {val_fs}px; font-weight: 600;"
            )
            state_lbl.setMinimumWidth(scaled_px(56))
            state_lbl.setFixedHeight(scaled_px(20))
        self._row_render_cache.clear()
        self._last_speed_html = ""
        self._set_speed_html(None)

    def _set_speed_html(self, spd: float | None, *, unit: str = "km/h") -> None:
        t = self._theme
        lbl_fs = scaled_px(10)
        val_fs = scaled_px(12)
        u_txt = unit or "km/h"
        val_txt = f"{spd:.1f} {u_txt}" if isinstance(spd, (int, float)) else f"-- {u_txt}"
        html_txt = (
            f'<span style="color:{t.muted};font-size:{lbl_fs}px;font-weight:600;">'
            f"VEHICLE SPEED</span>"
            f'&nbsp;&nbsp;<span style="color:{t.text};font-family:{MONO_CSS};'
            f'font-size:{val_fs}px;font-weight:700;">{val_txt}</span>'
        )
        if html_txt != self._last_speed_html:
            self._last_speed_html = html_txt
            self._speed_label.setText(html_txt)

    def extra_menu_actions(self, menu: QMenu) -> None:
        menu.addAction("Reset timers", self._on_reset)

    def _on_reset(self) -> None:
        if self._controller is not None:
            self._controller.reset_acceleration(names=self._range_names())

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._theme = theme
        self._apply_styles()

    def _update_row(
        self,
        rname: str,
        run: SpeedRun,
        theme: ThemeTokens,
        *,
        badge_fs: int,
        val_fs: int,
    ) -> None:
        widgets = self._rows.get(rname)
        if widgets is None:
            return
        _name_lbl, state_lbl, last_lbl, best_lbl = widgets
        state = run.state.upper()
        if state == "RUNNING":
            elapsed = run.elapsed()
            state_txt = f"{elapsed:.2f}s" if elapsed is not None else "RUN"
            col = theme.green
        elif state == "ARMED":
            state_txt = "ARMED"
            col = theme.cyan
        else:
            state_txt = "IDLE"
            col = theme.muted
        has_best = run.best is not None
        last_txt = f"{run.last.seconds:.2f} s" if run.last is not None else "--"
        best_txt = f"{run.best.seconds:.2f} s" if run.best is not None else "--"
        prev = self._row_render_cache.get(rname)
        if prev is None or prev[0] != state_txt:
            state_lbl.setText(state_txt)
        if prev is None or prev[1] != col:
            state_lbl.setStyleSheet(
                f"color: {col}; background: {theme.cell}; border: 1px solid {col}; "
                f"border-radius: 4px; padding: 0px {scaled_px(8)}px; "
                f"font-family: {MONO_CSS}; font-size: {badge_fs}px; font-weight: 700;"
            )
        if prev is None or prev[2] != last_txt:
            last_lbl.setText(last_txt)
        if prev is None or prev[3] != best_txt:
            best_lbl.setText(best_txt)
        if prev is None or prev[4] != has_best:
            best_col = theme.cyan if has_best else theme.muted
            best_lbl.setStyleSheet(
                f"color: {best_col}; font-family: {MONO_CSS}; "
                f"font-size: {val_fs}px; font-weight: 700;"
            )
        self._row_render_cache[rname] = (state_txt, col, last_txt, best_txt, has_best)

    def refresh(self, ctx: WidgetRenderContext) -> None:
        super().refresh(ctx)
        ctrl = as_controller(ctx.controller)
        self._controller = ctrl
        ranges = sanitize_timer_ranges(self.spec.options.get("ranges"))
        ctrl.ensure_timer_ranges([(tr.from_kph, tr.to_kph) for tr in ranges])

        candidates = resolve_catalog_speed_candidates(ctx.catalog)
        spd_val: float | None = None
        spd_unit = ""
        for cand_key, _factor in candidates:
            raw = ctrl.metric_value(cand_key)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
                spd_val = float(raw)
                cand_spec = ctx.catalog.get(cand_key) if ctx.catalog is not None else None
                spd_unit = cand_spec.unit if cand_spec is not None else ""
                break
        if spd_val is None and not candidates:
            for fallback_key in ("vehicle_speed_kmh", "speed_kmh"):
                raw = ctrl.metric_value(fallback_key)
                if (
                    isinstance(raw, (int, float))
                    and not isinstance(raw, bool)
                    and math.isfinite(raw)
                ):
                    spd_val = float(raw)
                    break
        if not spd_unit and candidates and ctx.catalog is not None:
            first_spec = ctx.catalog.get(candidates[0][0])
            if first_spec is not None:
                spd_unit = first_spec.unit
        self._set_speed_html(spd_val, unit=spd_unit or "km/h")

        accel = ctrl.model.drive.acceleration
        badge_fs = scaled_px(10)
        val_fs = scaled_px(12)
        for tr in ranges:
            rname = range_name(tr.from_kph, tr.to_kph)
            try:
                run = accel.run(rname)
            except KeyError:
                continue
            self._update_row(rname, run, ctx.theme, badge_fs=badge_fs, val_fs=val_fs)
