"""Multi-pane pure CPU-raster QPainter Time plot widget card."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, Signal
from PySide6.QtWidgets import QMenu, QVBoxLayout, QWidget

from nulz.channels import ChannelCatalog, numeric_alert_thresholds
from nulz.qt_ui.card_base import display_threshold_value
from nulz.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from nulz.qt_ui.widgets._common import as_controller, controller_monotonic
from nulz.qt_ui.widgets.time_plot_canvas import _TimePlotCanvas
from nulz.qt_ui.widgets.time_plot_render import (
    _draw_crisp_polyline,
    _min_span_for_units,
)
from nulz.workspace import (
    WidgetSpec,
    group_ids_by_unit,
    resolve_plot_panes,
)

if TYPE_CHECKING:
    from PySide6.QtGui import QColor

    from nulz.events import EventRecord, SeriesWindow
    from nulz.qt_ui.theme import ThemeTokens


class TimePlotWidgetCard(WidgetCardBase):
    """Multi-pane Time plot widget with click-to-seek, clickable legend, and pane D&D."""

    color_pick_requested = Signal(str)
    seek_requested = Signal(float)

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._catalog: ChannelCatalog | None = None
        self._last_win_key: tuple[object, ...] | None = None
        self._last_refresh_at: float = -1.0
        self._cached_window: SeriesWindow | None = None
        self._manual_markers_key: tuple[object, ...] | None = None
        self._manual_markers_cache: tuple[EventRecord, ...] = ()
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self._canvas = _TimePlotCanvas(self.body)
        self._canvas.seek_requested.connect(self.seek_requested.emit)
        self._canvas.legend_channel_clicked.connect(self.color_pick_requested.emit)
        layout.addWidget(self._canvas)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._canvas.set_theme(theme)

    def pending_refresh_deadline(self) -> float | None:
        return self._canvas.pending_hysteresis_deadline()

    def extra_menu_actions(self, menu: QMenu) -> None:
        multi = len(self.spec.ids) >= 2
        for label, cb in (
            ("Combine all panes", self._combine_panes),
            ("Separate all panes", self._separate_panes),
            ("Group by unit", self._group_by_unit),
        ):
            act = menu.addAction(label, cb)
            act.setEnabled(multi)
        menu.addSeparator()
        cur_y = str(self.spec.options.get("yMode", self.spec.options.get("y_mode", "auto")))
        for mode, label in (
            ("auto", "Y-Axis: Shared auto"),
            ("dual", "Y-Axis: Dual-Y"),
            ("normalized", "Y-Axis: Normalized 0-100%"),
        ):
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(cur_y == mode)
            act.triggered.connect(lambda _checked=False, m=mode: self._set_y_mode(m))
        if self.spec.ids:
            menu.addSeparator()
            menu.addAction(
                "Channel colors...",
                lambda: self.color_pick_requested.emit(self.spec.ids[0]),
            )

    def _combine_panes(self) -> None:
        opts = dict(self.spec.options)
        opts["panes"] = [list(self.spec.ids)] if self.spec.ids else []
        self.options_updated.emit(self.spec.id, opts)

    def _separate_panes(self) -> None:
        opts = dict(self.spec.options)
        opts["panes"] = [[k] for k in self.spec.ids]
        self.options_updated.emit(self.spec.id, opts)

    def _group_by_unit(self) -> None:
        opts = dict(self.spec.options)
        if self._catalog is not None:
            groups = group_ids_by_unit(self.spec.ids, self._catalog)
            opts["panes"] = [list(g) for g in groups]
        self.options_updated.emit(self.spec.id, opts)

    def _set_y_mode(self, mode: str) -> None:
        opts = dict(self.spec.options)
        opts["yMode"] = mode
        self.options_updated.emit(self.spec.id, opts)

    def handle_channel_drop_options(
        self,
        options: dict[str, object],
        channel_key: str,
        local_pos: QPoint,
    ) -> dict[str, object]:
        """Route a dropped channel into the exact sub-pane under ``local_pos``."""
        panes = (
            [list(p) for p in resolve_plot_panes(self.spec, self._catalog)]
            if self._catalog is not None
            else ([list(self.spec.ids)] if self.spec.ids else [])
        )
        if not panes:
            panes = [[channel_key]]
        else:
            canvas_y = max(0.0, float(local_pos.y() - self._header.height() - 6))
            pane_idx = self._canvas.pane_index_at(canvas_y)
            pane_idx = max(0, min(len(panes) - 1, pane_idx))
            for pane in panes:
                if channel_key in pane:
                    pane.remove(channel_key)
            panes[pane_idx].append(channel_key)
            panes = [p for p in panes if p]
        updated = dict(options)
        updated["panes"] = panes
        return updated

    def refresh(self, ctx: WidgetRenderContext) -> None:
        ctrl = as_controller(ctx.controller)
        self._catalog = ctx.catalog
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        raw_panes = (
            resolve_plot_panes(self.spec, ctx.catalog)
            if ctx.catalog is not None
            else ([list(self.spec.ids)] if self.spec.ids else [])
        )
        panes = tuple(tuple(p) for p in raw_panes if p)
        all_keys = tuple(dict.fromkeys(k for pane in panes for k in pane))
        window_s = float(self.spec.options.get("windowSeconds", 30.0))
        hist_ver = getattr(ctrl.history, "version", None)
        player = ctrl.player
        replay_pos = player.position if player is not None else None
        unit_sig = (
            ctrl.settings.unit_system,
            tuple(sorted(ctrl.settings.channel_units.items())),
        )
        win_key: tuple[object, ...] = (
            all_keys,
            window_s,
            hist_ver,
            getattr(ctrl, "data_epoch", 0),
            replay_pos,
            ctx.replay_active,
            unit_sig,
        )
        if hist_ver is None or win_key != self._last_win_key or self._cached_window is None:
            # Avoid pre-decimation stride aliasing in SeriesStore; let the canvas run one
            # world-time-anchored min/max decimation pass. Cap only huge multi-hour windows.
            self._cached_window = ctrl.series_window(
                all_keys, window_seconds=window_s, max_points=4000
            )
            self._last_win_key = win_key
        window = self._cached_window

        colors: dict[str, QColor] = {}
        labels: dict[str, str] = {}
        units: dict[str, str] = {}
        digits: dict[str, int] = {}
        latest: dict[str, str] = {}
        inactive: dict[str, str] = {}
        thresholds: dict[str, tuple[float, ...]] = {}
        alerts = self.spec.alerts

        for key in all_keys:
            spec = ctx.catalog.get(key) if ctx.catalog is not None else None
            colors[key] = ctx.theme.trace_color(ctx.colors.get(key))
            labels[key] = spec.label if spec is not None else key
            units[key] = spec.unit if spec is not None else ""
            d = spec.digits if spec is not None else 2
            digits[key] = d
            val = ctrl.metric_value(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                latest[key] = f"{val:.0f}" if d <= 0 else f"{val:.{d}f}"
            thresholds[key] = tuple(
                dict.fromkeys(
                    display_threshold_value(ctrl, key, num)
                    for _rule, num in numeric_alert_thresholds(alerts, key)
                )
            )

        y_mode = str(self.spec.options.get("yMode", self.spec.options.get("y_mode", "auto")))
        loop_in = player.loop_in if player is not None else None
        loop_out = player.loop_out if player is not None else None
        loop_enabled = bool(player is not None and player.loop)
        ev_cache_key = ctrl.events_signature()
        if ev_cache_key != self._manual_markers_key:
            self._manual_markers_key = ev_cache_key
            self._manual_markers_cache = tuple(ev for ev in ctrl.events() if ev.is_manual)
        self._canvas.set_state(
            window=window,
            panes=panes,
            colors=colors,
            labels=labels,
            units=units,
            digits=digits,
            latest=latest,
            inactive=inactive,
            thresholds=thresholds,
            y_mode=y_mode,
            replay_active=ctx.replay_active,
            replay_pos=replay_pos,
            loop_in=loop_in,
            loop_out=loop_out,
            loop_enabled=loop_enabled,
            markers=self._manual_markers_cache,
            now_mono=controller_monotonic(ctrl),
        )


__all__ = [
    "TimePlotWidgetCard",
    "_TimePlotCanvas",
    "_draw_crisp_polyline",
    "_min_span_for_units",
]
