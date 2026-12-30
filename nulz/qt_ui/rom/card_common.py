"""Shared base class and helper logic for 2D and 3D ROM table calibration cards."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QWidget,
)

from nulz.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from nulz.qt_ui.rom.compare_ui import (
    format_compare_pill,
    open_view_mode_popup,
    parse_view_mode,
    session_allows_compare_view,
    session_has_stock_diff,
    sync_view_mode_button,
)
from nulz.qt_ui.rom.dialogs import (
    AxisSetupDialog,
    PclinkMathDialog,
    TablePropertiesDialog,
)
from nulz.qt_ui.rom.help_popover import show_help_popover
from nulz.qt_ui.rom.table_canvas import _RomTableCanvas, live_badge_presentation
from nulz.qt_ui.rom.ui_helpers import (
    is_live_tuning_active,
    push_window_toast,
    safe_table_live_state,
)
from nulz.qt_ui.theme import MONO_CSS, ThemeTokens, current_ui_scale, scaled_px
from nulz.qt_ui.widgets._common import controller_monotonic
from nulz.rom.live_tuning import LiveSyncState, LiveTuningManagerProtocol

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from nulz.channels import ChannelCatalog
    from nulz.rom.defs import AxisDef, TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.ops import TableViewMode
    from nulz.rom.tracker import RomLiveTracker
    from nulz.workspace import WidgetSpec

AxisKey = Literal["x", "y"]


def _is_raw_scaling_spec(expression: str, units: str, name: str) -> bool:
    return expression.strip().lower() in ("", "x") and (
        units.strip().lower() == "raw" or name.strip().lower() == "raw"
    )


@dataclass(frozen=True)
class _LiveBadgeState:
    live_active: bool
    lt_state: LiveSyncState
    mod_n: int
    lt_armed: bool


class _RomTableCardBase(WidgetCardBase):
    """Shared session/tracker/live-tuning/dialog/unit-menu logic for 2D and 3D ROM cards."""

    table_canvas: _RomTableCanvas
    _table_scroll: QScrollArea
    _toolbar_wrap: QWidget
    stack: QStackedWidget
    live_sync_badge: QLabel
    mirror_badge: QPushButton
    unit_label: QPushButton
    view_mode_btn: QPushButton
    fit_btn: QPushButton
    cmp_pill: QLabel
    dirty_label: QLabel
    live_readout: QLabel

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
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(spec, parent)
        self._get_session = get_session
        self._get_tracker = get_tracker
        self._get_catalog = get_catalog
        self._on_rom_edited = on_rom_edited
        self._on_view_mode_changed = on_view_mode_changed
        self._get_live_tuning = get_live_tuning
        self._live_active: bool = False
        self._syncing_options: bool = False
        self._table_id = str(spec.options.get("table_id", ""))
        self._fit_to_card: bool = bool(spec.options.get("fit_to_card", False))
        self._last_meta_sig: tuple[object, ...] | None = None
        self._last_static_sig: tuple[object, ...] | None = None
        self._last_render_sig: tuple[object, ...] | None = None
        self._last_render_bucket: int = -1
        self._deferred_refresh_at: float | None = None
        self._last_live_txt: str = ""
        self._table_help_text: str = ""
        self._mirror_help_text: str = ""

        self._title_help_btn = QPushButton("?", self._header)
        self._title_help_btn.setObjectName("HelpBadgeBtn")
        self._title_help_btn.setFixedSize(16, 16)
        self._title_help_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._title_help_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._title_help_btn.clicked.connect(self._show_table_help)
        self._title_help_btn.hide()
        hdr_layout = self._header.layout()
        if isinstance(hdr_layout, QHBoxLayout):
            hdr_layout.insertWidget(1, self._title_help_btn, 0, Qt.AlignmentFlag.AlignVCenter)

    def invalidate_render_cache(self) -> None:
        """Force the next render tick to repaint both metadata and canvases."""
        self._last_static_sig = None
        self._last_render_sig = None
        self._last_meta_sig = None

    def refresh_from_session(self, *, view_mode: TableViewMode | None = None) -> None:
        """Invalidate caches, clamp selection, and repaint after session changes."""
        if view_mode is not None:
            self._apply_canvas_view_mode(view_mode)
        self.invalidate_render_cache()
        self.table_canvas.invalidate_static()
        self.table_canvas.clamp_selection()
        self._update_meta()
        self._sync_table_scroll_size()
        self._update_canvases()

    def _apply_canvas_view_mode(self, mode: TableViewMode) -> None:
        raise NotImplementedError

    def _update_meta(self) -> None:
        raise NotImplementedError

    def _update_canvases(self) -> None:
        raise NotImplementedError

    def _apply_table_id(self, table_id: str) -> None:
        raise NotImplementedError

    def _sync_tb_styles(self) -> None:
        raise NotImplementedError

    def _format_title(self, spec: WidgetSpec) -> str:
        custom = (spec.title or "").strip()
        if custom:
            return custom
        tid = str(spec.options.get("table_id", ""))
        if hasattr(self, "_get_session") and tid:
            session = self._get_session()
            if session is not None:
                with contextlib.suppress(KeyError):
                    return session.table(tid).name
        return super()._format_title(spec)

    def _apply_display_options_from_spec(
        self, options: Mapping[str, object], *, initial: bool = False
    ) -> bool:
        del options, initial
        return False

    def _persist_option_changes(self, updates: Mapping[str, object]) -> None:
        if self._syncing_options or not updates:
            return
        opts = dict(self.spec.options)
        changed = False
        for key, val in updates.items():
            if key not in opts or opts[key] != val:
                opts[key] = val
                changed = True
        if changed:
            self.spec = replace(self.spec, options=opts)
            self.options_updated.emit(self.spec.id, opts)

    def _open_unit_menu(self) -> None:
        raise NotImplementedError

    def _build_common_toolbar_badges(
        self, bar: QHBoxLayout, *, include_dirty: bool = False
    ) -> None:
        self.live_sync_badge = QLabel("", self._toolbar_wrap)
        self.live_sync_badge.setObjectName("RomLiveSyncBadge")
        self.live_sync_badge.hide()
        bar.addWidget(self.live_sync_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.mirror_badge = QPushButton("", self._toolbar_wrap)
        self.mirror_badge.setObjectName("RomMirrorBadge")
        self.mirror_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mirror_badge.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.mirror_badge.clicked.connect(self._show_mirror_popover)
        self.mirror_badge.hide()
        bar.addWidget(self.mirror_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.cmp_pill = QLabel("", self._toolbar_wrap)
        self.cmp_pill.hide()
        bar.addWidget(self.cmp_pill, 0, Qt.AlignmentFlag.AlignVCenter)

        self.unit_label = QPushButton("", self._toolbar_wrap)
        self.unit_label.setObjectName("RomUnitBtn")
        self.unit_label.setFlat(True)
        self.unit_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.unit_label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.unit_label.setToolTip("Click to switch display units (Metric / Imperial / Raw)")
        self.unit_label.clicked.connect(self._open_unit_menu)
        bar.addWidget(self.unit_label)

        if include_dirty:
            self.dirty_label = QLabel("", self._toolbar_wrap)
            self.dirty_label.hide()
            bar.addWidget(self.dirty_label)

        self.live_readout = QLabel("", self._toolbar_wrap)
        bar.addWidget(self.live_readout)

    def _sync_title_and_unit_meta(self, session: RomSession, tbl: TableDef) -> str:
        unit = session.active_scaling(tbl.id).units
        self.unit_label.setText(unit or "raw")
        self.unit_label.show()
        custom_title = (self.spec.title or "").strip()
        if not custom_title:
            self._title_label.setText(tbl.name)
            self._title_label.setToolTip(tbl.name)
        else:
            self._title_label.setToolTip(custom_title)
        return unit

    def _apply_common_toolbar_styles(self, theme: ThemeTokens) -> None:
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

    def update_spec(self, spec: WidgetSpec) -> None:
        prev_options = self.spec.options
        super().update_spec(spec)
        new_tid = str(spec.options.get("table_id", ""))
        tid_changed = new_tid != self._table_id
        if tid_changed:
            self._table_id = new_tid
            self._apply_table_id(new_tid)
        new_fit = bool(spec.options.get("fit_to_card", False))
        fit_changed = new_fit != self._fit_to_card
        if fit_changed:
            self._fit_to_card = new_fit
            with QSignalBlocker(self.fit_btn):
                self.fit_btn.setChecked(new_fit)
            self._sync_tb_styles()
            self._sync_table_scroll_size()
        self._syncing_options = True
        try:
            disp_changed = self._apply_display_options_from_spec(spec.options, initial=False)
        finally:
            self._syncing_options = False
        options_changed = tid_changed or fit_changed or disp_changed or spec.options != prev_options
        if options_changed:
            self._last_meta_sig = None
            self._last_render_sig = None
        self._ensure_watched()
        self._update_meta()
        if options_changed:
            self._update_canvases()

    def stage_view_mode(self, mode: TableViewMode) -> None:
        """Update canvas view mode without repainting metadata before a full session refresh."""
        self._apply_canvas_view_mode(mode)

    def set_view_mode(self, mode: TableViewMode) -> None:
        self._apply_canvas_view_mode(mode)
        self._last_meta_sig = None
        self._update_meta()

    def _allow_compare_modes(self) -> bool:
        return session_allows_compare_view(self._get_session())

    def _request_view_mode(self, mode: TableViewMode) -> None:
        if self._on_view_mode_changed is not None:
            self._on_view_mode_changed(mode)
        else:
            self.set_view_mode(mode)

    def _on_view_mode_signal(self, raw_mode: str) -> None:
        self._request_view_mode(parse_view_mode(raw_mode))

    def _open_view_mode_menu(self) -> None:
        open_view_mode_popup(
            self.view_mode_btn,
            self.table_canvas.view_mode,
            self._request_view_mode,
            allow_compare_modes=self._allow_compare_modes(),
        )

    def _sync_compare_controls(self, session: RomSession | None, tbl: TableDef | None) -> None:
        if session is None or tbl is None:
            sync_view_mode_button(
                self.view_mode_btn,
                "current",
                has_rom=False,
                has_compare=False,
                has_mods=False,
            )
            self.cmp_pill.hide()
            self.cmp_pill.setToolTip("")
            return
        vm = self.table_canvas.view_mode
        sync_view_mode_button(
            self.view_mode_btn,
            vm,
            has_rom=True,
            has_compare=session.has_compare,
            has_mods=session_has_stock_diff(session),
        )
        if vm == "current":
            self.cmp_pill.hide()
            self.cmp_pill.setToolTip("")
            return
        pill_txt, tip, _kind = format_compare_pill(session, tbl.id, vm)
        self.cmp_pill.setText(pill_txt)
        self.cmp_pill.setToolTip(tip)
        self.cmp_pill.show()

    def _apply_cmp_pill_style(self, theme: ThemeTokens) -> None:
        fs9 = scaled_px(9)
        self.cmp_pill.setFixedHeight(scaled_px(16))
        self.cmp_pill.setStyleSheet(
            f"color: {theme.amber}; border: 1px solid {theme.amber}; border-radius: 2px; "
            f"padding: 0 4px; font-family: {MONO_CSS}; font-size: {fs9}px; font-weight: 700;"
        )

    def _show_table_help(self) -> None:
        if self._table_help_text:
            show_help_popover(self._title_help_btn, self._table_help_text, theme=self._theme)

    def _show_mirror_popover(self) -> None:
        if self._mirror_help_text:
            show_help_popover(self.mirror_badge, self._mirror_help_text, theme=self._theme)

    def _ensure_watched(self) -> None:
        session = self._get_session()
        tracker = self._get_tracker()
        if session is not None and self._table_id and tracker.session is session:
            with contextlib.suppress(KeyError):
                tracker.watch_table(self._table_id)

    def _handle_edited(self) -> None:
        self._on_rom_edited()
        self._last_meta_sig = None
        self._update_meta()
        self._update_canvases()

    def _revert_table(self) -> None:
        if self.table_canvas.view_mode != "current":
            push_window_toast(self, "Switch to Current view to edit cells")
            return
        session = self._get_session()
        if session is None or not self._table_id:
            return
        with contextlib.suppress(KeyError, ValueError, IndexError):
            if session.revert_table(self._table_id):
                self._handle_edited()

    def _reset_tracking(self) -> None:
        if self._table_id:
            self._get_tracker().reset(self._table_id, scope="all")
            self._update_canvases()

    def _active_live_manager(self) -> LiveTuningManagerProtocol | None:
        if self._get_live_tuning is None:
            return None
        mgr = self._get_live_tuning()
        if mgr is None or mgr.session is not self._get_session():
            return None
        return mgr

    def _set_live_active(self, *, active: bool) -> None:
        self._live_active = bool(active)
        self.table_canvas.set_live_tuning_active(active=self._live_active)

    def _cell_live_state(self, addr: int) -> LiveSyncState:
        if not self._live_active:
            return LiveSyncState.IDLE
        mgr = self._active_live_manager()
        if mgr is None:
            return LiveSyncState.IDLE
        return mgr.cell_state(addr)

    def _compute_live_badge_state(
        self, session: RomSession, tbl: TableDef, mod_n: int
    ) -> _LiveBadgeState:
        mgr = self._active_live_manager()
        lt_active = is_live_tuning_active(mgr, session)
        self._set_live_active(active=lt_active)
        lt_state = safe_table_live_state(mgr, session, tbl) if lt_active else LiveSyncState.IDLE
        lt_armed = bool(lt_active and mgr is not None and mgr.armed)
        return _LiveBadgeState(
            live_active=lt_active,
            lt_state=lt_state,
            mod_n=mod_n,
            lt_armed=lt_armed,
        )

    def refresh_live_state(self) -> None:
        self._last_meta_sig = None
        self._update_meta()
        self._update_canvases()

    def _apply_live_sync_badge(
        self,
        tbl: TableDef,
        badge: _LiveBadgeState,
        theme: ThemeTokens,
    ) -> None:
        if not badge.live_active:
            self.live_sync_badge.hide()
            return
        lt_lbl, lt_accent, lt_tip = live_badge_presentation(
            tbl,
            badge.lt_state,
            theme,
            is_modified=badge.mod_n > 0,
            live_armed=badge.lt_armed,
        )
        self.live_sync_badge.setText(lt_lbl)
        self.live_sync_badge.setToolTip(lt_tip)
        self.live_sync_badge.setStyleSheet(
            f"color: {lt_accent}; border: 1px solid {lt_accent}; border-radius: 3px; "
            f"background: transparent; padding: 0px 5px; font-family: {MONO_CSS}; "
            f"font-size: {scaled_px(9)}px; font-weight: 700;"
        )
        self.live_sync_badge.show()

    def _sync_table_scroll_size(self) -> None:
        if self._fit_to_card:
            self.table_canvas.setMinimumSize(0, 0)
            self.table_canvas.setMaximumSize(16777215, 16777215)
            self._table_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._table_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._table_scroll.setWidgetResizable(True)
            vp = self._table_scroll.viewport().size()
            if vp.width() > 0 and vp.height() > 0:
                self.table_canvas.resize(vp)
            self.table_canvas.updateGeometry()
            self.table_canvas.update()
            return
        self._table_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._table_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._table_scroll.setWidgetResizable(False)
        pw, ph = self.table_canvas.preferred_size()
        vp = self._table_scroll.viewport().size()
        self.table_canvas.setFixedSize(max(pw, vp.width()), max(ph, vp.height()))
        self.table_canvas.update()

    def _persist_fit_option(self, *, checked: bool) -> None:
        self._fit_to_card = bool(checked)
        self._sync_table_scroll_size()
        if self.spec.options.get("fit_to_card") != self._fit_to_card:
            self._persist_option_changes({"fit_to_card": self._fit_to_card})

    def _static_render_signature(
        self, ctx: WidgetRenderContext, session: RomSession | None
    ) -> tuple[object, ...]:
        rev = session.revision if session is not None else -1
        cmp_sess = session.compare_session if session is not None else None
        cmp_bytes_id = (
            id(session.compare_bytes)
            if (session is not None and session.compare_bytes is not None)
            else 0
        )
        return (
            id(session) if session is not None else 0,
            rev,
            id(cmp_sess) if cmp_sess is not None else 0,
            cmp_sess.revision if cmp_sess is not None else -1,
            cmp_bytes_id,
            self._get_tracker().revision,
            self.stack.currentIndex(),
            self._table_id,
            ctx.theme.name,
            round(current_ui_scale(), 2),
            ctx.controller.data_epoch,
            self.table_canvas.view_mode,
        )

    def pending_refresh_deadline(self) -> float | None:
        return self._deferred_refresh_at

    def _should_skip_render_tick(
        self, ctx: WidgetRenderContext, static_sig: tuple[object, ...]
    ) -> bool:
        player = ctx.controller.player
        replay_playing = bool(ctx.replay_active and player is not None and player.playing)
        streaming = (not ctx.replay_active) or replay_playing
        bucket = int(controller_monotonic(ctx.controller) * 10.0)
        static_changed = static_sig != self._last_static_sig
        if not static_changed and streaming and bucket == self._last_render_bucket:
            self._deferred_refresh_at = (bucket + 1) / 10.0 + 1e-4
            return True
        self._deferred_refresh_at = None
        self._last_static_sig = static_sig
        self._last_render_bucket = bucket
        return False

    def _apply_mirror_badge(self, session: RomSession, tbl: TableDef, theme: ThemeTokens) -> None:
        if not tbl.has_mirrors:
            self._mirror_help_text = ""
            self.mirror_badge.hide()
            return
        mismatches = session.check_mirror_parity(table_id=tbl.id)
        label = (
            f"{tbl.copy_count}x Diverged"
            if mismatches
            else (f"{tbl.copy_count}x Sync" if tbl.mirrors else "Axis Sync")
        )
        accent = theme.amber if mismatches else theme.cyan
        self.mirror_badge.setText(label)
        self.mirror_badge.setStyleSheet(
            f"color: {accent}; border: 1px solid {accent}; border-radius: 3px; "
            f"background: transparent; padding: 0px 5px; font-family: {MONO_CSS}; "
            f"font-size: {scaled_px(10)}px; font-weight: 600;"
        )
        pop_lines = [
            f"Synchronized copies ({tbl.name})",
            *tbl.mirror_summary_lines(),
            (
                f"Status: DIVERGED ({len(mismatches)} region(s) differ). "
                "Use ROM Info & Checksums to resync."
                if mismatches
                else "Status: In sync (edits write all copies atomically)."
            ),
        ]
        self._mirror_help_text = "\n".join(pop_lines)
        self.mirror_badge.setToolTip("Click to inspect synchronized ROM addresses")
        self.mirror_badge.show()

    def open_math_dialog(self, initial_text: str = "") -> None:
        if self.table_canvas.view_mode != "current":
            push_window_toast(self, "Switch to Current view to edit cells")
            return
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            session.table(self._table_id)
        except KeyError:
            return
        self.table_canvas.clamp_selection()
        dlg = PclinkMathDialog(
            session,
            self._table_id,
            self.table_canvas.selected_cells,
            parent=self,
            initial_text=initial_text or None,
        )
        if dlg.exec() == dlg.DialogCode.Accepted and dlg.applied_count > 0:
            self._handle_edited()

    def open_axis_dialog(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            session.table(self._table_id)
            dlg = AxisSetupDialog(
                session,
                self._get_tracker(),
                self._table_id,
                self._get_catalog(),
                parent=self,
                allow_rom_edits=self.table_canvas.view_mode == "current",
            )
        except (KeyError, IndexError, ValueError):
            return
        if dlg.exec() == dlg.DialogCode.Accepted:
            self._handle_edited()

    def open_properties_dialog(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            dlg = TablePropertiesDialog(session, self._table_id, parent=self)
        except (KeyError, IndexError, ValueError):
            return
        dlg.exec()

    def _populate_axis_unit_submenu(
        self,
        menu: QMenu,
        session: RomSession,
        tbl: TableDef,
        ax_key: AxisKey,
        ax_label: str,
    ) -> None:
        ax: AxisDef | None = tbl.x_axis if ax_key == "x" else tbl.y_axis
        if ax is None or ax.kind != "rom" or ax.address is None:
            return
        ax_avail = list(ax.available_scalings)
        if len(ax_avail) <= 1 and ax.scaling.units.strip().lower() == "raw":
            return
        ax_sub = menu.addMenu(ax_label)
        cur_ax = session.active_axis_scaling(tbl.id, ax_key)
        ax_has_raw = any(_is_raw_scaling_spec(s.expression, s.units, s.name) for s in ax_avail)
        for idx, sc in enumerate(ax_avail):
            act = ax_sub.addAction(sc.units or sc.name or f"Scaling {idx + 1}")
            act.setCheckable(True)
            act.setChecked(sc == cur_ax)
            act.triggered.connect(lambda _c=False, a=ax_key, i=idx: self._select_axis_scaling(a, i))
        if not ax_has_raw:
            ra = ax_sub.addAction("Raw (unscaled)")
            ra.setCheckable(True)
            ra.setChecked(
                cur_ax.expression.strip().lower() in ("", "x")
                and cur_ax.units.strip().lower() == "raw"
            )
            ra.triggered.connect(lambda _c=False, a=ax_key: self._select_axis_scaling(a, "raw"))

    def _populate_unit_menu(self, menu: QMenu, *, include_y_axis: bool = False) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            act = menu.addAction("(No ROM loaded)")
            act.setEnabled(False)
            return
        try:
            tbl = session.table(self._table_id)
            active = session.active_scaling(tbl.id)
        except KeyError:
            return
        avail = list(tbl.available_scalings)
        has_raw = any(_is_raw_scaling_spec(s.expression, s.units, s.name) for s in avail)
        for idx, sc in enumerate(avail):
            label = sc.units or sc.name or f"Scaling {idx + 1}"
            if sc.name and sc.units and sc.name.lower() != sc.units.lower():
                label = f"{sc.units} ({sc.name})"
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(sc == active)
            act.triggered.connect(lambda _c=False, i=idx: self._select_table_scaling(i))
        if not has_raw:
            raw_act = menu.addAction("Raw (unscaled)")
            raw_act.setCheckable(True)
            raw_act.setChecked(
                active.expression.strip().lower() in ("", "x")
                and active.units.strip().lower() == "raw"
            )
            raw_act.triggered.connect(lambda _c=False: self._select_table_scaling("raw"))
        self._populate_axis_unit_submenu(menu, session, tbl, "x", "X Axis Units")
        if include_y_axis:
            self._populate_axis_unit_submenu(menu, session, tbl, "y", "Y Axis Units")

    def _select_table_scaling(self, selector: int | str) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            session.set_table_scaling(self._table_id, selector)
        except (KeyError, IndexError, ValueError):
            return
        self._handle_edited()

    def _select_axis_scaling(self, axis: AxisKey, selector: int | str) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            session.set_axis_scaling(self._table_id, axis, selector)
        except (KeyError, IndexError, ValueError):
            return
        self._handle_edited()
