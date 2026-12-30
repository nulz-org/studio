"""ROM Parameters widget card with group scoping, inline help, math input, and O(1) sync."""

from __future__ import annotations

import contextlib
import math
import weakref
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, QTimer
from PySide6.QtWidgets import QLineEdit, QMenu, QWidget

from nulz.qt_ui.rom import card_params_bitwise as _bw
from nulz.qt_ui.rom import card_params_compare as _cmp
from nulz.qt_ui.rom.card_params_rows import (
    _ParamRowEventFilter,
    _ParamRowRef,
    _RomParamsCardBase,
    _ScalarParamEdit,
)
from nulz.qt_ui.rom.compare_ui import open_view_mode_popup, populate_compare_view_menu
from nulz.qt_ui.rom.dialogs import RomDiffSummaryDialog, TablePropertiesDialog
from nulz.qt_ui.rom.ui_helpers import populate_params_placeholder, push_window_toast
from nulz.qt_ui.theme import MONO_CSS, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.rom.ops_compare import compute_compare_counts

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.qt_ui.grid import WidgetRenderContext
    from nulz.rom.defs import ScalingDef, TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.live_tuning import LiveTuningManagerProtocol
    from nulz.rom.ops import TableViewMode
    from nulz.rom.ops_compare import ParamCompareInfo
    from nulz.workspace import WidgetSpec


