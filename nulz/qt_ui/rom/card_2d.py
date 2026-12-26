"""2D ROM calibration card: interactive curve canvas, table view toggle, and live marker."""

from __future__ import annotations

import contextlib
import math
import textwrap
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom.card_2d_canvas import _Rom2DCurveCanvas
from nulz.qt_ui.rom.card_common import _LiveBadgeState, _RomTableCardBase
from nulz.qt_ui.rom.compare_ui import populate_compare_view_menu
from nulz.qt_ui.rom.heatmap import set_tb_active
from nulz.qt_ui.rom.table_canvas import _RomTableCanvas
from nulz.qt_ui.theme import MONO_CSS, ThemeTokens, current_ui_scale, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.rom.live_tuning import LiveSyncState, LiveTuningManagerProtocol
from nulz.rom.tracker import RomLiveTracker, convert_axis_live_value, interpolate_map_output

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QResizeEvent

    from nulz.channels import ChannelCatalog
    from nulz.qt_ui.grid import WidgetRenderContext
    from nulz.qt_ui.services import DialogService
    from nulz.rom.defs import TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.ops import TableViewMode
    from nulz.workspace import WidgetSpec


class Rom2DWidgetCard(_RomTableCardBase):
    """2D ROM calibration widget card matching the prototype's [Table][Live] curve/table toggle."""

    def __init__(  # noqa: PLR0913
        self,
        spec: WidgetSpec,
        *,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        get_catalog: Callable[[], ChannelCatalog | None],
        on_rom_edited: Callable[[], None],
        on_view_mode_changed: Callable[[TableViewMode], None] | None = None,
        get_live_tuning: Callable[[], LiveTuningManagerProtocol | None] | None = None,
        get_dialogs: Callable[[], DialogService] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(
            spec,
            get_session=get_session,
            get_tracker=get_tracker,
            get_catalog=get_catalog,
            on_rom_edited=on_rom_edited,
            on_view_mode_changed=on_view_mode_changed,
            get_live_tuning=get_live_tuning,
            parent=parent,
        )
        self._get_dialogs = get_dialogs

        vbox = QVBoxLayout(self.body)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        vbox.addWidget(self._build_toolbar())
        vbox.addWidget(self._build_canvas_stack(get_session, get_tracker), 1)
        set_ui_ids(
            (
                (self.view_toggle_btn, "rom2d.view_toggle_btn"),
                (self.live_btn, "rom2d.live_btn"),
                (self.view_mode_btn, "rom2d.view_mode_btn"),
                (self.fit_btn, "rom2d.fit_btn"),
                (self.curve_canvas, "rom2d.curve_canvas"),
                (self.table_canvas, "rom2d.table_canvas"),
            )
        )

        self._sync_tb_styles()
        self._ensure_watched()
        self._update_meta()
        self._sync_table_canvas_geometry()

    def _build_toolbar(self) -> QWidget:
        self._toolbar_wrap = QWidget(self.body)
        self._toolbar_wrap.setObjectName("RomToolbarWrap")
        bar = QHBoxLayout(self._toolbar_wrap)
        bar.setContentsMargins(6, 4, 6, 4)
        bar.setSpacing(4)

        self.view_toggle_btn = QPushButton("Table", self._toolbar_wrap)
        self.view_toggle_btn.setObjectName("RomTbBtn")
        self.view_toggle_btn.setCheckable(True)
        self.view_toggle_btn.setToolTip("Switch between 2D curve and cell table (K)")
        self.view_toggle_btn.toggled.connect(lambda c: self._on_view_toggled(checked=c))
        bar.addWidget(self.view_toggle_btn)

        self.live_btn = QPushButton("Live", self._toolbar_wrap)
        self.live_btn.setObjectName("RomTbBtn")
        self.live_btn.setCheckable(True)
        self.live_btn.setChecked(True)
        self.live_btn.setToolTip("Toggle live telemetry crosshair")
        self.live_btn.toggled.connect(lambda c: self._on_live_toggled(checked=c))
        bar.addWidget(self.live_btn)

        self.view_mode_btn = QPushButton("Cur", self._toolbar_wrap)
        self.view_mode_btn.setObjectName("RomTbBtn")
        self.view_mode_btn.clicked.connect(self._open_view_mode_menu)
        bar.addWidget(self.view_mode_btn)

        self.fit_btn = QPushButton("Fit", self._toolbar_wrap)
        self.fit_btn.setObjectName("RomTbBtn")
        self.fit_btn.setCheckable(True)
        self.fit_btn.setChecked(self._fit_to_card)
        self.fit_btn.setToolTip("Scale table to fit card instead of horizontal scrolling")
        self.fit_btn.toggled.connect(self._on_fit_toggled)
        self.fit_btn.setVisible(False)
        bar.addWidget(self.fit_btn)

        bar.addStretch(1)
        self._build_toolbar_badges(bar)
        return self._toolbar_wrap

    def _build_toolbar_badges(self, bar: QHBoxLayout) -> None:
        self.live_sync_badge = QLabel("", self._toolbar_wrap)
        self.live_sync_badge.setObjectName("RomLiveSyncBadge")
        self.live_sync_badge.hide()
        bar.addWidget(self.live_sync_badge)

        self.mirror_badge = QPushButton("", self._toolbar_wrap)
        self.mirror_badge.setObjectName("RomMirrorBadge")
        self.mirror_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mirror_badge.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.mirror_badge.clicked.connect(self._show_mirror_popover)
        self.mirror_badge.hide()
        bar.addWidget(self.mirror_badge)

        self.cmp_pill = QLabel("", self._toolbar_wrap)
        self.cmp_pill.hide()
        bar.addWidget(self.cmp_pill)

        self.unit_label = QPushButton("", self._toolbar_wrap)
        self.unit_label.setObjectName("RomUnitBtn")
        self.unit_label.setFlat(True)
        self.unit_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.unit_label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.unit_label.setToolTip("Click to switch display units (Metric / Imperial / Raw)")
        self.unit_label.clicked.connect(self._open_unit_menu)
        bar.addWidget(self.unit_label)

        self.live_readout = QLabel("", self._toolbar_wrap)
        bar.addWidget(self.live_readout)

    def _build_canvas_stack(
        self,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
    ) -> QStackedWidget:
        self.stack = QStackedWidget(self.body)
        self._table_scroll = QScrollArea(self.stack)
        self._table_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._table_scroll.setWidgetResizable(self._fit_to_card)
        policy = (
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            if self._fit_to_card
            else Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._table_scroll.setHorizontalScrollBarPolicy(policy)
        self._table_scroll.setVerticalScrollBarPolicy(policy)

        self.table_canvas = _RomTableCanvas(
            get_session,
            get_tracker,
            self._table_id,
            self._table_scroll,
            cell_live_state_fn=self._cell_live_state,
            get_dialogs=self._get_dialogs,
        )
        self._table_scroll.setWidget(self.table_canvas)
        self.curve_canvas = _Rom2DCurveCanvas(
            get_session,
            get_tracker,
            self._table_id,
            get_selected=lambda: self.table_canvas.selected_cells,
            set_selected=lambda cells, anchor: self.table_canvas.select_cells(cells, anchor=anchor),
            parent=self.stack,
        )
        self.curve_canvas.edited.connect(self._handle_edited)
        self.curve_canvas.math_requested.connect(self.open_math_dialog)
        self.curve_canvas.view_toggle_requested.connect(
            lambda: self.view_toggle_btn.setChecked(not self.view_toggle_btn.isChecked())
        )
        self.table_canvas.edited.connect(self._handle_edited)
        self.table_canvas.math_requested.connect(self.open_math_dialog)
        self.table_canvas.axis_setup_requested.connect(self.open_axis_dialog)
        self.table_canvas.view_toggle_requested.connect(
            lambda: self.view_toggle_btn.setChecked(not self.view_toggle_btn.isChecked())
        )
        self.table_canvas.view_mode_requested.connect(self._on_view_mode_signal)
        self.table_canvas.overlay_changed.connect(self._sync_live_from_canvas)
        self.stack.addWidget(self.curve_canvas)
        self.stack.addWidget(self._table_scroll)
        return self.stack

    def _update_canvases(self) -> None:
        self.curve_canvas.update()
        self.table_canvas.update()

    def set_view_mode(self, mode: TableViewMode) -> None:
        self.table_canvas.set_view_mode(mode)
        self.curve_canvas.set_view_mode(mode)
        self._last_meta_sig = None
        self._update_meta()

    def _open_unit_menu(self) -> None:
        menu = QMenu(self)
        self._populate_unit_menu(menu, include_y_axis=False)
        menu.exec(self.unit_label.mapToGlobal(self.unit_label.rect().bottomLeft()))

    def extra_menu_actions(self, menu: QMenu) -> None:
        is_current = self.table_canvas.view_mode == "current"
        edit_act = menu.addAction("Edit Value...\tEnter", self.open_math_dialog)
        edit_act.setEnabled(is_current)
        menu.addAction("Axis Setup...\tX", self.open_axis_dialog)
        menu.addAction("Table Properties & Raw Hex...", self.open_properties_dialog)
        units_menu = menu.addMenu("Display Units")
        self._populate_unit_menu(units_menu, include_y_axis=False)
        menu.addSeparator()
        menu.addAction(
            "Switch to Curve View\tK"
            if self.view_toggle_btn.isChecked()
            else "Switch to Table View\tK",
            lambda: self.view_toggle_btn.setChecked(not self.view_toggle_btn.isChecked()),
        )
        live_act = menu.addAction("Logged Value Cross Hairs")
        live_act.setCheckable(True)
        live_act.setChecked(self.live_btn.isChecked())
        live_act.triggered.connect(lambda c=False: self.live_btn.setChecked(bool(c)))
        fit_act = menu.addAction("Fit Table to Card (Scale)")
        fit_act.setCheckable(True)
        fit_act.setChecked(self._fit_to_card)
        fit_act.triggered.connect(lambda c=False: self.fit_btn.setChecked(bool(c)))
        menu.addSeparator()
        populate_compare_view_menu(
            menu,
            self.table_canvas.view_mode,
            self._request_view_mode,
            allow_compare_modes=self._allow_compare_modes(),
        )
        menu.addSeparator()
        menu.addAction("Reset Live Trail & Hits", self._reset_tracking)
        rev_act = menu.addAction("Revert Entire Table to Stock", self._revert_table)
        rev_act.setEnabled(is_current)

    def _sync_tb_styles(self) -> None:
        set_tb_active(self.view_toggle_btn, active=self.view_toggle_btn.isChecked())
        set_tb_active(self.live_btn, active=self.live_btn.isChecked())
        set_tb_active(self.fit_btn, active=self.fit_btn.isChecked())

    def _on_view_toggled(self, *, checked: bool) -> None:
        self.view_toggle_btn.setText("Curve" if checked else "Table")
        self.fit_btn.setVisible(checked)
        self.stack.setCurrentIndex(1 if checked else 0)
        self._sync_tb_styles()
        if checked:
            self._sync_table_canvas_geometry()

    def _on_fit_toggled(self, checked: bool) -> None:  # noqa: FBT001
        self._persist_fit_option(checked=checked)
        self._sync_tb_styles()

    def _sync_table_canvas_geometry(self) -> None:
        self._sync_table_scroll_size()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_table_canvas_geometry()

    def update_spec(self, spec: WidgetSpec) -> None:
        super().update_spec(spec)
        new_tid = str(spec.options.get("table_id", ""))
        if new_tid != self._table_id:
            self._table_id = new_tid
            self.curve_canvas.set_table_id(new_tid)
            self.table_canvas.set_table_id(new_tid)
        self._last_meta_sig = None
        self._last_render_sig = None
        self._ensure_watched()
        self._update_meta()
        self._update_canvases()

    def _on_live_toggled(self, *, checked: bool) -> None:
        self.curve_canvas.set_show_live(enabled=checked)
        self.table_canvas.set_crosshair(checked)
        self._sync_tb_styles()

    def _sync_live_from_canvas(self) -> None:
        val = self.table_canvas.crosshair_enabled
        self.curve_canvas.set_show_live(enabled=val)
        if self.live_btn.isChecked() != val:
            with QSignalBlocker(self.live_btn):
                self.live_btn.setChecked(val)
        self._sync_tb_styles()

    def _clear_stale_meta(self) -> None:
        self._last_meta_sig = None
        self.unit_label.setText("")
        self.unit_label.hide()
        self._sync_compare_controls(None, None)
        self.mirror_badge.hide()
        self.live_sync_badge.setText("")
        self.live_sync_badge.hide()
        self._table_help_text = ""
        self._mirror_help_text = ""
        self._title_help_btn.hide()
        self._last_live_txt = ""
        self.live_readout.setText("")

    def _refresh_static_meta(
        self,
        session: RomSession,
        tbl: TableDef,
        badge: _LiveBadgeState,
    ) -> None:
        t = self._theme
        self._apply_live_sync_badge(tbl, badge, t)
        active_sc = session.active_scaling(tbl.id)
        x_sc = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
        unit = active_sc.units
        self.unit_label.setText(unit or "raw")
        self.unit_label.show()

        if not (self.spec.title or "").strip():
            self._title_label.setText(tbl.name)
            self._title_label.setToolTip(tbl.name)

        tbl_parts = [
            f"{tbl.name} ({tbl.cols} pts {tbl.storage_type})",
            f"ROM 0x{tbl.address:06X}" + (f" \u00b7 Unit: {unit}" if unit else ""),
        ]
        if tbl.has_mirrors:
            tbl_parts.extend(tbl.mirror_summary_lines())
        if tbl.description:
            tbl_parts.append(textwrap.fill(tbl.description, width=64))
        if tbl.x_axis is not None:
            ax = tbl.x_axis
            x_addr = f"0x{ax.address:06X}" if ax.address is not None else "static"
            x_u_lbl = (x_sc.units if x_sc is not None else "") or "raw"
            tbl_parts.append(
                f"X Axis: {ax.name} ({x_u_lbl}) \u00b7 {x_addr}"
                + (f"\n{textwrap.fill(ax.description, width=64)}" if ax.description else "")
            )
        self._table_help_text = "\n".join(tbl_parts)
        self._title_help_btn.setToolTip("")
        self._title_help_btn.setAccessibleDescription(self._table_help_text)
        self._title_help_btn.show()

        self._apply_mirror_badge(session, tbl, t)
        self._sync_compare_controls(session, tbl)
        self._sync_table_canvas_geometry()

    def _compute_live_readout_text(
        self, session: RomSession, tracker: RomLiveTracker, tbl: TableDef
    ) -> str:
        if tracker.session is not session:
            return ""
        try:
            st = tracker.state_for(tbl.id)
        except KeyError:
            return ""
        if not (
            st.x_val is not None
            and st.interpolated_output is not None
            and math.isfinite(st.x_val)
            and math.isfinite(st.interpolated_output)
        ):
            return ""
        live_out = st.interpolated_output
        if st.fx is not None and math.isfinite(st.fx):
            with contextlib.suppress(IndexError, ValueError):
                cur_mat = session.read_table_matrix_cached(tbl.id)
                recalc_out = interpolate_map_output(cur_mat, 0.0, st.fx)
                if recalc_out is not None and math.isfinite(recalc_out):
                    live_out = recalc_out
        x_base = tbl.x_axis.scaling if tbl.x_axis is not None else None
        x_act = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
        disp_x, xu = convert_axis_live_value(st.x_val, x_base, x_act)
        out_txt = session.active_scaling(tbl.id).format_value(live_out)
        xu_sfx = f" {xu}" if xu else ""
        return f"{disp_x:.0f}{xu_sfx} -> {out_txt}"

    def _update_meta(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            self._clear_stale_meta()
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            self._clear_stale_meta()
            return
        tracker = self._get_tracker()
        rom_has_lt = session.definition.live_tuning is not None
        lt_state = self._table_live_state(tbl) if rom_has_lt else LiveSyncState.IDLE
        mod_n = len(session.modified_cells(tbl.id))
        lt_mgr = self._active_live_manager()
        lt_armed = bool(rom_has_lt and lt_mgr is not None and lt_mgr.armed)
        cmp_sess = session.compare_session
        sig: tuple[object, ...] = (
            id(session),
            session.revision,
            id(cmp_sess) if cmp_sess is not None else 0,
            cmp_sess.revision if cmp_sess is not None else -1,
            self._theme.name,
            round(current_ui_scale(), 2),
            self.table_canvas.view_mode,
            session.has_compare,
            session.compare_label,
            mod_n,
            rom_has_lt,
            lt_state,
            lt_armed,
        )
        if sig != self._last_meta_sig:
            self._last_meta_sig = sig
            badge = _LiveBadgeState(
                rom_has_lt=rom_has_lt, lt_state=lt_state, mod_n=mod_n, lt_armed=lt_armed
            )
            self._refresh_static_meta(session, tbl, badge)

        live_txt = self._compute_live_readout_text(session, tracker, tbl)
        if live_txt != self._last_live_txt:
            self._last_live_txt = live_txt
            self.live_readout.setText(live_txt)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._toolbar_wrap.setStyleSheet(
            f"QWidget#RomToolbarWrap {{ background-color: {theme.panel_head}; "
            f"border-bottom: 1px solid {theme.thin}; }}"
        )
        fs10 = scaled_px(10)
        min_uh = scaled_px(16)
        max_uh = scaled_px(20)
        self.unit_label.setStyleSheet(
            f"QPushButton#RomUnitBtn {{ color: {theme.muted}; font-family: {MONO_CSS}; "
            f"font-size: {fs10}px; background: transparent; border: 1px solid transparent; "
            f"border-radius: 2px; padding: 0px 4px; min-height: {min_uh}px; "
            f"max-height: {max_uh}px; }} "
            f"QPushButton#RomUnitBtn:hover {{ background-color: {theme.raised}; "
            f"border-color: {theme.line}; }}"
        )
        self._apply_cmp_pill_style(theme)
        self.live_readout.setStyleSheet(
            f"color: {theme.cyan}; font-family: {MONO_CSS}; font-size: {fs10}px; font-weight: 600;"
        )
        btn_s = scaled_px(16)
        self._title_help_btn.setFixedSize(btn_s, btn_s)
        self._title_help_btn.setStyleSheet("")
        self.curve_canvas.set_theme(theme)
        self.table_canvas.set_theme(theme)
        self._last_meta_sig = None
        self._last_render_sig = None
        self._update_meta()

    def refresh(self, ctx: WidgetRenderContext) -> None:
        super().refresh(ctx)
        self.render_tick(ctx)

    def render_tick(self, ctx: WidgetRenderContext) -> None:
        self._ensure_watched()
        session = self._get_session()
        static_sig = self._static_render_signature(ctx, session)
        if self._should_skip_render_tick(ctx, static_sig):
            return
        self._update_meta()

        live_sig: float | None = None
        if session is not None and self._table_id:
            tracker = self._get_tracker()
            if tracker.session is session:
                with contextlib.suppress(KeyError):
                    st = tracker.state_for(self._table_id)
                    if st.x_val is not None:
                        live_sig = round(st.x_val, 2)
        sig: tuple[object, ...] = (static_sig, live_sig)
        if sig == self._last_render_sig:
            return
        self._last_render_sig = sig
        if self.stack.currentIndex() == 0:
            self.curve_canvas.update()
        else:
            self.table_canvas.update()


__all__ = ["Rom2DWidgetCard", "_Rom2DCurveCanvas"]
