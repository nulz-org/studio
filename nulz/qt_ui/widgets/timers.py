"""Acceleration timers widget bound to VEHICLE SPEED with configurable from-to km/h ranges."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.acceleration import range_name
from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.theme import ThemeTokens
from tools.can_dashboard.workspace import WidgetSpec, sanitize_timer_ranges


class AccelTimersWidgetCard(WidgetCardBase):
    """Displays Last, Best, live elapsed, ARMED/RUNNING badges, and Reset for configured speed intervals."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._controller = None
        self._rows: dict[str, tuple[QLabel, QLabel, QLabel, QLabel]] = {}

        root = QVBoxLayout(self.body)
        root.setContentsMargins(6, 3, 6, 3)
        root.setSpacing(2)

        top = QHBoxLayout()
        self._speed_label = QLabel("VEHICLE SPEED: -- km/h")
        self._speed_label.setProperty("role", "muted")
        top.addWidget(self._speed_label, 1)

        self.reset_btn = QPushButton("Reset")
        self.reset_btn.setFixedHeight(20)
        self.reset_btn.clicked.connect(self._on_reset)
        top.addWidget(self.reset_btn)
        root.addLayout(top)

        self._grid_container = QWidget(self.body)
        self._grid = QGridLayout(self._grid_container)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(8)
        self._grid.setVerticalSpacing(2)
        root.addWidget(self._grid_container, 1)

        self._rebuild_rows()

    def update_spec(self, spec: WidgetSpec) -> None:
        super().update_spec(spec)
        self._rebuild_rows()

    def _range_names(self) -> tuple[str, ...]:
        ranges = sanitize_timer_ranges(self.spec.options.get("ranges"))
        return tuple(range_name(item.from_kph, item.to_kph) for item in ranges)

    def _rebuild_rows(self) -> None:
        while self._grid.count():
            item = self._grid.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._rows.clear()

        for col, title in enumerate(("Interval", "State", "Last", "Best")):
            hdr = QLabel(title)
            hdr.setProperty("role", "muted")
            self._grid.addWidget(hdr, 0, col)

        ranges = sanitize_timer_ranges(self.spec.options.get("ranges"))
        for row_idx, tr in enumerate(ranges, start=1):
            rname = range_name(tr.from_kph, tr.to_kph)
            name_lbl = QLabel(f"{rname} km/h")
            name_lbl.setStyleSheet("font-weight: 600;")
            state_lbl = QLabel("IDLE")
            state_lbl.setProperty("role", "chip")
            last_lbl = QLabel("--")
            best_lbl = QLabel("--")
            last_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            best_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self._grid.addWidget(name_lbl, row_idx, 0)
            self._grid.addWidget(state_lbl, row_idx, 1)
            self._grid.addWidget(last_lbl, row_idx, 2)
            self._grid.addWidget(best_lbl, row_idx, 3)
            self._rows[rname] = (name_lbl, state_lbl, last_lbl, best_lbl)

    def extra_menu_actions(self, menu: QMenu) -> None:
        menu.addAction("Reset timers", self._on_reset)

    def _on_reset(self) -> None:
        if self._controller is not None:
            self._controller.reset_acceleration(names=self._range_names())

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)

    def refresh(self, ctx: WidgetRenderContext) -> None:
        super().refresh(ctx)
        self._controller = ctx.controller
        ranges = sanitize_timer_ranges(self.spec.options.get("ranges"))
        ctx.controller.ensure_timer_ranges([(tr.from_kph, tr.to_kph) for tr in ranges])

        spd = ctx.controller.metric_value("vehicle_speed_kmh")
        spd_text = (
            f"VEHICLE SPEED: {spd:.1f} km/h"
            if isinstance(spd, (int, float))
            else "VEHICLE SPEED: -- km/h"
        )
        if spd_text != getattr(self, "_last_speed_text", None):
            self._last_speed_text = spd_text
            self._speed_label.setText(spd_text)

        cache = getattr(self, "_row_render_cache", None)
        if cache is None:
            cache = {}
            self._row_render_cache = cache

        accel = ctx.controller.model.drive.acceleration
        t = ctx.theme
        for tr in ranges:
            rname = range_name(tr.from_kph, tr.to_kph)
            widgets = self._rows.get(rname)
            if widgets is None:
                continue
            _name_lbl, state_lbl, last_lbl, best_lbl = widgets
            try:
                run = accel.run(rname)
            except KeyError:
                continue
            state = run.state.upper()
            if state == "RUNNING":
                elapsed = run.elapsed()
                state_txt = f"RUNNING {elapsed:.2f}s" if elapsed is not None else "RUNNING"
                col = t.green
            elif state == "ARMED":
                state_txt = "ARMED"
                col = t.cyan
            else:
                state_txt = "IDLE"
                col = t.muted
            last_txt = f"{run.last.seconds:.2f} s" if run.last is not None else "--"
            best_txt = f"{run.best.seconds:.2f} s" if run.best is not None else "--"
            prev = cache.get(rname)
            if prev is None or prev[0] != state_txt:
                state_lbl.setText(state_txt)
            if prev is None or prev[1] != col:
                state_lbl.setStyleSheet(
                    f"color: {col}; border: 1px solid {col}; border-radius: 3px; "
                    f"padding: 1px 5px; font-size: 10px; font-weight: 600;"
                )
            if prev is None or prev[2] != last_txt:
                last_lbl.setText(last_txt)
            if prev is None or prev[3] != best_txt:
                best_lbl.setText(best_txt)
            cache[rname] = (state_txt, col, last_txt, best_txt)
