"""2D ROM calibration card: interactive curve canvas, table view toggle, and live marker."""

from __future__ import annotations

import contextlib
import math
import textwrap
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QMenu,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom.card_2d_canvas import _Rom2DCurveCanvas
from nulz.qt_ui.rom.card_common import _RomTableCardBase
from nulz.qt_ui.rom.compare_ui import populate_compare_view_menu
from nulz.qt_ui.rom.heatmap import set_tb_active
from nulz.qt_ui.rom.table_canvas import _RomTableCanvas
from nulz.qt_ui.theme import ThemeTokens, current_ui_scale
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.rom.card_options import (
    Rom2DDisplayMode,
    is_discrete_x_axis,
    normalize_rom2d_display_mode,
)
from nulz.rom.tracker import RomLiveTracker, convert_axis_live_value, interpolate_map_output

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from PySide6.QtGui import QResizeEvent

    from nulz.channels import ChannelCatalog
    from nulz.qt_ui.grid import WidgetRenderContext
    from nulz.qt_ui.rom.card_common import _LiveBadgeState
    from nulz.qt_ui.services import DialogService
    from nulz.rom.defs import TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.live_tuning import LiveTuningManagerProtocol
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

        self._syncing_options = True
        try:
            self._apply_display_options_from_spec(spec.options, initial=True)
        finally:
            self._syncing_options = False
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
        self._build_common_toolbar_badges(bar, include_dirty=False)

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

    def _effective_display_mode(self, options: Mapping[str, object]) -> Rom2DDisplayMode:
        explicit = normalize_rom2d_display_mode(options.get("display_mode"))
        if explicit is not None:
            return explicit
        session = self._get_session()
        if session is not None and self._table_id:
            with contextlib.suppress(KeyError):
                if is_discrete_x_axis(session.table(self._table_id)):
                    return "table"
        return "curve"

    def _apply_view_state(self, *, is_table: bool) -> None:
        if self.view_toggle_btn.isChecked() != is_table:
            with QSignalBlocker(self.view_toggle_btn):
                self.view_toggle_btn.setChecked(is_table)
        self.view_toggle_btn.setText("Curve" if is_table else "Table")
        self.fit_btn.setVisible(is_table)
        self.stack.setCurrentIndex(1 if is_table else 0)
        self._sync_tb_styles()
        if is_table:
            self._sync_table_canvas_geometry()

    def _apply_display_options_from_spec(
        self, options: Mapping[str, object], *, initial: bool = False
    ) -> bool:
        changed = False
        want_table = self._effective_display_mode(options) == "table"
        if initial or want_table != self.view_toggle_btn.isChecked():
            self._apply_view_state(is_table=want_table)
            changed = True
        want_crosshair = bool(options.get("crosshair", True))
        if initial or want_crosshair != self.live_btn.isChecked():
            with QSignalBlocker(self.live_btn):
                self.live_btn.setChecked(want_crosshair)
            self.curve_canvas.set_show_live(enabled=want_crosshair)
            self.table_canvas.set_crosshair(want_crosshair)
            self._sync_tb_styles()
            changed = True
        return changed

    def _sync_tb_styles(self) -> None:
        set_tb_active(self.view_toggle_btn, active=self.view_toggle_btn.isChecked())
        set_tb_active(self.live_btn, active=self.live_btn.isChecked())
        set_tb_active(self.fit_btn, active=self.fit_btn.isChecked())

    def _on_view_toggled(self, *, checked: bool) -> None:
        self._apply_view_state(is_table=checked)
        self._persist_option_changes({"display_mode": "table" if checked else "curve"})

    def _on_fit_toggled(self, checked: bool) -> None:  # noqa: FBT001
        self._persist_fit_option(checked=checked)
        self._sync_tb_styles()

    def _sync_table_canvas_geometry(self) -> None:
        self._sync_table_scroll_size()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_table_canvas_geometry()

    def _apply_table_id(self, table_id: str) -> None:
        self.curve_canvas.set_table_id(table_id)
        self.table_canvas.set_table_id(table_id)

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
        if not self._syncing_options and bool(self.spec.options.get("crosshair", True)) != val:
            self._persist_option_changes({"crosshair": val})

    def _clear_stale_meta(self) -> None:
        self._last_meta_sig = None
        self._set_live_active(active=False)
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
        x_sc = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
        unit = self._sync_title_and_unit_meta(session, tbl)
        if normalize_rom2d_display_mode(self.spec.options.get("display_mode")) is None:
            want_table = is_discrete_x_axis(tbl)
            if want_table != self.view_toggle_btn.isChecked():
                self._syncing_options = True
                try:
                    self._apply_view_state(is_table=want_table)
                finally:
                    self._syncing_options = False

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
        mod_n = len(session.modified_cells(tbl.id))
        cmp_sess = session.compare_session
        badge = self._compute_live_badge_state(session, tbl, mod_n)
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
            self.spec.title,
            badge,
        )
        if sig != self._last_meta_sig:
            self._last_meta_sig = sig
            self._refresh_static_meta(session, tbl, badge)

        live_txt = self._compute_live_readout_text(session, tracker, tbl)
        if live_txt != self._last_live_txt:
            self._last_live_txt = live_txt
            self.live_readout.setText(live_txt)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._apply_common_toolbar_styles(theme)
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