class RomParamsWidgetCard(_RomParamsCardBase):
    """Collapsible property grid with dense rows, inline (?) help, and math input."""

    def __init__(  # noqa: PLR0913
        self,
        spec: WidgetSpec,
        *,
        get_session: Callable[[], RomSession | None],
        on_rom_edited: Callable[[], None],
        on_view_mode_changed: Callable[[TableViewMode], None] | None = None,
        get_live_tuning: Callable[[], LiveTuningManagerProtocol | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(
            spec,
            get_session=get_session,
            on_rom_edited=on_rom_edited,
            on_view_mode_changed=on_view_mode_changed,
            get_live_tuning=get_live_tuning,
            parent=parent,
        )
        self._filter_state = _bw.ParamFilterState()
        self._pending_edited_text: str | None = None
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(_bw.SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._apply_search_filter)
        self.search_input.textEdited.connect(self._on_search_text_edited)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.search_input.returnPressed.connect(self._flush_search_filter)
        self.mod_only_btn.toggled.connect(lambda c: self._on_mod_toggled(checked=c))
        self.cmp_diff_only_btn.toggled.connect(lambda c: self._on_cmp_diff_toggled(checked=c))
        self.view_mode_btn.clicked.connect(self._open_view_mode_popup)
        set_ui_ids(
            (
                (self.search_input, "romparams.search"),
                (self.mod_only_btn, "romparams.mod_only_btn"),
                (self.cmp_diff_only_btn, "romparams.cmp_diff_only_btn"),
                (self.view_mode_btn, "romparams.view_mode_btn"),
                (self.inspector_label, "romparams.inspector"),
            )
        )
        self.cmp_diff_only_btn.setStyleSheet(
            _cmp.filter_toggle_btn_style(self._theme, checked=False, accent=self._theme.cyan)
        )
        self.rebuild_list()

    def _sync_compare_bar(self, session: RomSession | None) -> None:
        _cmp.sync_compare_bar_controls(
            self.cmp_diff_only_btn, self.view_mode_btn, session, self._view_mode, self._theme
        )

    def _matches_built_session(self, session: RomSession | None) -> bool:
        if session is None:
            return self._last_session_ref is None and self._last_definition is None
        return (
            self._last_session_ref is not None
            and self._last_session_ref() is session
            and self._last_definition is session.definition
        )

    def stage_view_mode(self, mode: TableViewMode) -> None:
        """Stage view mode without walking stale rows before a full session rebuild."""
        self._view_mode = mode

    def refresh_from_session(self, *, view_mode: TableViewMode | None = None) -> None:
        """Apply optional view mode and rebuild parameter rows for the active ROM session."""
        if view_mode is not None:
            self._view_mode = view_mode
        self.rebuild_list()

    def set_view_mode(self, mode: TableViewMode) -> None:
        changed = mode != self._view_mode
        self._view_mode = mode
        session = self._get_session()
        self._sync_compare_bar(session)
        if not self._matches_built_session(session):
            self.rebuild_list()
            return
        if not changed:
            return
        if self._filter_state.built_row_refs:
            self.sync_values_in_place()
        else:
            self.rebuild_list()

    def _request_view_mode(self, mode: TableViewMode) -> None:
        if self._on_view_mode_changed is not None:
            self._on_view_mode_changed(mode)
        else:
            self.set_view_mode(mode)

    def _open_view_mode_popup(self) -> None:
        open_view_mode_popup(
            self.view_mode_btn,
            self._view_mode,
            self._request_view_mode,
            allow_compare_modes=_cmp.allow_compare_modes(self._get_session()),
        )

    def update_spec(self, spec: WidgetSpec) -> None:
        super().update_spec(spec)
        new_cat = str(spec.options.get("category", "")).strip()
        if new_cat != self._category_filter:
            self._category_filter = new_cat
            self.rebuild_list()

    def _focus_visible_control(self, table_id: str) -> None:
        for tid, default_ctrl in self._param_controls:
            if tid == table_id:
                ctrl = _bw.resolve_visible_control(tid, default_ctrl, self._row_refs)
                if ctrl is None:
                    break
                ctrl.setFocus()
                if isinstance(ctrl, QLineEdit):
                    ctrl.selectAll()
                self._scroll_area.ensureWidgetVisible(ctrl)
                break

    def focus_parameter(self, table_id: str) -> None:
        self._active_tid = table_id
        session = self._get_session()
        if session is not None:
            tbl = session.definition.table_by_id(table_id)
            if tbl is not None:
                if tbl.category in self._collapsed:
                    self._collapsed.discard(tbl.category)
                    self.rebuild_list()
                self._set_inspector(tbl)
        self._focus_visible_control(table_id)
        self._update_active_row_styles()

    def extra_menu_actions(self, menu: QMenu) -> None:
        session = self._get_session()
        mod_act = menu.addAction("Modified Only")
        mod_act.setCheckable(True)
        mod_act.setChecked(self.mod_only_btn.isChecked())
        mod_act.triggered.connect(lambda c=False: self.mod_only_btn.setChecked(bool(c)))

        cmp_menu = menu.addMenu("Compare View")
        populate_compare_view_menu(
            cmp_menu,
            self._view_mode,
            self._request_view_mode,
            allow_compare_modes=_cmp.allow_compare_modes(session),
        )

        if self._category_filter:
            all_act = menu.addAction("Show All ROM Parameters", self._clear_category_filter)
            all_act.setEnabled(session is not None)

        diff_act = menu.addAction("ROM Diff Summary...", self._open_diff_summary)
        diff_act.setEnabled(session is not None)
        if session is not None and self._active_tid is not None and self._active_tid:
            menu.addAction("Active Parameter Properties & Raw Hex...", self._open_active_properties)
            _cmp.populate_param_unit_menu(
                menu, session, self._active_tid, self._select_param_scaling
            )
        rev_act = menu.addAction("Revert Visible Parameters to Stock", self._revert_all_params)
        rev_act.setEnabled(session is not None and self._view_mode == "current")

    def _clear_category_filter(self) -> None:
        self._category_filter = ""
        opts = dict(self.spec.options)
        opts.pop("category", None)
        self.options_updated.emit(self.spec.id, opts)
        self.rebuild_list()

    def _open_active_properties(self) -> None:
        session = self._get_session()
        if session is None or self._active_tid is None or not self._active_tid:
            return
        try:
            dlg = TablePropertiesDialog(session, self._active_tid, parent=self)
        except (KeyError, IndexError, ValueError):
            return
        dlg.exec()

    def _select_param_scaling(self, table_id: str, selector: int | str) -> None:
        session = self._get_session()
        if session is None:
            return
        try:
            session.set_table_scaling(table_id, selector)
        except (KeyError, IndexError, ValueError):
            return
        self._on_rom_edited()
        self.sync_values_in_place(only_table_id=table_id)
        with contextlib.suppress(KeyError):
            self._set_inspector(session.table(table_id))

    def _open_diff_summary(self) -> None:
        session = self._get_session()
        if session is None:
            return
        rom_plugin = getattr(self.window(), "rom_plugin", None)
        open_fn = getattr(rom_plugin, "open_table_widget", None)
        copy_fn = getattr(rom_plugin, "copy_table_from_compare", None)
        dlg = RomDiffSummaryDialog(
            session,
            on_changed=self._on_rom_edited,
            on_jump=open_fn if callable(open_fn) else None,
            on_copy_from_compare=copy_fn if callable(copy_fn) else None,
            parent=self,
        )
        dlg.exec()
        self.sync_values_in_place()

    def _matches_category(self, category: str) -> bool:
        if not self._category_filter:
            return True
        cat = category.strip()
        return cat == self._category_filter or cat.startswith(f"{self._category_filter} / ")

    def _revert_all_params(self) -> None:
        if self._view_mode != "current":
            push_window_toast(self, "Switch to Current view to edit cells")
            return
        session = self._get_session()
        if session is None:
            return
        param_ids = [
            tbl.id
            for tbl in session.definition.tables
            if tbl.is_param
            and self._matches_category(tbl.category)
            and session.is_table_modified(tbl.id)
        ]
        if _bw.confirm_and_revert_params(self, session, param_ids):
            self._on_rom_edited()
            self.rebuild_list()

    def _on_cmp_diff_toggled(self, *, checked: bool) -> None:
        self.cmp_diff_only_btn.setStyleSheet(
            _cmp.filter_toggle_btn_style(self._theme, checked=checked, accent=self._theme.cyan)
        )
        self.rebuild_list()

    def _on_mod_toggled(self, *, checked: bool) -> None:
        self.mod_only_btn.setStyleSheet(
            _cmp.filter_toggle_btn_style(self._theme, checked=checked, accent=self._theme.amber)
        )
        self.rebuild_list()

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._search_wrap.setStyleSheet(
            f"QWidget#ParamSearchWrap {{ background-color: {theme.surface}; "
            f"border-bottom: 1px solid {theme.thin}; }}"
        )
        self.inspector_label.setStyleSheet(
            f"color: {theme.muted}; background-color: {theme.panel_head}; "
            f"border-top: 1px solid {theme.thin}; padding: 4px 8px; "
            f"font-family: {MONO_CSS}; font-size: {scaled_px(10)}px;"
        )
        self.cmp_diff_only_btn.setStyleSheet(
            _cmp.filter_toggle_btn_style(
                theme, checked=self.cmp_diff_only_btn.isChecked(), accent=theme.cyan
            )
        )
        self._on_mod_toggled(checked=self.mod_only_btn.isChecked())

    def _toggle_section(self, category: str) -> None:
        self._collapsed.symmetric_difference_update((category,))
        self.rebuild_list()

    def _on_search_text_edited(self, text: str) -> None:
        if text.strip().lower() == self._filter_state.applied_query:
            self._pending_edited_text = None
            self._search_timer.stop()
            return
        self._pending_edited_text = text
        self._search_timer.start()

    def _on_search_text_changed(self, text: str) -> None:
        if self._pending_edited_text == text:
            self._pending_edited_text = None
            return
        self._pending_edited_text = None
        self._flush_search_filter()

    def _flush_search_filter(self) -> None:
        self._search_timer.stop()
        self._apply_search_filter()

    def _apply_search_filter(self) -> None:
        query = self.search_input.text().strip().lower()
        if query == self._filter_state.applied_query:
            return
        session = self._get_session()
        mod_only = self.mod_only_btn.isChecked()
        cmp_only = bool(
            session is not None and session.has_compare and self.cmp_diff_only_btn.isChecked()
        )
        if (
            session is not None
            and self._matches_built_session(session)
            and self._filter_state.can_filter_in_place(query, mod_only=mod_only, cmp_only=cmp_only)
        ):
            self._filter_rows_in_place(session, query)
            return
        self.rebuild_list()

    def _update_active_row_styles(self) -> None:
        _bw.update_active_row_styles(
            self._row_frames, self._filter_state, self._active_tid, self._theme
        )

    def _filter_rows_in_place(self, session: RomSession, query: str) -> None:
        if (
            session.revision != self._last_revision
            or _cmp.compare_session_signature(session, self._view_mode) != self._last_compare_sig
        ):
            self.sync_values_in_place()
        visible_refs, first_tbl = _bw.apply_in_place_param_filter(
            session,
            query=query,
            view_mode=self._view_mode,
            theme=self._theme,
            container=self._container,
            container_layout=self._container_layout,
            row_frames=self._row_frames,
            filter_state=self._filter_state,
            resolve_compare=_cmp.resolve_param_compare_info,
            resolve_bitwise_states=_cmp.resolve_bitwise_display_states,
        )
        self._row_refs = visible_refs
        self._filter_state.applied_query = query
        if first_tbl is not None:
            chosen = (
                visible_refs[self._active_tid]["tbl"]
                if self._active_tid is not None and self._active_tid in visible_refs
                else first_tbl
            )
            self._set_inspector(chosen, preserve_bit=True)
        else:
            self._clear_inspector()
            self._update_active_row_styles()
        if isinstance(self._container, _bw.ParamsScrollContainer):
            self._container.invalidate_height_hint()
        self._scroll_area.verticalScrollBar().setValue(0)

    def rebuild_list(self) -> None:
        self._search_timer.stop()
        if self._rebuilding:
            return
        self._rebuilding = True
        try:
            self._rebuild_list_impl()
        finally:
            self._rebuilding = False

    def _detach_old_container(self) -> None:
        # Block signals on old editors before hiding/detaching so focus loss
        # never commits stale text from a previous ROM into a newly opened ROM.
        _bw.block_row_signals(self._filter_state.built_row_refs.values() or self._row_refs.values())
        old = self._scroll_area.takeWidget()
        old.hide()
        old.setParent(None)
        old.deleteLater()
        self._container, self._container_layout = _bw.create_params_container(
            self._scroll_area, self._theme
        )
        self._param_controls = []
        self._row_frames = {}
        self._row_refs = {}
        self._filter_state.reset_built()

    def _add_section_header(
        self, category: str, table_ids: tuple[str, ...], *, is_collapsed: bool
    ) -> None:
        entry = _bw.build_section_header(
            self._container,
            category,
            self._theme,
            is_collapsed=is_collapsed,
            table_ids=table_ids,
            on_toggle=self._toggle_section,
        )
        self._filter_state.built_sections.append(entry)
        self._container_layout.addWidget(entry.header_frame)

    def _collect_grouped_params(
        self,
        session: RomSession,
        mod_counts: dict[str, int],
        cmp_counts: dict[str, int] | None,
    ) -> dict[str, list[TableDef]]:
        query = self.search_input.text().strip().lower()
        mod_only = self.mod_only_btn.isChecked()
        grouped = _bw.collect_grouped_params(
            session,
            matches_category=self._matches_category,
            query=query,
            mod_only=mod_only,
            mod_counts=mod_counts,
            cmp_counts=cmp_counts,
        )
        same_defaults_session = (
            self._defaults_collapsed_session_ref is not None
            and self._defaults_collapsed_session_ref() is session
        )
        if not same_defaults_session and not (
            query or mod_only or cmp_counts is not None or self._category_filter
        ):
            self._defaults_collapsed_session_ref = weakref.ref(session)
            for cat in grouped:
                if "dtc" in cat.lower() or "diagnostic" in cat.lower():
                    self._collapsed.add(cat)
        return grouped

    def _apply_pending_focus(self) -> None:
        if self._pending_focus_tid is None or not self._pending_focus_tid:
            return
        target_tid = self._pending_focus_tid
        self._pending_focus_tid = None
        self._focus_visible_control(target_tid)

    def _rebuild_list_impl(self) -> None:
        self._detach_old_container()
        session = self._get_session()
        if session is None:
            self._sync_compare_bar(None)
            populate_params_placeholder(self._container, self._container_layout, self._scroll_area)
            self._clear_inspector()
            self._last_session_ref = None
            self._last_definition = None
            self._last_revision = -1
            self._last_compare_sig = _cmp.compare_session_signature(None, self._view_mode)
            self._filter_state.applied_query = self.search_input.text().strip().lower()
            return

        same_session = self._matches_built_session(session)
        self._last_session_ref = weakref.ref(session)
        self._last_definition = session.definition
        self._last_revision = session.revision
        self._last_compare_sig = _cmp.compare_session_signature(session, self._view_mode)
        mod_counts = session.modified_table_counts()
        self._sync_compare_bar(session)
        query = self.search_input.text().strip().lower()
        mod_only = self.mod_only_btn.isChecked()
        cmp_only = self.cmp_diff_only_btn.isChecked() and session.has_compare
        cmp_counts = compute_compare_counts(session) if cmp_only else None
        grouped = self._collect_grouped_params(session, mod_counts, cmp_counts)
        if not grouped and not any(
            tbl.is_param and self._matches_category(tbl.category)
            for tbl in session.definition.tables
        ):
            populate_params_placeholder(
                self._container,
                self._container_layout,
                self._scroll_area,
                message="Table not in loaded ROM",
            )
            self._clear_inspector()
            self._filter_state.mark_built(
                query=query, mod_only=mod_only, cmp_only=cmp_only, has_unbuilt_collapsed=False
            )
            return

        live_ctx = self._live_badge_context(session)
        first_tbl: TableDef | None = None
        any_collapsed = False
        for category, tables in grouped.items():
            if first_tbl is None and tables:
                first_tbl = tables[0]
            is_collapsed = (category in self._collapsed) and not (query or mod_only or cmp_only)
            any_collapsed = any_collapsed or is_collapsed
            self._add_section_header(
                category, tuple(tbl.id for tbl in tables), is_collapsed=is_collapsed
            )
            if not is_collapsed:
                for tbl in tables:
                    self._add_param_row(tbl, live_ctx, is_modified=mod_counts.get(tbl.id, 0) > 0)

        self._filter_state.record_built_rows(self._row_refs)
        self._filter_state.mark_built(
            query=query,
            mod_only=mod_only,
            cmp_only=cmp_only,
            has_unbuilt_collapsed=any_collapsed,
        )
        if first_tbl is not None:
            chosen = next(
                (tb for tlist in grouped.values() for tb in tlist if tb.id == self._active_tid),
                first_tbl,
            )
            self._set_inspector(chosen, preserve_bit=same_session)
        else:
            self._clear_inspector()
        self._container_layout.addStretch(1)
        self._scroll_area.setWidget(self._container)
        self._update_active_row_styles()
        self._apply_pending_focus()

    def refresh_live_state(self) -> None:
        session = self._get_session()
        built = self._filter_state.built_row_refs
        if session is None or not built:
            return
        if not self._matches_built_session(session):
            self.rebuild_list()
            return
        live_ctx = self._live_badge_context(session)
        for ref in built.values():
            badge = ref.get("live_badge")
            tbl = ref.get("tbl")
            if badge is not None and tbl is not None:
                self._apply_live_badge(badge, tbl, live_ctx)

    def _resolve_sync_targets(self, only_table_id: str | None) -> list[tuple[str, _ParamRowRef]]:
        return _bw.resolve_sync_targets(
            self._filter_state.built_row_refs, only_table_id, _cmp.table_byte_ranges
        )

    def _sync_row_value(
        self,
        session: RomSession,
        tid: str,
        ref: _ParamRowRef,
        cmp_info: ParamCompareInfo | None,
    ) -> None:
        kind = ref.get("kind")
        if kind == "scalar":
            _cmp.sync_scalar_row_widgets(
                session,
                tid,
                ref,
                cmp_info,
                view_mode=self._view_mode,
                theme=self._theme,
                help_text=self._param_help_text(ref["tbl"]),
                style_fn=self._scalar_edit_style,
            )
            return
        cmp_only = cmp_info if session.has_compare else None
        if kind is not None:
            _cmp.apply_cmp_badge(
                ref["cmp_badge"],
                _cmp.resolve_non_scalar_badge(
                    kind,
                    self._view_mode,
                    cmp_only,
                    self._theme,
                    is_patch_only=ref["tbl"].feature_id is not None,
                ),
            )
        if kind == "bitwise":
            _cmp.sync_bitwise_row(
                session,
                tid,
                ref=ref,
                view_mode=self._view_mode,
                cmp_info=cmp_info,
                theme=self._theme,
                query=self._filter_state.applied_query,
            )
        elif kind in ("switch_seg", "switch_combo"):
            editable = self._view_mode == "current"
            disp_name, unk_lbl = _cmp.resolve_switch_display_state(
                session, tid, self._view_mode, cmp_info
            )
            if kind == "switch_seg":
                for sname, is_on, btn in ref.get("buttons", ()):
                    active = disp_name is not None and sname.casefold() == disp_name.casefold()
                    btn.setStyleSheet(self._switch_btn_style(active=active, is_on=is_on))
                    btn.setEnabled(editable)
            else:
                _cmp.apply_switch_combo_state(
                    ref["combo"], state_name=disp_name, unknown_label=unk_lbl, enabled=editable
                )
        elif kind == "raw_hex":
            ref["raw_lbl"].setText(
                _cmp.resolve_raw_hex_display(session, tid, self._view_mode, cmp_info)
            )

    def sync_values_in_place(self, *, only_table_id: str | None = None) -> None:
        """Update parameter values and modified/compare badges without rebuilding widgets."""
        session = self._get_session()
        if (
            session is None
            or not self._matches_built_session(session)
            or self.mod_only_btn.isChecked()
            or self.cmp_diff_only_btn.isChecked()
            or not self._filter_state.built_row_refs
        ):
            self.rebuild_list()
            return
        self._last_revision = session.revision
        self._last_compare_sig = _cmp.compare_session_signature(session, self._view_mode)
        mod_counts = session.modified_table_counts()
        self._sync_compare_bar(session)
        live_ctx = self._live_badge_context(session)
        for tid, ref in self._resolve_sync_targets(only_table_id):
            tbl = ref["tbl"]
            is_mod = mod_counts.get(tid, 0) > 0
            cmp_info = _cmp.resolve_param_compare_info(session, tid, self._view_mode)
            is_cmp_diff = bool(session.has_compare and cmp_info is not None and cmp_info.differs)
            if is_mod != ref["modified"] or is_cmp_diff != ref.get("cmp_differs", False):
                ref["modified"] = is_mod
                ref["cmp_differs"] = is_cmp_diff
                ref["name_lbl"].setStyleSheet(
                    self._name_lbl_style(is_modified=is_mod, is_cmp_diff=is_cmp_diff)
                )
            ref["rev_btn"].setVisible(is_mod and self._view_mode == "current")
            badge = ref.get("live_badge")
            if badge is not None:
                self._apply_live_badge(badge, tbl, live_ctx, is_modified=is_mod)
            with contextlib.suppress(KeyError, ValueError, IndexError):
                self._sync_row_value(session, tid, ref, cmp_info)
        if self._active_tid is not None and self._active_tid in self._row_refs:
            self._set_inspector(self._row_refs[self._active_tid]["tbl"], preserve_bit=True)

    def _jump_focus(self, current_idx: int, delta: int) -> None:
        ctrl = _bw.resolve_next_visible_control(
            self._param_controls, self._row_refs, current_idx, delta
        )
        if ctrl is None:
            return
        ctrl.setFocus()
        if isinstance(ctrl, QLineEdit):
            ctrl.selectAll()
        self._scroll_area.ensureWidgetVisible(ctrl)

    def _reset_scalar_text(
        self, table_id: str, edit: QLineEdit, scaling: ScalingDef | None = None
    ) -> None:
        if self._view_mode != "current":
            return
        session = self._get_session()
        if session is None:
            return
        try:
            eff_scaling = scaling if scaling is not None else session.active_scaling(table_id)
            val = session.read_cell(table_id, 0, 0)
        except (KeyError, ValueError, IndexError):
            return
        with QSignalBlocker(edit):
            edit.setText(eff_scaling.format_value(val))

    def _step_scalar(self, table_id: str, tbl: TableDef, direction: int, *, coarse: bool) -> None:
        session = self._get_session()
        if self._view_mode != "current" or session is None:
            return
        try:
            scaling = session.active_scaling(table_id)
            if not scaling.is_writable:
                return
            step = scaling.coarse_step() if coarse else scaling.fine_step()
            cur = session.read_cell(table_id, 0, 0)
        except (KeyError, ValueError, IndexError):
            return
        nxt = cur + direction * step
        if not (math.isfinite(cur) and math.isfinite(nxt)):
            return
        try:
            changed = session.write_table_cells(table_id, {(0, 0): nxt}, label="Step parameter")
        except (KeyError, ValueError, ZeroDivisionError, IndexError):
            return
        if changed:
            self._set_inspector(tbl)
            self._on_rom_edited()
            self.sync_values_in_place(only_table_id=table_id)

    def _revert_single_param(self, table_id: str) -> None:
        if self._view_mode != "current":
            push_window_toast(self, "Switch to Current view to edit cells")
            return
        session = self._get_session()
        if session is None:
            return
        try:
            reverted = session.revert_table(table_id)
        except (KeyError, ValueError, IndexError):
            return
        if reverted:
            try:
                name = session.table(table_id).name
            except KeyError:
                name = table_id
            push_window_toast(self, f"Reverted {name} to stock (Ctrl+Z to undo)")
            self._on_rom_edited()
            self.sync_values_in_place(only_table_id=table_id)

    def _commit_switch(self, table_id: str, state_name: str | None) -> None:
        if self._rebuilding or self._view_mode != "current":
            return
        session = self._get_session()
        if session is None or state_name is None or not state_name:
            return
        try:
            changed = session.write_switch_state(table_id, state_name)
        except (KeyError, ValueError, IndexError):
            self.sync_values_in_place(only_table_id=table_id)
            return
        if changed:
            self._on_rom_edited()
        self.sync_values_in_place(only_table_id=table_id)

    def _commit_bit(self, table_id: str, bit_name: str, *, enabled: bool) -> None:
        if self._rebuilding or self._view_mode != "current":
            return
        session = self._get_session()
        if session is None:
            return
        try:
            changed = session.write_bitwise_bit(table_id, bit_name, enabled)
        except (KeyError, ValueError, IndexError):
            self.sync_values_in_place(only_table_id=table_id)
            return
        if changed:
            self._on_rom_edited()
        self.sync_values_in_place(only_table_id=table_id)

    def _commit_scalar(
        self, table_id: str, edit: QLineEdit, scaling: ScalingDef | None = None
    ) -> None:
        if self._rebuilding or self._view_mode != "current":
            return
        session = self._get_session()
        if session is None:
            return
        try:
            eff_scaling = scaling if scaling is not None else session.active_scaling(table_id)
            cur_val = session.read_cell(table_id, 0, 0)
        except (KeyError, ValueError, IndexError):
            return
        expr = edit.text().strip()
        if not eff_scaling.is_writable or not expr:
            self._reset_scalar_text(table_id, edit, eff_scaling)
            return
        if expr == eff_scaling.format_value(cur_val):
            return
        try:
            changed = _cmp.apply_scalar_expression(session, table_id, eff_scaling, expr)
        except (KeyError, ValueError, ZeroDivisionError, IndexError, OverflowError):
            self._reset_scalar_text(table_id, edit, eff_scaling)
            return
        if changed > 0:
            self._on_rom_edited()
            self.sync_values_in_place(only_table_id=table_id)
        else:
            self._reset_scalar_text(table_id, edit, eff_scaling)

    def refresh(self, ctx: WidgetRenderContext) -> None:
        super().refresh(ctx)
        self.render_tick(ctx)

    def render_tick(self, ctx: WidgetRenderContext) -> None:
        del ctx
        session = self._get_session()
        cur_rev = session.revision if session is not None else -1
        cur_cmp_sig = _cmp.compare_session_signature(session, self._view_mode)
        if not self._matches_built_session(session):
            self.rebuild_list()
        elif cur_rev != self._last_revision or cur_cmp_sig != self._last_compare_sig:
            self.sync_values_in_place()


__all__ = ["RomParamsWidgetCard", "_ParamRowEventFilter", "_ScalarParamEdit"]
