"""3D ROM calibration card: heatmap table, 3D surface viewer, compact toolbar, and live readout."""

from __future__ import annotations

import contextlib
import math
import textwrap
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom._rom_ids import tag_rom3d_card
from nulz.qt_ui.rom.card_3d_surface_paint import _Rom3DSurfaceCanvas
from nulz.qt_ui.rom.card_common import _RomTableCardBase
from nulz.qt_ui.rom.compare_ui import COMPARE_FALLBACK_SYMBOL, populate_compare_view_menu
from nulz.qt_ui.rom.heatmap import set_tb_active
from nulz.qt_ui.rom.help_popover import show_help_popover
from nulz.qt_ui.rom.table_canvas import _RomTableCanvas
from nulz.qt_ui.rom.ui_helpers import ElidedTextLabel
from nulz.qt_ui.theme import MONO_CSS, ThemeTokens, current_ui_scale, scaled_px
from nulz.rom.card_options import (
    normalize_rom3d_cell_overlay,
    normalize_rom3d_display_mode,
)
from nulz.rom.ops import compare_table_status
from nulz.rom.tracker import RomLiveTracker, convert_axis_live_value, interpolate_map_output

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from nulz.channels import ChannelCatalog
    from nulz.qt_ui.grid import WidgetRenderContext
    from nulz.qt_ui.rom.card_common import _LiveBadgeState
    from nulz.qt_ui.services import DialogService
    from nulz.rom.defs import TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.live_tuning import LiveTuningManagerProtocol
    from nulz.rom.ops import TableViewMode
    from nulz.workspace import WidgetSpec


