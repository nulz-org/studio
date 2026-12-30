"""RoadDynoWidgetCard: pure QPainter virtual chassis dyno (HP & Torque vs RPM)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nulz import units as dashboard_units
from nulz.qt_ui.card_base import WidgetCardBase, WidgetRenderContext
from nulz.qt_ui.theme import DARK_THEME, MONO_FONT_FAMILIES, ThemeTokens
from nulz.qt_ui.theme import scaled_px as ui_px
from nulz.qt_ui.widgets._common import as_controller
from nulz.road_dyno import (
    VEHICLE_DYNO_PRESETS,
    DynoPoint,
    DynoPullResult,
    VehicleDynoProfile,
    compute_road_dyno_pull,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nulz.channels import ChannelCatalog
    from nulz.workspace import WidgetSpec


def _mono_font(px: int, *, bold: bool = False) -> QFont:
    font = QFont(MONO_FONT_FAMILIES[0])
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPixelSize(max(8, int(px)))
    font.setBold(bold)
    return font


_DYNO_PROFILE_KEYS: frozenset[str] = frozenset(VehicleDynoProfile().to_dict().keys())


def merged_dyno_presets(plugin_host: object = None) -> dict[str, VehicleDynoProfile]:
    """Merge neutral core dyno presets with plugin-registered dyno presets."""
    merged: dict[str, VehicleDynoProfile] = {
        str(k).strip().lower(): v for k, v in VEHICLE_DYNO_PRESETS.items()
    }
    reg = getattr(plugin_host, "dyno_presets", None) if plugin_host is not None else None
    all_fn = getattr(reg, "all", None) if reg is not None else None
    if callable(all_fn):
        raw_map = all_fn()
        if isinstance(raw_map, dict):
            for key, prof in raw_map.items():
                if isinstance(prof, VehicleDynoProfile):
                    merged[str(key).strip().lower()] = prof
    return merged


def classify_dyno_options(
    options: Mapping[str, object] | None,
    *,
    presets: Mapping[str, VehicleDynoProfile] | None = None,
) -> tuple[str, bool]:
    """Return ``(preset_key, is_custom)`` ignoring non-profile UI keys (e.g. ``collapsed``)."""
    opts = options or {}
    preset_map = presets if presets is not None else VEHICLE_DYNO_PRESETS
    preset_key = str(opts.get("preset", "") or "").strip().lower()
    has_profile_keys = any(k in _DYNO_PROFILE_KEYS for k in opts)
    if preset_key in preset_map:
        if not has_profile_keys:
            return preset_key, False
        eff = VehicleDynoProfile.from_dict(dict(opts)).validated()
        stock = preset_map[preset_key].validated()
        return preset_key, (eff != stock)
    if has_profile_keys:
        return "", True
    return "", False


def _resolve_channel_candidates(
    cat: ChannelCatalog | None,
    raw_cands: tuple[str, ...],
    logparams: tuple[str, ...],
    *,
    semantic: str = "",
) -> tuple[str, ...]:
    out: list[str] = []
    if cat is not None and semantic:
        for spec in cat.by_semantic(semantic):
            if spec.numeric and spec.key not in out:
                out.append(spec.key)
    for cand in raw_cands:
        if cand not in out and (cat is None or cat.get(cand) is not None):
            out.append(cand)
    if cat is not None:
        for lp in logparams:
            resolved = cat.resolve_logparam(lp)
            if resolved is not None and resolved not in out:
                out.append(resolved)
    return tuple(out)


@dataclass(frozen=True)
class _DynoPlotGeom:
    plot: QRectF
    pad_l: float
    pad_r: float
    rpm_lo: float
    rpm_hi: float
    max_pwr: float
    max_trq: float


class _RoadDynoCanvas(QWidget):
    """Dual-axis QPainter HP/kW & Torque vs RPM curve plot with optional baseline overlay."""

    def __init__(self, theme: ThemeTokens = DARK_THEME, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._result: DynoPullResult | None = None
        self._baseline: DynoPullResult | None = None
        self._imperial: bool = False
        self.setMinimumHeight(ui_px(120))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_results(
        self,
        result: DynoPullResult | None,
        *,
        baseline: DynoPullResult | None = None,
        imperial: bool = False,
    ) -> None:
        self._result = result
        self._baseline = baseline
        self._imperial = bool(imperial)
        self.update()

    def _pwr(self, pt: DynoPoint) -> float:
        return pt.hp if self._imperial else pt.kw

    def _trq(self, pt: DynoPoint) -> float:
        return pt.torque_lbft if self._imperial else pt.torque_nm

    def _paint_axes_and_grid(self, painter: QPainter, geom: _DynoPlotGeom) -> None:
        t = self._theme
        plot = geom.plot
        rpm_lo, rpm_hi = geom.rpm_lo, geom.rpm_hi
        painter.setPen(QPen(QColor(t.line), 1.0))
        painter.drawRect(plot)
        painter.setFont(_mono_font(ui_px(9)))
        lbl_h = ui_px(14)
        lbl_half = lbl_h / 2.0
        tick_pad = ui_px(4)
        for i in range(1, 4):
            y = plot.bottom() - (plot.height() * i / 4.0)
            painter.setPen(QPen(QColor(t.plot_rule), 1.0, Qt.PenStyle.DotLine))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(QColor(t.cyan))
            painter.drawText(
                QRectF(2, y - lbl_half, max(8.0, geom.pad_l - ui_px(6)), lbl_h),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{geom.max_pwr * i / 4.0:.0f}",
            )
            painter.setPen(QColor(t.amber))
            painter.drawText(
                QRectF(
                    plot.right() + tick_pad,
                    y - lbl_half,
                    max(8.0, geom.pad_r - ui_px(6)),
                    lbl_h,
                ),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                f"{geom.max_trq * i / 4.0:.0f}",
            )

        pwr_unit = "hp" if self._imperial else "kW"
        trq_unit = "lb-ft" if self._imperial else "Nm"
        cap_h = ui_px(12)
        painter.setPen(QColor(t.cyan))
        painter.drawText(QRectF(2, 1, geom.pad_l, cap_h), Qt.AlignmentFlag.AlignRight, pwr_unit)
        painter.setPen(QColor(t.amber))
        painter.drawText(
            QRectF(plot.right() + tick_pad, 1, max(8.0, geom.pad_r - tick_pad), cap_h),
            Qt.AlignmentFlag.AlignLeft,
            trq_unit,
        )

        painter.setPen(QColor(t.muted))
        x_lbl_w = ui_px(48)
        x_lbl_h = ui_px(16)
        for i in range(5):
            frac = i / 4.0
            x = plot.left() + plot.width() * frac
            r_val = rpm_lo + (rpm_hi - rpm_lo) * frac
            painter.drawText(
                QRectF(x - x_lbl_w / 2.0, plot.bottom() + tick_pad, x_lbl_w, x_lbl_h),
                Qt.AlignmentFlag.AlignCenter,
                f"{r_val:.0f}",
            )

    def _draw_curve(
        self,
        painter: QPainter,
        geom: _DynoPlotGeom,
        res: DynoPullResult,
        *,
        dashed: bool,
    ) -> None:
        t = self._theme
        plot = geom.plot
        rpm_lo, rpm_hi = geom.rpm_lo, geom.rpm_hi

        def _xy(rpm_v: float, y_val: float, y_max: float) -> QPointF:
            nx = (rpm_v - rpm_lo) / (rpm_hi - rpm_lo)
            ny = max(0.0, min(1.0, y_val / y_max))
            return QPointF(plot.left() + nx * plot.width(), plot.bottom() - ny * plot.height())

        p_path = QPainterPath()
        t_path = QPainterPath()
        for idx, pt in enumerate(res.points):
            pp = _xy(pt.rpm, self._pwr(pt), geom.max_pwr)
            tp = _xy(pt.rpm, self._trq(pt), geom.max_trq)
            if idx == 0:
                p_path.moveTo(pp)
                t_path.moveTo(tp)
            else:
                p_path.lineTo(pp)
                t_path.lineTo(tp)
        style = Qt.PenStyle.DashLine if dashed else Qt.PenStyle.SolidLine
        width = 1.3 if dashed else 2.1
        alpha = 140 if dashed else 255
        p_col = QColor(t.cyan)
        p_col.setAlpha(alpha)
        t_col = QColor(t.amber)
        t_col.setAlpha(alpha)
        painter.setPen(QPen(p_col, width, style))
        painter.drawPath(p_path)
        painter.setPen(QPen(t_col, width, style))
        painter.drawPath(t_path)

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
            t = self._theme
            w, h = self.width(), self.height()
            painter.fillRect(self.rect(), QColor(t.cell))
            if w < 40 or h < 40:
                return

            if self._result is None or not self._result.points:
                painter.setPen(QColor(t.muted))
                painter.setFont(_mono_font(ui_px(11)))
                painter.drawText(
                    self.rect(),
                    Qt.AlignmentFlag.AlignCenter,
                    "No WOT pull detected (needs RPM + Speed/Gear across >= 300 RPM)",
                )
                return

            pad_l = float(ui_px(44))
            pad_r = float(ui_px(44))
            pad_t = float(ui_px(14))
            pad_b = float(ui_px(24))
            plot = QRectF(
                pad_l,
                pad_t,
                max(20.0, w - pad_l - pad_r),
                max(20.0, h - pad_t - pad_b),
            )

            curves: list[DynoPullResult] = [self._result]
            if self._baseline is not None and self._baseline.points:
                curves.append(self._baseline)

            all_rpms = [p.rpm for c in curves for p in c.points]
            rpm_lo = min(all_rpms)
            rpm_hi = max(all_rpms)
            if rpm_hi <= rpm_lo:
                rpm_hi = rpm_lo + 1000.0

            geom = _DynoPlotGeom(
                plot=plot,
                pad_l=pad_l,
                pad_r=pad_r,
                rpm_lo=rpm_lo,
                rpm_hi=rpm_hi,
                max_pwr=max(10.0, max(self._pwr(p) for c in curves for p in c.points) * 1.12),
                max_trq=max(10.0, max(self._trq(p) for c in curves for p in c.points) * 1.12),
            )
            self._paint_axes_and_grid(painter, geom)
            if self._baseline is not None and self._baseline.points:
                self._draw_curve(painter, geom, self._baseline, dashed=True)
            self._draw_curve(painter, geom, self._result, dashed=False)
        finally:
            painter.end()


class RoadDynoWidgetCard(WidgetCardBase):
    """Virtual Road Dyno widget plotting smoothed HP/kW and Torque vs RPM."""

    def __init__(
        self,
        spec: WidgetSpec,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(spec, parent)
        self._theme: ThemeTokens = DARK_THEME
        self._presets: dict[str, VehicleDynoProfile] = merged_dyno_presets(
            self._resolve_plugin_host()
        )
        self._profile = self._profile_from_options(spec.options)
        self._last_result: DynoPullResult | None = None
        self._baseline: DynoPullResult | None = None
        self._last_sig: tuple[object, ...] | None = None
        self._last_ctx: WidgetRenderContext | None = None
        self._last_imperial: bool = False

        lay = QVBoxLayout(self.body)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(4)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.summary_label = QLabel("Peak: --", self.body)
        self.summary_label.setFont(_mono_font(ui_px(10), bold=True))
        bar.addWidget(self.summary_label, 1)

        self.preset_combo = QComboBox(self.body)
        self.preset_combo.setMaximumWidth(ui_px(190))
        self._populate_preset_combo()
        self._sync_preset_combo(spec.options)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        bar.addWidget(self.preset_combo)

        self.pin_btn = QPushButton("Pin Base", self.body)
        self.pin_btn.setFixedHeight(ui_px(22))
        self.pin_btn.clicked.connect(self._on_pin_baseline)
        bar.addWidget(self.pin_btn)

        self.clear_btn = QPushButton("Clear", self.body)
        self.clear_btn.setFixedHeight(ui_px(22))
        self.clear_btn.clicked.connect(self._on_clear_baseline)
        bar.addWidget(self.clear_btn)

        lay.addLayout(bar)
        self._canvas = _RoadDynoCanvas(theme=self._theme, parent=self.body)
        lay.addWidget(self._canvas, 1)

    def _resolve_plugin_host(self, ctx: WidgetRenderContext | None = None) -> object:
        if ctx is not None:
            host = getattr(ctx.controller, "plugin_host", None)
            if host is not None:
                return host
        return getattr(self.window(), "plugin_host", None)

    def _profile_from_options(self, options: Mapping[str, object] | None) -> VehicleDynoProfile:
        opts = dict(options or {})
        preset_key = str(opts.get("preset", "") or "").strip().lower()
        if preset_key in self._presets and not any(k in _DYNO_PROFILE_KEYS for k in opts):
            return self._presets[preset_key].validated()
        if preset_key in self._presets and preset_key not in VEHICLE_DYNO_PRESETS:
            merged = dict(self._presets[preset_key].to_dict())
            merged.update({k: v for k, v in opts.items() if k in _DYNO_PROFILE_KEYS})
            return VehicleDynoProfile.from_dict(merged)
        return VehicleDynoProfile.from_dict(opts)

    def _populate_preset_combo(self) -> None:
        with QSignalBlocker(self.preset_combo):
            self.preset_combo.clear()
            for key, prof in self._presets.items():
                self.preset_combo.addItem(prof.name, key)

    def _refresh_plugin_presets(self, ctx: WidgetRenderContext | None = None) -> None:
        fresh = merged_dyno_presets(self._resolve_plugin_host(ctx))
        if list(fresh.items()) != list(self._presets.items()):
            self._presets = fresh
            self._populate_preset_combo()
            self._profile = self._profile_from_options(self.spec.options)
            self._sync_preset_combo(self.spec.options)

    def _sync_preset_combo(self, options: Mapping[str, object]) -> None:
        preset_key, is_custom = classify_dyno_options(options, presets=self._presets)
        with QSignalBlocker(self.preset_combo):
            custom_idx = self.preset_combo.findData("__custom__")
            if is_custom:
                label = f"Custom ({self._profile.name})"
                if custom_idx >= 0:
                    self.preset_combo.setItemText(custom_idx, label)
                    self.preset_combo.setCurrentIndex(custom_idx)
                else:
                    self.preset_combo.insertItem(0, label, "__custom__")
                    self.preset_combo.setCurrentIndex(0)
            else:
                if custom_idx >= 0:
                    self.preset_combo.removeItem(custom_idx)
                if preset_key in self._presets:
                    idx = self.preset_combo.findData(preset_key)
                    if idx >= 0:
                        self.preset_combo.setCurrentIndex(idx)
                elif self.preset_combo.count() > 0:
                    self.preset_combo.setCurrentIndex(0)

    def update_spec(self, spec: WidgetSpec) -> None:
        super().update_spec(spec)
        self._presets = merged_dyno_presets(self._resolve_plugin_host(self._last_ctx))
        self._populate_preset_combo()
        self._profile = self._profile_from_options(spec.options)
        self._sync_preset_combo(spec.options)
        self._last_sig = None

    @property
    def last_result(self) -> DynoPullResult | None:
        return self._last_result

    @property
    def baseline_result(self) -> DynoPullResult | None:
        return self._baseline

    def _render_result(self, res: DynoPullResult | None, *, imperial: bool) -> None:
        self._canvas.set_results(res, baseline=self._baseline, imperial=imperial)
        if res is None:
            self.summary_label.setText("Peak: -- (waiting for pull)")
            return
        if imperial:
            txt = (
                f"Peak: {res.peak_hp:.1f} hp @ {res.peak_hp_rpm:.0f}  |  "
                f"{res.peak_torque_lbft:.1f} lb-ft @ {res.peak_torque_rpm:.0f}"
            )
            if self._baseline is not None:
                dhp = res.peak_hp - self._baseline.peak_hp
                dtq = res.peak_torque_lbft - self._baseline.peak_torque_lbft
                txt += f"  ({dhp:+.1f} hp / {dtq:+.1f} lb-ft)"
        else:
            txt = (
                f"Peak: {res.peak_kw:.1f} kW ({res.peak_hp:.1f} hp) @ {res.peak_hp_rpm:.0f}  |  "
                f"{res.peak_torque_nm:.1f} Nm @ {res.peak_torque_rpm:.0f}"
            )
            if self._baseline is not None:
                dkw = res.peak_kw - self._baseline.peak_kw
                dtq = res.peak_torque_nm - self._baseline.peak_torque_nm
                txt += f"  ({dkw:+.1f} kW / {dtq:+.1f} Nm)"
        self.summary_label.setText(txt)

    def _on_preset_changed(self) -> None:
        key = str(self.preset_combo.currentData() or "")
        if key in self._presets:
            custom_idx = self.preset_combo.findData("__custom__")
            if custom_idx >= 0:
                with QSignalBlocker(self.preset_combo):
                    self.preset_combo.removeItem(custom_idx)
                    idx = self.preset_combo.findData(key)
                    if idx >= 0:
                        self.preset_combo.setCurrentIndex(idx)
            self._profile = self._presets[key]
            self._last_sig = None
            opts = {
                k: v
                for k, v in (self.spec.options or {}).items()
                if k not in _DYNO_PROFILE_KEYS and k != "preset"
            }
            opts.update(self._profile.to_dict())
            opts["preset"] = key
            self.options_updated.emit(self.spec.id, opts)
            if self._last_ctx is not None:
                self.refresh(self._last_ctx)

    def pin_baseline(self) -> None:
        """Pin the latest dyno pull result as the visual comparison baseline."""
        if self._last_result is not None:
            self._baseline = self._last_result
            self._last_sig = None
            self._render_result(self._last_result, imperial=self._last_imperial)

    def _on_pin_baseline(self) -> None:
        self.pin_baseline()

    def _on_clear_baseline(self) -> None:
        self._baseline = None
        self._last_sig = None
        self._render_result(self._last_result, imperial=self._last_imperial)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        super().set_theme(theme)
        self.summary_label.setFont(_mono_font(ui_px(10), bold=True))
        self.preset_combo.setMaximumWidth(ui_px(190))
        self.pin_btn.setFixedHeight(ui_px(22))
        self.clear_btn.setFixedHeight(ui_px(22))
        self._canvas.setMinimumHeight(ui_px(120))
        self._canvas.set_theme(theme)

    @staticmethod
    def _first_populated_key(
        series_map: Mapping[str, Sequence[float | None]],
        candidates: tuple[str, ...],
        *,
        min_samples: int = 5,
    ) -> str | None:
        for cand in candidates:
            vals = series_map.get(cand)
            if vals is None or len(vals) == 0:
                continue
            cnt = 0
            for v in vals:
                if v is not None and math.isfinite(float(v)):
                    cnt += 1
                    if cnt >= min_samples:
                        return cand
        return None

    @staticmethod
    def _channel_candidate_groups(
        cat: ChannelCatalog | None,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        rpm_cands = _resolve_channel_candidates(
            cat,
            ("engine_rpm", "rpm", "obd:rpm", "uds:rpm", "ssm:P8"),
            ("P8",),
            semantic="engine_speed",
        ) or ("engine_rpm", "rpm")
        spd_cands = _resolve_channel_candidates(
            cat,
            ("vehicle_speed_kmh", "speed_kmh", "obd:vss", "uds:vss", "ssm:P9"),
            ("P9",),
            semantic="vehicle_speed",
        ) or ("vehicle_speed_kmh", "speed_kmh")
        tps_cands = _resolve_channel_candidates(
            cat,
            (
                "throttle_pct",
                "tps",
                "absolute_throttle",
                "obd:tps",
                "uds:tps",
                "ssm:P13",
            ),
            ("P13",),
            semantic="throttle_pos",
        ) or ("throttle_pct", "tps")
        if cat is not None:
            tps_pct_cands = tuple(
                cand
                for cand in tps_cands
                if (cat.base_unit_for(cand) or "").strip().lower() in ("", "%", "pct", "percent")
            )
        else:
            tps_pct_cands = tps_cands
        return rpm_cands, spd_cands, tps_pct_cands

    def refresh(self, ctx: WidgetRenderContext) -> None:
        self._last_ctx = ctx
        self._refresh_plugin_presets(ctx)
        ctrl = as_controller(ctx.controller)
        player = getattr(ctrl, "player", None)
        imperial = getattr(ctrl.settings, "unit_system", "metric") == "imperial"
        self._last_imperial = imperial
        if ctx.replay_active and player is not None:
            t0, t1 = player.region()
            src_sig: tuple[object, ...] = (
                "replay",
                id(player.timeline),
                round(t0, 3),
                round(t1, 3),
            )
            max_pts: int | None = None
        else:
            hist_ver = getattr(ctrl.history, "version", 0)
            latest = getattr(ctrl.history, "latest_time", None)
            t1 = 0.0 if latest is None else float(latest)
            t0 = max(0.0, t1 - 60.0)
            src_sig = ("live", hist_ver, round(t1, 1))
            max_pts = 4096

        sig: tuple[object, ...] = (
            src_sig,
            self._profile,
            id(self._baseline),
            imperial,
            ctrl.data_epoch,
        )
        if sig == self._last_sig:
            return
        self._last_sig = sig

        cat = ctx.catalog
        rpm_cands, spd_cands, tps_pct_cands = self._channel_candidate_groups(cat)
        req_keys = list(dict.fromkeys((*rpm_cands, *spd_cands, *tps_pct_cands)))

        win = ctrl.series_window(
            req_keys,
            t_start=t0,
            t_end=t1,
            max_points=max_pts,
            convert_units=False,
        )
        rpm_key = self._first_populated_key(win.series, rpm_cands) or rpm_cands[0]
        spd_key = self._first_populated_key(win.series, spd_cands)
        tps_key = self._first_populated_key(win.series, tps_pct_cands)

        speeds_raw = win.series.get(spd_key) if spd_key is not None else None
        speeds_kmh: Sequence[float | None] | None = speeds_raw
        if speeds_raw is not None and spd_key is not None and cat is not None:
            base_u = dashboard_units.normalize_unit_key(cat.base_unit_for(spd_key))
            if base_u == "mph":
                speeds_kmh = [
                    (float(v) * 1.609344 if v is not None and math.isfinite(float(v)) else None)
                    for v in speeds_raw
                ]

        res = compute_road_dyno_pull(
            win.times,
            win.series.get(rpm_key, ()),
            speeds_kmh=speeds_kmh,
            throttle_pct=win.series.get(tps_key) if tps_key is not None else None,
            profile=self._profile,
        )
        self._last_result = res
        self._render_result(res, imperial=imperial)
