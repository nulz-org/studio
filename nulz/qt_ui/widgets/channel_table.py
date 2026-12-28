"""Channel table widget matching the prototype's clean borderless signal rows."""

from __future__ import annotations

import math
import zlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QResizeEvent
from PySide6.QtWidgets import (
    QFrame,
    QHeaderView,
    QMenu,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.channels import bank_part, is_channel_alerted
from nulz.events import ChannelStats, SparklineData
from nulz.qt_ui.card_base import base_metric_value
from nulz.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from nulz.qt_ui.theme import (
    DARK_THEME,
    ThemeTokens,
    current_ui_scale,
    scaled_px,
)
from nulz.qt_ui.widgets._common import as_controller, controller_monotonic
from nulz.qt_ui.widgets.channel_table_delegate import (
    _clean_paired_label,
    _fmt,
    _mono_font,
    _SignalRowDelegate,
)

if TYPE_CHECKING:
    from nulz.workspace import WidgetSpec

SPARKLINE_ROLE = Qt.ItemDataRole.UserRole + 10
COLOR_ROLE = Qt.ItemDataRole.UserRole + 11
ALERT_ROLE = Qt.ItemDataRole.UserRole + 12
STATS_CACHE_SECONDS = 0.25
SPARK_CACHE_SECONDS = 0.20


@dataclass(frozen=True)
class _CellStyle:
    fg: QColor
    font: QFont | None = None
    align: Qt.AlignmentFlag | None = None
    alert: bool | None = None


@dataclass(frozen=True)
class _RowFlags:
    paired: bool
    show_minmax: bool
    show_mean: bool
    show_spark: bool


class ChannelTableWidgetCard(WidgetCardBase):
    """Multi-channel table widget with Pair B1/B2, Min/Max, 250 ms cached Mean, and sparklines."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._last_stats_at: float = -1.0
        self._last_stats_key: tuple[object, ...] | None = None
        self._last_spark_at: float = -1.0
        self._last_spark_sig: tuple[object, ...] | None = None
        self._spark_cache: dict[str, SparklineData | tuple[float | None, ...]] = {}
        self._last_refresh_bucket: int = -1
        self._bucket_deferred_at: float | None = None
        self._stats_deferred_at: float | None = None
        self._spark_deferred_at: float | None = None
        self._phase_offset: float = (zlib.crc32(spec.id.encode("utf-8")) % 5) * 0.033
        self._last_refresh_at: float = -1.0
        self._last_refresh_sig: tuple[object, ...] | None = None
        self._stats_cache: dict[str, ChannelStats] = {}
        self._delegate = _SignalRowDelegate(self)
        self._last_headers: tuple[str, ...] = ()
        self._last_show_header: bool | None = None
        self._last_row_h: int = -1
        self._col_widths: dict[int, int] = {}
        self._user_resized_cols: set[int] = set()
        self._programmatic_resize: bool = False
        self._rows_plan_key: tuple[object, ...] | None = None
        self._rows_plan: list[tuple[str, str, str | None]] = []
        self._cell_cache: dict[tuple[int, int], tuple[object, ...]] = {}
        self._sync_scaled_fonts()

        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self.table = QTableWidget(0, 3, self.body)
        self.table.setFrameShape(QFrame.Shape.NoFrame)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(22)
        self.table.setShowGrid(False)
        self.table.setItemDelegate(self._delegate)
        self._lazy_batch_active = False
        self._lazy_updates_disabled = False
        self._col_widths_dirty = False
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_table_context_menu)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.horizontalHeader().sectionResized.connect(self._on_section_resized)
        self.table.setStyleSheet(
            f"QTableWidget {{ border: none; background-color: {DARK_THEME.surface}; }} "
            "QTableWidget::item { padding: 0 3px; border: none; }"
        )
        self.table.viewport().setAutoFillBackground(True)
        layout.addWidget(self.table)

    def _fit_signal_col_width(self) -> None:
        if 0 in self._user_resized_cols or self.table.columnCount() <= 0:
            return
        vp_w = self.table.viewport().width()
        if vp_w <= 0:
            return
        n_cols = self.table.columnCount()
        other_w = sum(self.table.columnWidth(c) for c in range(1, n_cols))
        avail = max(40, vp_w - 2)
        if not self._user_resized_cols and n_cols > 1 and other_w + 56 > avail:
            # Shrink non-signal columns proportionally so no horizontal scrollbar appears.
            target_other = max(24 * (n_cols - 1), avail - 56)
            scale = target_other / max(1, other_w)
            self._programmatic_resize = True
            try:
                new_other = 0
                for c in range(1, n_cols):
                    w_c = max(24, int(self.table.columnWidth(c) * scale))
                    self.table.setColumnWidth(c, w_c)
                    self._col_widths[c] = w_c
                    new_other += w_c
                other_w = new_other
            finally:
                self._programmatic_resize = False
        sig_w = max(48, avail - other_w)
        if abs(self.table.columnWidth(0) - sig_w) > 1:
            self._programmatic_resize = True
            try:
                self.table.setColumnWidth(0, sig_w)
                self._col_widths[0] = sig_w
            finally:
                self._programmatic_resize = False

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_signal_col_width()

    def _on_section_resized(self, logical_index: int, _old: int, new_size: int) -> None:
        if self._programmatic_resize:
            return
        self._user_resized_cols.add(logical_index)
        self._col_widths[logical_index] = new_size
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

    def _sync_scaled_fonts(self) -> None:
        self._val_font = _mono_font(scaled_px(12), bold=True)
        self._unit_font = _mono_font(scaled_px(10), bold=False)
        self._val_fm_w = max(
            7.6 * current_ui_scale(),
            QFontMetricsF(self._val_font).horizontalAdvance("0") * 1.06,
        )
        self._unit_fm_w = max(
            6.4 * current_ui_scale(),
            QFontMetricsF(self._unit_font).horizontalAdvance("m") * 1.06,
        )

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._sync_scaled_fonts()
        self._delegate.set_theme(theme)
        self.table.setStyleSheet(
            f"QTableWidget {{ border: none; background-color: {theme.surface}; }} "
            "QTableWidget::item { padding: 0 3px; border: none; }"
        )
        self._cell_cache.clear()
        self._col_widths.clear()
        self._last_headers = ()
        self._last_row_h = -1
        self._last_refresh_sig = None
        self._last_refresh_bucket = -1
        self.table.viewport().update()

    def pending_refresh_deadline(self) -> float | None:
        deadlines = (
            d
            for d in (
                self._bucket_deferred_at,
                self._stats_deferred_at,
                self._spark_deferred_at,
            )
            if d is not None
        )
        return min(deadlines, default=None)

    def _flag_enabled(self, primary: str, *aliases: str) -> bool:
        opts = self.spec.options
        if primary in opts:
            return bool(opts[primary])
        for alias in aliases:
            if alias in opts:
                return bool(opts[alias])
        return False

    def extra_menu_actions(self, menu: QMenu) -> None:
        items = (
            ("paired", (), "Pair B1 / B2"),
            ("extrema", ("minMax", "show_min_max"), "Min / Max"),
            ("mean", ("show_mean",), "Mean"),
            ("history", ("sparkline", "show_sparkline"), "History sparkline"),
        )
        for opt_key, aliases, label in items:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(self._flag_enabled(opt_key, *aliases))
            act.triggered.connect(
                lambda _checked=False, k=opt_key, al=aliases: self._toggle_option(k, al)
            )
        if self.spec.ids:
            menu.addSeparator()
            menu.addAction(
                "Channel color...",
                lambda: self.color_pick_requested.emit(self.spec.ids[0]),
            )

    def _toggle_option(self, key: str, aliases: tuple[str, ...] = ()) -> None:
        opts = dict(self.spec.options)
        cur = self._flag_enabled(key, *aliases)
        for alias in aliases:
            opts.pop(alias, None)
        opts[key] = not cur
        self.options_updated.emit(self.spec.id, opts)

    def _on_cell_clicked(self, row: int, col: int) -> None:
        if col == 0 and 0 <= row < len(self._rows_plan):
            _lbl, k1, _k2 = self._rows_plan[row]
            self.color_pick_requested.emit(k1)

    def _on_table_context_menu(self, pos: QPoint) -> None:
        row = self.table.rowAt(pos.y())
        if not (0 <= row < len(self._rows_plan)):
            return
        lbl, k1, k2 = self._rows_plan[row]
        menu = QMenu(self)
        if k2 is not None:
            menu.addAction(
                f"Color: {lbl} B1...",
                lambda k=k1: self.color_pick_requested.emit(k),
            )
            menu.addAction(
                f"Color: {lbl} B2...",
                lambda k=k2: self.color_pick_requested.emit(k),
            )
        else:
            menu.addAction(
                f"Channel color ({lbl})...",
                lambda k=k1: self.color_pick_requested.emit(k),
            )
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _row_alert(self, key: str, value: object) -> bool:
        if not self._alert_active:
            return False
        return is_channel_alerted(
            self.spec.alerts,
            key,
            value,
            mode=self.spec.alert_mode,
        )

    def _build_rows_plan(self, ctx: WidgetRenderContext) -> list[tuple[str, str, str | None]]:
        """Return list of ``(display_label, key1, key2_or_None)`` honoring Pair B1/B2."""
        paired = bool(self.spec.options.get("paired", False))
        plan_key: tuple[object, ...] = (self.spec.ids, paired, id(ctx.catalog))
        if plan_key == self._rows_plan_key:
            return self._rows_plan
        ids = list(self.spec.ids)
        rows: list[tuple[str, str, str | None]] = []
        if not paired:
            rows = [
                (
                    ctx.catalog.label_for(k) if ctx.catalog is not None else k,
                    k,
                    None,
                )
                for k in ids
            ]
        else:
            consumed: set[str] = set()
            bank_lookup: dict[tuple[str, int], str] = {}
            for k in ids:
                lbl = ctx.catalog.label_for(k) if ctx.catalog is not None else k
                part = bank_part(k, lbl)
                if part is not None:
                    bank_lookup[(part[0], part[1])] = k

            for k in ids:
                if k in consumed:
                    continue
                lbl = ctx.catalog.label_for(k) if ctx.catalog is not None else k
                part = bank_part(k, lbl)
                if part is not None and part[1] == 1 and (part[0], 2) in bank_lookup:
                    k2 = bank_lookup[(part[0], 2)]
                    consumed.add(k)
                    consumed.add(k2)
                    rows.append((_clean_paired_label(lbl, part[0]), k, k2))
                elif part is not None and part[1] == 2 and (part[0], 1) in bank_lookup:
                    continue
                else:
                    consumed.add(k)
                    rows.append((lbl, k, None))
        self._rows_plan_key = plan_key
        self._rows_plan = rows
        return rows

    def _configure_columns(self, headers: tuple[str, ...], *, show_header: bool) -> None:
        if self._last_headers != headers:
            self._last_headers = headers
            self._cell_cache.clear()
            self._col_widths.clear()
            self._user_resized_cols.clear()
            self.table.clearContents()
            self.table.setColumnCount(len(headers))
            self.table.setHorizontalHeaderLabels(list(headers))
            hdr = self.table.horizontalHeader()
            hdr.setStretchLastSection(False)
            hdr.setMinimumSectionSize(28)
            base_widths = {
                "Signal": 120,
                "Value": 60,
                "B1": 54,
                "B2": 54,
                "Min": 48,
                "Max": 48,
                "Mean": 48,
                "Trend": 60,
                "Unit": 38,
            }
            self._programmatic_resize = True
            try:
                for col, name in enumerate(headers):
                    w_init = base_widths.get(name, 52)
                    hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
                    self.table.setColumnWidth(col, w_init)
                    self._col_widths[col] = w_init
            finally:
                self._programmatic_resize = False
            self._fit_signal_col_width()
            self._last_show_header = None
        if self._last_show_header != show_header:
            self._last_show_header = show_header
            self.table.horizontalHeader().setVisible(show_header)
            if show_header:
                self.table.horizontalHeader().setFixedHeight(20)
                for col, htext in enumerate(headers):
                    item = self.table.horizontalHeaderItem(col)
                    if item is not None:
                        align = (
                            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
                            if col == 0 or htext == "Unit"
                            else Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                        )
                        item.setTextAlignment(align)

    def _ensure_cell(self, row: int, col: int) -> QTableWidgetItem:
        item = self.table.item(row, col)
        if item is None:
            item = QTableWidgetItem()
            self.table.setItem(row, col, item)
        return item

    def _update_cell(self, row: int, col: int, text: str, style: _CellStyle) -> bool:
        font = style.font
        align = style.align
        fg = style.fg
        font_tag = 0 if font is None else (1 if font is self._val_font else 2)
        sig: tuple[object, ...] = (
            text,
            fg.rgba(),
            font_tag,
            int(align) if align is not None else 0,
            style.alert,
        )
        if self._cell_cache.get((row, col)) == sig:
            return False
        self._cell_cache[(row, col)] = sig
        item = self._ensure_cell(row, col)
        if item.text() != text:
            item.setText(text)
        if item.foreground().color() != fg:
            item.setForeground(fg)
        if font is not None and item.font() != font:
            item.setFont(font)
        if align is not None and item.textAlignment() != int(align):
            item.setTextAlignment(align)
        if style.alert is not None and col == 0:
            self._delegate.set_row_alert(row, alerted=style.alert)
        # Grow auto-sized non-label columns lazily unless the user manually resized them.
        if col > 0 and text and col not in self._user_resized_cols:
            char_w = self._val_fm_w if font is self._val_font else self._unit_fm_w
            needed = min(scaled_px(140), math.ceil(len(text) * char_w) + scaled_px(16))
            cur_w = self._col_widths.get(col, 0)
            if needed > cur_w:
                self._col_widths[col] = needed
                self._programmatic_resize = True
                try:
                    self.table.setColumnWidth(col, needed)
                finally:
                    self._programmatic_resize = False
                if self._lazy_batch_active:
                    self._col_widths_dirty = True
                else:
                    self._fit_signal_col_width()
        return True

    def _refresh_stats_cache(
        self,
        ctx: WidgetRenderContext,
        *,
        show_stats: bool,
        cfg_changed: bool,
        now: float,
        meta: tuple[int, str, int],
    ) -> None:
        if not show_stats:
            self._stats_deferred_at = None
            return
        ctrl = as_controller(ctx.controller)
        data_epoch, unit_system, cat_id = meta
        hist_ver = getattr(ctrl.history, "version", None)
        player = getattr(ctrl, "player", None)
        replay_pos = player.position if (ctx.replay_active and player is not None) else None
        replay_playing = bool(ctx.replay_active and player is not None and player.playing)
        stats_key: tuple[object, ...] = (
            self.spec.ids,
            data_epoch,
            unit_system,
            cat_id,
            hist_ver,
            replay_pos,
            ctx.replay_active,
        )
        stats_changed = hist_ver is None or stats_key != self._last_stats_key
        stats_due = (
            self._last_stats_at < 0
            or cfg_changed
            or now < self._last_stats_at
            or (ctx.replay_active and not replay_playing)
            or now >= self._last_stats_at + STATS_CACHE_SECONDS
        )
        if stats_due and (stats_changed or cfg_changed or self._last_stats_at < 0):
            self._stats_cache = ctrl.range_stats(self.spec.ids, window_seconds=30.0)
            self._last_stats_at = now
            self._last_stats_key = stats_key
            self._stats_deferred_at = None
        elif stats_changed:
            self._stats_deferred_at = self._last_stats_at + STATS_CACHE_SECONDS
        else:
            self._stats_deferred_at = None

    def _refresh_spark_cache(
        self,
        ctx: WidgetRenderContext,
        *,
        show_spark: bool,
        now: float,
        meta: tuple[int, str, int],
    ) -> dict[str, SparklineData | tuple[float | None, ...]]:
        if not show_spark or not self.spec.ids:
            self._spark_cache = {}
            self._last_spark_sig = None
            self._spark_deferred_at = None
            return {}
        ctrl = as_controller(ctx.controller)
        data_epoch, unit_system, cat_id = meta
        hist_ver = getattr(ctrl.history, "version", None)
        player = getattr(ctrl, "player", None)
        replay_pos = player.position if (ctx.replay_active and player is not None) else None
        replay_playing = bool(ctx.replay_active and player is not None and player.playing)
        sp_sig_key: tuple[object, ...] = (
            self.spec.ids,
            data_epoch,
            unit_system,
            cat_id,
            hist_ver,
            replay_pos,
            ctx.replay_active,
        )
        spark_changed = hist_ver is None or sp_sig_key != self._last_spark_sig
        spark_due = (
            self._last_spark_at < 0
            or now < self._last_spark_at
            or self._last_spark_sig is None
            or self._last_spark_sig[:4] != sp_sig_key[:4]
            or (ctx.replay_active and not replay_playing and sp_sig_key != self._last_spark_sig)
            or now >= self._last_spark_at + SPARK_CACHE_SECONDS
        )
        if spark_due and spark_changed:
            raw_sparks = ctrl.sparkline_windows(self.spec.ids, window_seconds=30.0, max_points=48)
            self._spark_cache = dict(raw_sparks)
            self._last_spark_sig = sp_sig_key
            self._last_spark_at = now
            self._spark_deferred_at = None
        elif spark_changed:
            self._spark_deferred_at = self._last_spark_at + SPARK_CACHE_SECONDS
        else:
            self._spark_deferred_at = None
        return self._spark_cache

    def _render_paired_cell(
        self,
        ctx: WidgetRenderContext,
        r_idx: int,
        col: int,
        keys: tuple[str | None, int, bool],
    ) -> None:
        k2, d1, row_alert = keys
        t = ctx.theme
        right_align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        if k2 is None:
            self._update_cell(
                r_idx,
                col,
                "",
                _CellStyle(fg=QColor(t.muted), font=self._val_font, align=right_align),
            )
            return
        ctrl = as_controller(ctx.controller)
        spec2 = ctx.catalog.get(k2) if ctx.catalog is not None else None
        d2 = spec2.digits if spec2 is not None else d1
        c2_spec = ctx.colors.get(k2)
        has_color2 = c2_spec is not None and c2_spec not in ("", "neutral", "white")
        c2 = ctx.theme.trace_color(c2_spec) if has_color2 else QColor(t.text)
        fg = QColor(t.red) if row_alert else c2
        self._update_cell(
            r_idx,
            col,
            _fmt(ctrl.metric_value(k2), d2, hexadecimal=spec2.hexadecimal if spec2 else False),
            _CellStyle(fg=fg, font=self._val_font, align=right_align),
        )

    def _render_row_spark(
        self,
        r_idx: int,
        col: int,
        color: QColor,
        series: SparklineData | tuple[float | None, ...],
    ) -> bool:
        if isinstance(series, SparklineData):
            sp_sig: tuple[object, ...] = (
                "spark",
                round(series.t_start, 3),
                round(series.t_end, 3),
                len(series.values),
                color.rgba(),
            )
        else:
            sp_sig = ("spark", id(series), len(series), color.rgba())
        if self._cell_cache.get((r_idx, col)) == sp_sig:
            return False
        self._cell_cache[(r_idx, col)] = sp_sig
        sp_item = self._ensure_cell(r_idx, col)
        if sp_item.text():
            sp_item.setText("")
        self._delegate.set_row_sparkline(r_idx, color, series)
        return True

    def _render_row(
        self,
        ctx: WidgetRenderContext,
        r_idx: int,
        row_info: tuple[str, str, str | None],
        flags: _RowFlags,
        spark_series_map: dict[str, SparklineData | tuple[float | None, ...]],
    ) -> bool:
        ctrl = as_controller(ctx.controller)
        label, k1, k2 = row_info
        t = ctx.theme
        red_fg = QColor(t.red)
        text_fg = QColor(t.text)
        muted_fg = QColor(t.muted)
        right_align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        left_align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter

        spec1 = ctx.catalog.get(k1) if ctx.catalog is not None else None
        d1 = spec1.digits if spec1 is not None else 2
        u1 = spec1.unit if spec1 is not None else ""
        v1 = ctrl.metric_value(k1)
        row_alert = self._row_alert(k1, base_metric_value(ctrl, k1))
        if k2 is not None:
            row_alert = row_alert or self._row_alert(k2, base_metric_value(ctrl, k2))

        c1_spec = ctx.colors.get(k1)
        has_color1 = c1_spec is not None and c1_spec not in ("", "neutral", "white")
        c1 = ctx.theme.trace_color(c1_spec) if has_color1 else text_fg

        self._update_cell(
            r_idx,
            0,
            label,
            _CellStyle(
                fg=red_fg if row_alert else (c1 if has_color1 else text_fg),
                alert=row_alert,
            ),
        )
        col = 1
        self._update_cell(
            r_idx,
            col,
            _fmt(v1, d1, hexadecimal=spec1.hexadecimal if spec1 else False),
            _CellStyle(fg=red_fg if row_alert else c1, font=self._val_font, align=right_align),
        )
        col += 1

        if flags.paired:
            self._render_paired_cell(ctx, r_idx, col, (k2, d1, row_alert))
            col += 1

        st = self._stats_cache.get(k1)
        if flags.show_minmax:
            for stat_val in (st.minimum if st else None, st.maximum if st else None):
                self._update_cell(
                    r_idx,
                    col,
                    _fmt(stat_val, d1),
                    _CellStyle(fg=muted_fg, font=self._val_font, align=right_align),
                )
                col += 1

        if flags.show_mean:
            self._update_cell(
                r_idx,
                col,
                _fmt(st.mean if st else None, d1),
                _CellStyle(fg=muted_fg, font=self._val_font, align=right_align),
            )
            col += 1

        spark_dirty = False
        if flags.show_spark:
            spark_dirty = self._render_row_spark(r_idx, col, c1, spark_series_map.get(k1, ()))
            col += 1

        self._update_cell(
            r_idx,
            col,
            u1,
            _CellStyle(
                fg=red_fg if row_alert else muted_fg,
                font=self._unit_font,
                align=left_align,
            ),
        )
        return spark_dirty

    def _headers_for(self, flags: _RowFlags) -> tuple[str, ...]:
        headers_list = ["Signal"]
        if flags.paired:
            headers_list.extend(["B1", "B2"])
        else:
            headers_list.append("Value")
        if flags.show_minmax:
            headers_list.extend(["Min", "Max"])
        if flags.show_mean:
            headers_list.append("Mean")
        if flags.show_spark:
            headers_list.append("Trend")
        headers_list.append("Unit")
        return tuple(headers_list)

    def _sync_table_rows_and_height(
        self,
        rows_plan: list[tuple[str, str, str | None]],
        *,
        show_header: bool,
    ) -> None:
        if self.table.rowCount() != len(rows_plan):
            self.table.setRowCount(len(rows_plan))
            self._cell_cache.clear()
            self._delegate.clear_row_state()
        avail_h = max(60, self.body.height() - (scaled_px(20) if show_header else 0) - 2)
        if rows_plan:
            row_h = max(scaled_px(18), min(scaled_px(26), avail_h // len(rows_plan)))
            if row_h != self._last_row_h:
                self._last_row_h = row_h
                self.table.verticalHeader().setDefaultSectionSize(row_h)

    def refresh(self, ctx: WidgetRenderContext) -> None:
        ctrl = as_controller(ctx.controller)
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        flags = _RowFlags(
            paired=self._flag_enabled("paired"),
            show_minmax=self._flag_enabled("extrema", "minMax", "show_min_max"),
            show_mean=self._flag_enabled("mean", "show_mean"),
            show_spark=self._flag_enabled("history", "sparkline", "show_sparkline"),
        )
        now = controller_monotonic(ctrl)
        data_epoch = getattr(ctrl, "data_epoch", 0)
        player = getattr(ctrl, "player", None)
        replay_playing = bool(ctx.replay_active and player is not None and player.playing)
        streaming = (not ctx.replay_active) or replay_playing
        unit_system = getattr(getattr(ctrl, "settings", None), "unit_system", "metric")
        cat_id = id(ctx.catalog)
        paused_pos = (
            player.position
            if (ctx.replay_active and player is not None and not replay_playing)
            else None
        )
        cfg_sig: tuple[object, ...] = (
            self.spec.ids,
            flags,
            ctx.theme.name,
            round(current_ui_scale(), 2),
            alert,
            self.spec.alerts,
            self.spec.alert_mode,
            data_epoch,
            unit_system,
            cat_id,
            self.body.height(),
            paused_pos,
        )
        cfg_changed = cfg_sig != self._last_refresh_sig
        bucket = int((now + self._phase_offset) * 5.0)
        due_sub = (self._stats_deferred_at is not None and now >= self._stats_deferred_at) or (
            self._spark_deferred_at is not None and now >= self._spark_deferred_at
        )
        if not cfg_changed and not due_sub and streaming and bucket == self._last_refresh_bucket:
            self._bucket_deferred_at = (bucket + 1) / 5.0 - self._phase_offset + 1e-4
            return
        self._bucket_deferred_at = None
        self._last_refresh_sig = cfg_sig
        self._last_refresh_bucket = bucket
        self._last_refresh_at = now

        headers = self._headers_for(flags)
        self._delegate.set_spark_col(headers.index("Trend") if "Trend" in headers else -1)
        show_header = flags.paired or flags.show_minmax or flags.show_mean or flags.show_spark
        self._configure_columns(headers, show_header=show_header)

        self._refresh_stats_cache(
            ctx,
            show_stats=flags.show_minmax or flags.show_mean,
            cfg_changed=cfg_changed,
            now=now,
            meta=(data_epoch, unit_system, cat_id),
        )

        spark_series_map = self._refresh_spark_cache(
            ctx,
            show_spark=flags.show_spark,
            now=now,
            meta=(data_epoch, unit_system, cat_id),
        )
        rows_plan = self._build_rows_plan(ctx)
        self._sync_table_rows_and_height(rows_plan, show_header=show_header)

        spark_dirty = False
        self._lazy_batch_active = True
        self._lazy_updates_disabled = False
        self._col_widths_dirty = False
        try:
            for r_idx, row_info in enumerate(rows_plan):
                if self._render_row(ctx, r_idx, row_info, flags, spark_series_map):
                    spark_dirty = True
        finally:
            self._lazy_batch_active = False
            if self._col_widths_dirty:
                self._col_widths_dirty = False
                self._fit_signal_col_width()
            if self._lazy_updates_disabled:
                self._lazy_updates_disabled = False
                self.table.setUpdatesEnabled(True)
        if spark_dirty:
            self.table.viewport().update()