class Rom3DWidgetCard(_RomTableCardBase):
    """3D ROM calibration widget card with compact toolbar, axis captions, and live readout."""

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
        self._hit_cycle = ("hits", "avg", "off")
        self._hit_idx = 0
        self._x_axis_help_text: str = ""

        vbox = QVBoxLayout(self.body)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        vbox.addWidget(self._build_toolbar())
        vbox.addWidget(self._build_caption_bar())
        vbox.addWidget(self._build_canvas_stack(get_session, get_tracker), 1)
        tag_rom3d_card(self)

        self._syncing_options = True
        try:
            self._apply_display_options_from_spec(spec.options, initial=True)
        finally:
            self._syncing_options = False
        self._ensure_watched()
        self._update_meta()
        self._sync_table_canvas_size()

    def _build_toolbar(self) -> QWidget:
        self._toolbar_wrap = QWidget(self.body)
        self._toolbar_wrap.setObjectName("RomToolbarWrap")
        bar = QHBoxLayout(self._toolbar_wrap)
        bar.setContentsMargins(6, 4, 6, 4)
        bar.setSpacing(4)

        self.surface_btn = QPushButton("3D", self._toolbar_wrap)
        self.surface_btn.setObjectName("RomTbBtn")
        self.surface_btn.setCheckable(True)
        self.surface_btn.setToolTip("Toggle 3D Surface / Table view (K)")
        self.surface_btn.toggled.connect(lambda c: self._on_surface_toggled(checked=c))
        bar.addWidget(self.surface_btn)

        self.heat_btn = QPushButton("Heat", self._toolbar_wrap)
        self.heat_btn.setObjectName("RomTbBtn")
        self.heat_btn.setCheckable(True)
        self.heat_btn.setChecked(True)
        self.heat_btn.setToolTip("Toggle heatmap gradient (H)")
        self.heat_btn.toggled.connect(lambda c: self._on_heat_toggled(checked=c))
        bar.addWidget(self.heat_btn)

        self.cross_btn = QPushButton("Cross", self._toolbar_wrap)
        self.cross_btn.setObjectName("RomTbBtn")
        self.cross_btn.setCheckable(True)
        self.cross_btn.setChecked(True)
        self.cross_btn.setToolTip("Logged value crosshairs")
        self.cross_btn.toggled.connect(lambda c: self._on_cross_toggled(checked=c))
        bar.addWidget(self.cross_btn)

        self.trail_btn = QPushButton("Trail", self._toolbar_wrap)
        self.trail_btn.setObjectName("RomTbBtn")
        self.trail_btn.setCheckable(True)
        self.trail_btn.setChecked(True)
        self.trail_btn.setToolTip("Snake trail")
        self.trail_btn.toggled.connect(lambda c: self._on_trail_toggled(checked=c))
        bar.addWidget(self.trail_btn)

        self.hits_btn = QPushButton("Hits", self._toolbar_wrap)
        self.hits_btn.setObjectName("RomTbBtn")
        self.hits_btn.setToolTip("Cycle cell overlay: Hits / Log Avg / Off")
        self.hits_btn.clicked.connect(self._cycle_hits)
        bar.addWidget(self.hits_btn)

        self.view_mode_btn = QPushButton("Cur", self._toolbar_wrap)
        self.view_mode_btn.setObjectName("RomTbBtn")
        self.view_mode_btn.clicked.connect(self._open_view_mode_menu)
        bar.addWidget(self.view_mode_btn)

        self.fit_btn = QPushButton("Fit", self._toolbar_wrap)
        self.fit_btn.setObjectName("RomTbBtn")
        self.fit_btn.setCheckable(True)
        self.fit_btn.setChecked(self._fit_to_card)
        self.fit_btn.setToolTip("Scale table to fit card instead of scrolling")
        self.fit_btn.toggled.connect(self._on_fit_toggled)
        bar.addWidget(self.fit_btn)

        bar.addStretch(1)
        self._build_common_toolbar_badges(bar, include_dirty=True)
        return self._toolbar_wrap

    def _build_caption_bar(self) -> QWidget:
        self._caption_wrap = QWidget(self.body)
        self._caption_wrap.setObjectName("RomCaptionWrap")
        cap = QHBoxLayout(self._caption_wrap)
        cap.setContentsMargins(8, 2, 8, 2)
        cap.setSpacing(8)
        self._cap_left = ElidedTextLabel(
            "", self._caption_wrap, h_policy=QSizePolicy.Policy.Expanding, min_width=130
        )
        self._cap_left.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._cap_right = ElidedTextLabel(
            "", self._caption_wrap, h_policy=QSizePolicy.Policy.Maximum, min_width=40
        )
        self._cap_right.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._x_help_btn = QPushButton("?", self._caption_wrap)
        self._x_help_btn.setObjectName("HelpBadgeBtn")
        self._x_help_btn.setFixedSize(16, 16)
        self._x_help_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._x_help_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._x_help_btn.clicked.connect(self._show_x_axis_help)
        cap.addWidget(self._cap_left, 1)
        cap.addWidget(self._cap_right)
        cap.addWidget(self._x_help_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        return self._caption_wrap

    def _build_canvas_stack(
        self,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
    ) -> QStackedWidget:
        self.stack = QStackedWidget(self.body)
        self._table_scroll = QScrollArea(self.stack)
        self._table_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._table_scroll.setWidgetResizable(self._fit_to_card)
        self._table_scroll.viewport().installEventFilter(self)

        self.table_canvas = _RomTableCanvas(
            get_session,
            get_tracker,
            self._table_id,
            self._table_scroll,
            cell_live_state_fn=self._cell_live_state,
            get_dialogs=self._get_dialogs,
        )
        self.table_canvas.edited.connect(self._handle_edited)
        self.table_canvas.math_requested.connect(self.open_math_dialog)
        self.table_canvas.axis_setup_requested.connect(self.open_axis_dialog)
        self.table_canvas.view_toggle_requested.connect(self._toggle_surface_view)
        self.table_canvas.view_mode_requested.connect(self._on_view_mode_signal)
        self.table_canvas.projection_requested.connect(self._apply_projection_from_menu)
        self.table_canvas.overlay_changed.connect(self._sync_buttons_from_canvas)
        self._table_scroll.setWidget(self.table_canvas)

        self.surface_canvas = _Rom3DSurfaceCanvas(
            get_session,
            get_tracker,
            self._table_id,
            get_selected=lambda: self.table_canvas.selected_cells,
            set_selected=lambda cells, anchor: self.table_canvas.select_cells(cells, anchor=anchor),
            parent=self.stack,
        )
        self.surface_canvas.edited.connect(self._handle_edited)
        self.surface_canvas.math_requested.connect(self.open_math_dialog)
        self.surface_canvas.projection_toggled.connect(
            lambda: self.proj_btn.setChecked(not self.proj_btn.isChecked())
        )
        self.surface_canvas.edit_mode_toggled.connect(
            lambda: self.edit_mode_btn.setChecked(not self.edit_mode_btn.isChecked())
        )
        self.surface_canvas.view_toggle_requested.connect(self._toggle_surface_view)
        self._build_cam_overlay()

        self.stack.addWidget(self._table_scroll)
        self.stack.addWidget(self.surface_canvas)
        return self.stack

    def _build_cam_overlay(self) -> None:
        self._cam_overlay = QWidget(self.surface_canvas)
        cam_row = QHBoxLayout(self._cam_overlay)
        cam_row.setContentsMargins(0, 0, 0, 0)
        cam_row.setSpacing(6)

        mode_seg = QHBoxLayout()
        mode_seg.setSpacing(0)
        self._orbit_seg_btn = QPushButton("Orbit", self._cam_overlay)
        self._orbit_seg_btn.setFixedHeight(22)
        self._orbit_seg_btn.clicked.connect(lambda: self.edit_mode_btn.setChecked(False))
        self.edit_mode_btn = QPushButton("Edit", self._cam_overlay)
        self.edit_mode_btn.setCheckable(True)
        self.edit_mode_btn.setFixedHeight(22)
        self.edit_mode_btn.setToolTip("Toggle Orbit / Edit Z drag mode (E)")
        self.edit_mode_btn.toggled.connect(lambda c: self._on_edit_mode_toggled(checked=c))
        mode_seg.addWidget(self._orbit_seg_btn)
        mode_seg.addWidget(self.edit_mode_btn)
        cam_row.addLayout(mode_seg)

        proj_seg = QHBoxLayout()
        proj_seg.setSpacing(0)
        self._persp_seg_btn = QPushButton("Persp", self._cam_overlay)
        self._persp_seg_btn.setFixedHeight(22)
        self._persp_seg_btn.clicked.connect(lambda: self.proj_btn.setChecked(False))
        self.proj_btn = QPushButton("Iso", self._cam_overlay)
        self.proj_btn.setCheckable(True)
        self.proj_btn.setChecked(True)
        self.proj_btn.setFixedHeight(22)
        self.proj_btn.setToolTip("Toggle Perspective / Isometric projection (P)")
        self.proj_btn.toggled.connect(lambda c: self._on_proj_toggled(checked=c))
        proj_seg.addWidget(self._persp_seg_btn)
        proj_seg.addWidget(self.proj_btn)
        cam_row.addLayout(proj_seg)

        self.reset_cam_btn = QPushButton("Reset", self._cam_overlay)
        self.reset_cam_btn.setFixedHeight(22)
        self.reset_cam_btn.setToolTip("Reset 3D camera orbit and zoom (R)")
        self.reset_cam_btn.clicked.connect(self.surface_canvas.reset_camera)
        cam_row.addWidget(self.reset_cam_btn)
        self._cam_overlay.adjustSize()
        self.surface_canvas.installEventFilter(self)

    def _update_canvases(self) -> None:
        self.table_canvas.update()
        self.surface_canvas.update()

    def _apply_canvas_view_mode(self, mode: TableViewMode) -> None:
        self.table_canvas.set_view_mode(mode)
        self.surface_canvas.set_view_mode(mode)

    def _open_unit_menu(self) -> None:
        menu = QMenu(self)
        self._populate_unit_menu(menu, include_y_axis=True)
        menu.exec(self.unit_label.mapToGlobal(self.unit_label.rect().bottomLeft()))

    def extra_menu_actions(self, menu: QMenu) -> None:
        is_current = self.table_canvas.view_mode == "current"
        edit_act = menu.addAction("Edit Value...\tEnter", self.open_math_dialog)
        edit_act.setEnabled(is_current)
        menu.addAction("Axis Setup...\tX", self.open_axis_dialog)
        menu.addAction("Table Properties & Raw Hex...", self.open_properties_dialog)
        units_menu = menu.addMenu("Display Units")
        self._populate_unit_menu(units_menu, include_y_axis=True)
        menu.addSeparator()
        menu.addAction(
            "Switch to Table View\tK"
            if self.surface_btn.isChecked()
            else "Switch to Graphic View\tK",
            self._toggle_surface_view,
        )
        toggles: tuple[tuple[str, bool, Callable[[bool], None]], ...] = (
            ("Fit Table to Card (Scale)", self._fit_to_card, self.fit_btn.setChecked),
            (
                "Colour Gradient\tH",
                self.table_canvas.gradient_enabled,
                self.table_canvas.set_gradient,
            ),
            (
                "Reverse Load Axis",
                self.table_canvas.reverse_y_enabled,
                self.table_canvas.set_reverse_y,
            ),
            (
                "Logged Value Cross Hairs",
                self.table_canvas.crosshair_enabled,
                self.table_canvas.set_crosshair,
            ),
            (
                "Snake Trail",
                self.table_canvas.snake_trail_enabled,
                self.table_canvas.set_snake_trail,
            ),
        )
        for label, checked, cb in toggles:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(checked)
            act.triggered.connect(lambda c=False, fn=cb: fn(bool(c)))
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

    def _toggle_surface_view(self) -> None:
        self.surface_btn.setChecked(not self.surface_btn.isChecked())

    def _apply_projection_from_menu(self, proj: str) -> None:
        self.proj_btn.setChecked(proj == "iso")

    def _apply_surface_view_state(self, *, is_surface: bool, focus: bool = False) -> None:
        if self.surface_btn.isChecked() != is_surface:
            with QSignalBlocker(self.surface_btn):
                self.surface_btn.setChecked(is_surface)
        self.surface_btn.setText("Table" if is_surface else "3D")
        self.stack.setCurrentIndex(1 if is_surface else 0)
        self._caption_wrap.setVisible(not is_surface)
        self.fit_btn.setVisible(not is_surface)
        if is_surface:
            self._position_cam_overlay()
            if focus:
                self.surface_canvas.setFocus()
        else:
            self._sync_table_canvas_size()
            if focus:
                self.table_canvas.setFocus()
        self._sync_tb_styles()

    def _apply_display_options_from_spec(
        self, options: Mapping[str, object], *, initial: bool = False
    ) -> bool:
        changed = False
        want_heat = bool(options.get("heatmap", True))
        if initial or want_heat != self.table_canvas.gradient_enabled:
            self.table_canvas.set_gradient(want_heat)
            changed = True
        want_cross = bool(options.get("crosshair", True))
        if initial or want_cross != self.table_canvas.crosshair_enabled:
            self.table_canvas.set_crosshair(want_cross)
            changed = True
        want_trail = bool(options.get("trail", True))
        if initial or want_trail != self.table_canvas.snake_trail_enabled:
            self.table_canvas.set_snake_trail(want_trail)
            changed = True
        want_overlay = normalize_rom3d_cell_overlay(options.get("cell_overlay")) or "hits"
        if initial or want_overlay != self.table_canvas.hit_mode:
            self.table_canvas.set_hit_mode(want_overlay)
            changed = True
        want_surface = (
            normalize_rom3d_display_mode(options.get("display_mode")) or "table"
        ) == "surface"
        if initial or want_surface != self.surface_btn.isChecked():
            self._apply_surface_view_state(is_surface=want_surface, focus=False)
            changed = True
        if changed:
            self._sync_buttons_from_canvas()
        return changed

    def _sync_buttons_from_canvas(self) -> None:
        for btn, val in (
            (self.heat_btn, self.table_canvas.gradient_enabled),
            (self.cross_btn, self.table_canvas.crosshair_enabled),
            (self.trail_btn, self.table_canvas.snake_trail_enabled),
        ):
            if btn.isChecked() != val:
                with QSignalBlocker(btn):
                    btn.setChecked(val)
        hm = self.table_canvas.hit_mode
        if hm in self._hit_cycle:
            self._hit_idx = self._hit_cycle.index(hm)
        self.hits_btn.setText(
            "Hits" if hm == "hits" else ("Log Avg" if hm == "avg" else "Hits:Off")
        )
        self._sync_tb_styles()
        if self._syncing_options:
            return
        updates: dict[str, object] = {}
        if bool(self.spec.options.get("heatmap", True)) != self.table_canvas.gradient_enabled:
            updates["heatmap"] = self.table_canvas.gradient_enabled
        if bool(self.spec.options.get("crosshair", True)) != self.table_canvas.crosshair_enabled:
            updates["crosshair"] = self.table_canvas.crosshair_enabled
        if bool(self.spec.options.get("trail", True)) != self.table_canvas.snake_trail_enabled:
            updates["trail"] = self.table_canvas.snake_trail_enabled
        cur_overlay = normalize_rom3d_cell_overlay(self.spec.options.get("cell_overlay")) or "hits"
        if cur_overlay != hm:
            updates["cell_overlay"] = hm
        if updates:
            self._persist_option_changes(updates)

    def _sync_tb_styles(self) -> None:
        set_tb_active(self.surface_btn, active=self.surface_btn.isChecked())
        set_tb_active(self.heat_btn, active=self.heat_btn.isChecked())
        set_tb_active(self.cross_btn, active=self.cross_btn.isChecked())
        set_tb_active(self.trail_btn, active=self.trail_btn.isChecked())
        set_tb_active(self.hits_btn, active=self._hit_cycle[self._hit_idx] != "off")
        set_tb_active(self.fit_btn, active=self.fit_btn.isChecked())
        self._style_cam_overlay()

    def _style_cam_overlay(self) -> None:
        t = self._theme
        is_edit = self.edit_mode_btn.isChecked()
        is_iso = self.proj_btn.isChecked()

        def _seg_css(*, active: bool) -> str:
            bot = t.cyan if active else t.line
            fg = t.cyan if active else t.muted
            return (
                f"background-color: {t.bg}; color: {fg}; border: 1px solid {t.line}; "
                f"border-bottom: 2px solid {bot}; border-radius: 0; padding: 0 8px; "
                f"font-family: {MONO_CSS}; font-size: 10px; font-weight: 600;"
            )

        self._orbit_seg_btn.setStyleSheet(_seg_css(active=not is_edit))
        self.edit_mode_btn.setStyleSheet(_seg_css(active=is_edit))
        self._persp_seg_btn.setStyleSheet(_seg_css(active=not is_iso))
        self.proj_btn.setStyleSheet(_seg_css(active=is_iso))
        self.reset_cam_btn.setStyleSheet(
            f"background-color: {t.bg}; color: {t.text}; border: 1px solid {t.line}; "
            f"border-radius: 2px; padding: 0 8px; font-family: {MONO_CSS}; "
            f"font-size: 10px; font-weight: 600;"
        )
        self._cam_overlay.adjustSize()
        self._position_cam_overlay()

    def _position_cam_overlay(self) -> None:
        w = self.surface_canvas.width()
        ow = self._cam_overlay.width()
        self._cam_overlay.move(max(8, w - ow - 10), 8)
        self._cam_overlay.raise_()

    def _on_fit_toggled(self, checked: bool) -> None:  # noqa: FBT001
        self._persist_fit_option(checked=checked)
        self._sync_tb_styles()

    def _sync_table_canvas_size(self) -> None:
        self._sync_table_scroll_size()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Resize:
            if obj is self._table_scroll.viewport():
                self._sync_table_canvas_size()
            elif obj is self.surface_canvas:
                self._position_cam_overlay()
        return super().eventFilter(obj, event)

    def _show_x_axis_help(self) -> None:
        if self._x_axis_help_text:
            show_help_popover(self._x_help_btn, self._x_axis_help_text, theme=self._theme)

    def _apply_table_id(self, table_id: str) -> None:
        self.table_canvas.set_table_id(table_id)
        self.surface_canvas.set_table_id(table_id)

    def _on_heat_toggled(self, *, checked: bool) -> None:
        self.table_canvas.set_gradient(checked)
        self._sync_tb_styles()

    def _on_cross_toggled(self, *, checked: bool) -> None:
        self.table_canvas.set_crosshair(checked)
        self._sync_tb_styles()

    def _on_trail_toggled(self, *, checked: bool) -> None:
        self.table_canvas.set_snake_trail(checked)
        self._sync_tb_styles()

    def _cycle_hits(self) -> None:
        self._hit_idx = (self._hit_idx + 1) % len(self._hit_cycle)
        mode = self._hit_cycle[self._hit_idx]
        self.hits_btn.setText(
            "Hits" if mode == "hits" else ("Log Avg" if mode == "avg" else "Hits:Off")
        )
        self.table_canvas.set_hit_mode(mode)
        self._sync_tb_styles()

    def _on_proj_toggled(self, *, checked: bool) -> None:
        proj = "iso" if checked else "persp"
        self.surface_canvas.set_projection(proj)
        self.table_canvas.set_projection_state(proj)
        self._sync_tb_styles()

    def _on_edit_mode_toggled(self, *, checked: bool) -> None:
        self.surface_canvas.set_interaction_mode("edit" if checked else "orbit")
        self._sync_tb_styles()

    def _on_surface_toggled(self, *, checked: bool) -> None:
        self._apply_surface_view_state(is_surface=checked, focus=True)
        self._persist_option_changes({"display_mode": "surface" if checked else "table"})

    def _clear_stale_meta(self) -> None:
        self._last_meta_sig = None
        self._set_live_active(active=False)
        self.unit_label.setText("")
        self.unit_label.hide()
        self._sync_compare_controls(None, None)
        self.dirty_label.setText("")
        self.dirty_label.hide()
        self.mirror_badge.hide()
        self.live_sync_badge.setText("")
        self.live_sync_badge.hide()
        self._table_help_text = ""
        self._x_axis_help_text = ""
        self._mirror_help_text = ""
        self._title_help_btn.hide()
        self._x_help_btn.hide()
        self._cap_left.set_pinned_suffix("")
        self._cap_left.setText("")
        self._cap_right.setText("")
        self._last_live_txt = ""
        self.live_readout.setText("")

    def _refresh_axis_help(
        self, session: RomSession, tracker: RomLiveTracker, tbl: TableDef
    ) -> None:
        if tbl.x_axis is None:
            self._x_axis_help_text = ""
            self._x_help_btn.hide()
            return
        ax = tbl.x_axis
        x_sc = session.active_axis_scaling(tbl.id, "x")
        x_parts = [f"X Axis: {ax.name}" + (f" ({x_sc.units})" if x_sc.units else "")]
        if ax.description:
            x_parts.append(textwrap.fill(ax.description, width=64))
        if ax.address is not None:
            x_addr = f"ROM 0x{ax.address:06X}"
            if ax.mirrors:
                x_addr += " + " + ", ".join(f"0x{m:06X}" for m in ax.mirrors)
            x_parts.append(f"{x_addr} \u00b7 {ax.length} breakpoints ({ax.storage_type})")
        else:
            x_parts.append(f"Static axis \u00b7 {ax.length} breakpoints")
        if tracker.session is session:
            b = tracker.binding_for(tbl.id)
            if b.x_channel is not None and b.x_channel:
                x_parts.append(f"Live channel: {b.x_channel}")
        self._x_axis_help_text = "\n".join(x_parts)
        self._x_help_btn.setToolTip("")
        self._x_help_btn.setAccessibleDescription(self._x_axis_help_text)
        self._x_help_btn.show()

    def _build_table_help_text(self, session: RomSession, tbl: TableDef, unit: str) -> str:
        tbl_parts = [
            f"{tbl.name} ({tbl.rows}x{tbl.cols} {tbl.storage_type})",
            f"ROM 0x{tbl.address:06X}" + (f" \u00b7 Unit: {unit}" if unit else ""),
        ]
        if tbl.has_mirrors:
            tbl_parts.extend(tbl.mirror_summary_lines())
        if tbl.description:
            tbl_parts.append(textwrap.fill(tbl.description, width=64))
        if tbl.y_axis is not None:
            yax = tbl.y_axis
            y_sc = session.active_axis_scaling(tbl.id, "y")
            if yax.address is not None:
                y_addr = f"ROM 0x{yax.address:06X}"
                if yax.mirrors:
                    y_addr += " + " + ", ".join(f"0x{m:06X}" for m in yax.mirrors)
            else:
                y_addr = "Static axis"
            y_unit = f" ({y_sc.units})" if y_sc.units else ""
            y_line = f"Y Axis: {yax.name}{y_unit} \u00b7 {y_addr}"
            if yax.description:
                y_line += "\n" + textwrap.fill(yax.description, width=64)
            tbl_parts.append(y_line)
        return "\n".join(tbl_parts)

    def _refresh_static_meta(
        self,
        session: RomSession,
        tracker: RomLiveTracker,
        tbl: TableDef,
        badge: _LiveBadgeState,
    ) -> None:
        t = self._theme
        self._apply_live_sync_badge(tbl, badge, t)
        x_sc = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
        unit = self._sync_title_and_unit_meta(session, tbl)

        cap_l = f"{tbl.name} ({unit})" if unit else tbl.name
        cap_tip = ""
        pinned_sfx = ""
        if self.table_canvas.view_mode != "current" and session.has_compare:
            cmp_st = compare_table_status(session, tbl.id)
            if cmp_st.available and cmp_st.via_base_fallback:
                pinned_sfx = f" {COMPARE_FALLBACK_SYMBOL}"
                cap_l = f"{cap_l}{pinned_sfx}"
                base_name = cmp_st.compare_table_name or cmp_st.compare_table_id or "Stock base"
                cap_tip = f"{tbl.name} \u00b7 Comparing against Stock base table ({base_name})"
        x_name = tbl.x_axis.name if tbl.x_axis else ""
        if x_sc is not None and x_sc.units:
            x_name = f"{x_name} ({x_sc.units})"
        self._cap_left.set_pinned_suffix(pinned_sfx)
        self._cap_left.setText(cap_l)
        self._cap_left.setToolTip(cap_tip or cap_l)
        self._cap_right.setText(x_name)
        self._cap_right.setToolTip(x_name)

        self._table_help_text = self._build_table_help_text(session, tbl, unit)
        self._title_help_btn.setToolTip("")
        self._title_help_btn.setAccessibleDescription(self._table_help_text)
        self._title_help_btn.show()

        self._apply_mirror_badge(session, tbl, t)
        self._refresh_axis_help(session, tracker, tbl)
        self._sync_table_canvas_size()
        self._sync_compare_controls(session, tbl)

        if badge.mod_n > 0:
            self.dirty_label.setText(f"*{badge.mod_n}")
            self.dirty_label.show()
        else:
            self.dirty_label.hide()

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
        if (
            st.fx is not None
            and st.fy is not None
            and math.isfinite(st.fx)
            and math.isfinite(st.fy)
        ):
            with contextlib.suppress(IndexError, ValueError):
                cur_mat = session.read_table_matrix_cached(tbl.id)
                recalc_out = interpolate_map_output(cur_mat, st.fy, st.fx)
                if recalc_out is not None and math.isfinite(recalc_out):
                    live_out = recalc_out
        x_base = tbl.x_axis.scaling if tbl.x_axis is not None else None
        x_act = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
        disp_x, _xu = convert_axis_live_value(st.x_val, x_base, x_act)
        if st.y_val is not None and math.isfinite(st.y_val):
            y_base = tbl.y_axis.scaling if tbl.y_axis is not None else None
            y_act = session.active_axis_scaling(tbl.id, "y") if tbl.y_axis is not None else None
            disp_y, _yu = convert_axis_live_value(st.y_val, y_base, y_act)
            yv = f" / {disp_y:.1f}"
        else:
            yv = ""
        out_txt = session.active_scaling(tbl.id).format_value(live_out)
        return f"{disp_x:.0f}{yv} -> {out_txt}"

    def _update_meta(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            self._clear_stale_meta()
            self._sync_table_canvas_size()
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            self._clear_stale_meta()
            self._sync_table_canvas_size()
            return
        tracker = self._get_tracker()
        vm = self.table_canvas.view_mode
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
            vm,
            session.has_compare,
            session.compare_label,
            self.spec.title,
            badge,
        )
        if sig != self._last_meta_sig:
            self._last_meta_sig = sig
            self._refresh_static_meta(session, tracker, tbl, badge)

        live_txt = self._compute_live_readout_text(session, tracker, tbl)
        if live_txt != self._last_live_txt:
            self._last_live_txt = live_txt
            self.live_readout.setText(live_txt)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._apply_common_toolbar_styles(theme)
        self._caption_wrap.setStyleSheet(
            f"QWidget#RomCaptionWrap {{ background-color: {theme.bg}; "
            f"border-bottom: 1px solid {theme.thin}; }}"
        )
        fs10 = scaled_px(10)
        cap_style = (
            f"color: {theme.soft}; font-family: {MONO_CSS}; "
            f"font-size: {fs10}px; border: none; background: transparent;"
        )
        self._cap_left.setStyleSheet(cap_style)
        self._cap_right.setStyleSheet(cap_style)
        self.dirty_label.setStyleSheet(
            f"color: {theme.amber}; font-family: {MONO_CSS}; font-size: {fs10}px; font-weight: 700;"
        )
        btn_s = scaled_px(16)
        self._x_help_btn.setFixedSize(btn_s, btn_s)
        self._x_help_btn.setStyleSheet("")
        self._style_cam_overlay()
        self.table_canvas.set_theme(theme)
        self.surface_canvas.set_theme(theme)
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

        live_sig: tuple[float | None, float | None, int] | None = None
        if session is not None and self._table_id:
            tracker = self._get_tracker()
            if tracker.session is session:
                with contextlib.suppress(KeyError):
                    st = tracker.state_for(self._table_id)
                    if st.x_val is not None or st.y_val is not None:
                        live_sig = (
                            round(st.x_val, 2) if st.x_val is not None else None,
                            round(st.y_val, 2) if st.y_val is not None else None,
                            len(st.trail),
                        )
        sig: tuple[object, ...] = (static_sig, live_sig)
        if sig == self._last_render_sig:
            return
        self._last_render_sig = sig
        if self.stack.currentIndex() == 0:
            self.table_canvas.update()
        else:
            self.surface_canvas.update()


__all__ = ["Rom3DWidgetCard", "_Rom3DSurfaceCanvas"]
