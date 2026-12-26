"""ROM Parameters widget card with group scoping, inline help, math input, and O(1) sync."""

from __future__ import annotations

import contextlib
import math
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.rom.card_params_compare import (
    ScalarRowContext,
    allow_compare_modes,
    apply_cmp_badge,
    apply_scalar_expression,
    apply_switch_combo_state,
    compare_session_signature,
    filter_toggle_btn_style,
    populate_param_unit_menu,
    resolve_bitwise_display_states,
    resolve_non_scalar_badge,
    resolve_param_compare_info,
    resolve_raw_hex_display,
    resolve_scalar_presentation,
    resolve_switch_display_state,
    sync_bitwise_checkboxes,
    sync_compare_bar_controls,
    table_byte_ranges,
)
from nulz.qt_ui.rom.card_params_rows import (
    _ParamRowEventFilter,
    _ParamRowRef,
    _RomParamsCardBase,
    _ScalarParamEdit,
)
from nulz.qt_ui.rom.compare_ui import open_view_mode_popup, populate_compare_view_menu
from nulz.qt_ui.rom.dialogs import RomDiffSummaryDialog, TablePropertiesDialog
from nulz.qt_ui.rom.ui_helpers import push_window_toast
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
        self.search_input.textChanged.connect(self.rebuild_list)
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
            filter_toggle_btn_style(self._theme, checked=False, accent=self._theme.cyan)
        )
        self.rebuild_list()

    def _sync_compare_bar(self, session: RomSession | None) -> None:
        sync_compare_bar_controls(
            self.cmp_diff_only_btn,
            self.view_mode_btn,
            session,
            self._view_mode,
            self._theme,
        )

    def set_view_mode(self, mode: TableViewMode) -> None:
        changed = mode != self._view_mode
        self._view_mode = mode
        self._sync_compare_bar(self._get_session())
        if not changed:
            return
        if self._row_refs:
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
            allow_compare_modes=allow_compare_modes(self._get_session()),
        )

    def update_spec(self, spec: WidgetSpec) -> None:
        super().update_spec(spec)
        new_cat = str(spec.options.get("category", "")).strip()
        if new_cat != self._category_filter:
            self._category_filter = new_cat
            self.rebuild_list()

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
        for tid, ctrl in self._param_controls:
            if tid == table_id:
                ctrl.setFocus()
                if isinstance(ctrl, QLineEdit):
                    ctrl.selectAll()
                self._scroll_area.ensureWidgetVisible(ctrl)
                break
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
            allow_compare_modes=allow_compare_modes(session),
        )

        if self._category_filter:
            all_act = menu.addAction("Show All ROM Parameters", self._clear_category_filter)
            all_act.setEnabled(session is not None)

        diff_act = menu.addAction("ROM Diff Summary...", self._open_diff_summary)
        diff_act.setEnabled(session is not None)
        if session is not None and self._active_tid is not None and self._active_tid:
            menu.addAction(
                "Active Parameter Properties & Raw Hex...",
                self._open_active_properties,
            )
            populate_param_unit_menu(menu, session, self._active_tid, self._select_param_scaling)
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
        win = self.window()
        rom_plugin = getattr(win, "rom_plugin", None)
        open_fn = getattr(rom_plugin, "open_table_widget", None)
        on_jump: Callable[[str], None] | None = None
        if callable(open_fn):

            def _jump(tid: str) -> None:
                open_fn(tid)

            on_jump = _jump
        copy_fn = getattr(rom_plugin, "copy_table_from_compare", None)
        on_copy: Callable[[str], object] | None = None
        if callable(copy_fn):

            def _copy(tid: str) -> object:
                return copy_fn(tid)

            on_copy = _copy
        dlg = RomDiffSummaryDialog(
            session,
            on_changed=self._on_rom_edited,
            on_jump=on_jump,
            on_copy_from_compare=on_copy,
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
        if not param_ids:
            return
        ans = QMessageBox.question(
            self,
            "Revert Parameters",
            f"Revert {len(param_ids)} modified parameter(s) to stock?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        changed = False
        for tid in param_ids:
            if session.revert_table(tid):
                changed = True
        if changed:
            self._on_rom_edited()
            self.rebuild_list()

    def _on_cmp_diff_toggled(self, *, checked: bool) -> None:
        self.cmp_diff_only_btn.setStyleSheet(
            filter_toggle_btn_style(self._theme, checked=checked, accent=self._theme.cyan)
        )
        self.rebuild_list()

    def _on_mod_toggled(self, *, checked: bool) -> None:
        self.mod_only_btn.setStyleSheet(
            filter_toggle_btn_style(self._theme, checked=checked, accent=self._theme.amber)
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
            filter_toggle_btn_style(
                theme, checked=self.cmp_diff_only_btn.isChecked(), accent=theme.cyan
            )
        )
        self._on_mod_toggled(checked=self.mod_only_btn.isChecked())

    def _toggle_section(self, category: str) -> None:
        if category in self._collapsed:
            self._collapsed.remove(category)
        else:
            self._collapsed.add(category)
        self.rebuild_list()

    def rebuild_list(self) -> None:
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
        for ref in self._row_refs.values():
            ed = ref.get("edit")
            if ed is not None:
                ed.blockSignals(True)  # noqa: FBT003
                if ed.hasFocus():
                    ed.clearFocus()
            combo = ref.get("combo")
            if combo is not None:
                combo.blockSignals(True)  # noqa: FBT003
            for _bname, chk in ref.get("checks", ()):
                chk.blockSignals(True)  # noqa: FBT003
        old = self._scroll_area.takeWidget()
        old.hide()
        old.setParent(None)
        old.deleteLater()
        self._container = QWidget(self._scroll_area)
        self._container_layout = QVBoxLayout(self._container)
        self._container_layout.setContentsMargins(0, 0, 0, 0)
        self._container_layout.setSpacing(0)
        self._param_controls = []
        self._row_frames = {}
        self._row_refs = {}

    def _add_section_header(self, category: str, count: int, *, is_collapsed: bool) -> None:
        t = self._theme
        sec_wrap = QFrame(self._container)
        sec_wrap.setObjectName("ParamSecHeader")
        sec_wrap.setFixedHeight(24)
        sec_wrap.setStyleSheet(
            f"QFrame#ParamSecHeader {{ background-color: {t.panel_head}; "
            f"border-top: 1px solid {t.thin}; border-bottom: 1px solid {t.thin}; }}"
        )
        sh = QHBoxLayout(sec_wrap)
        sh.setContentsMargins(8, 0, 8, 0)
        sh.setSpacing(4)
        caret = "\u25b8" if is_collapsed else "\u25be"
        sec_btn = QPushButton(f"{caret}  {category}", sec_wrap)
        sec_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        sec_btn.setStyleSheet(
            f"text-align: left; border: none; background: transparent; padding: 0; "
            f"color: {t.text}; font-size: 11px; font-weight: 700;"
        )
        sec_btn.clicked.connect(lambda _c=False, cat=category: self._toggle_section(cat))
        sh.addWidget(sec_btn, 1)
        cnt_lbl = QLabel(str(count), sec_wrap)
        cnt_lbl.setStyleSheet(
            f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px; border: none;"
        )
        sh.addWidget(cnt_lbl)
        self._container_layout.addWidget(sec_wrap)

    def _collect_grouped_params(
        self,
        session: RomSession,
        mod_counts: dict[str, int],
        cmp_counts: dict[str, int] | None,
    ) -> dict[str, list[TableDef]]:
        query = self.search_input.text().strip().lower()
        mod_only = self.mod_only_btn.isChecked()
        cmp_only = cmp_counts is not None
        grouped: dict[str, list[TableDef]] = {}
        for tbl in session.definition.tables:
            if not tbl.is_param or not self._matches_category(tbl.category):
                continue
            if mod_only and mod_counts.get(tbl.id, 0) == 0:
                continue
            if cmp_counts is not None and cmp_counts.get(tbl.id, 0) == 0:
                continue
            if query and not tbl.matches_query(query):
                continue
            grouped.setdefault(tbl.category, []).append(tbl)
        if (
            self._defaults_collapsed_session != id(session)
            and not query
            and not mod_only
            and not cmp_only
            and not self._category_filter
        ):
            self._defaults_collapsed_session = id(session)
            for cat in grouped:
                if "dtc" in cat.lower() or "diagnostic" in cat.lower():
                    self._collapsed.add(cat)
        return grouped

    def _apply_pending_focus(self) -> None:
        if self._pending_focus_tid is None or not self._pending_focus_tid:
            return
        target_tid = self._pending_focus_tid
        self._pending_focus_tid = None
        for tid, ctrl in self._param_controls:
            if tid == target_tid:
                ctrl.setFocus()
                if isinstance(ctrl, QLineEdit):
                    ctrl.selectAll()
                self._scroll_area.ensureWidgetVisible(ctrl)
                break

    def _rebuild_list_impl(self) -> None:
        self._detach_old_container()
        session = self._get_session()
        if session is None:
            self._sync_compare_bar(None)
            lbl = QLabel("Open a ROM (.bin) to inspect parameters", self._container)
            lbl.setProperty("role", "muted")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setStyleSheet("padding: 14px;")
            self._container_layout.addWidget(lbl)
            self._container_layout.addStretch(1)
            self._scroll_area.setWidget(self._container)
            self._active_tid = None
            self.inspector_label.setText("")
            self.inspector_label.setToolTip("")
            self._last_session_id = None
            self._last_revision = -1
            self._last_compare_sig = compare_session_signature(None, self._view_mode)
            return

        self._last_session_id = id(session)
        self._last_revision = session.revision
        self._last_compare_sig = compare_session_signature(session, self._view_mode)
        mod_counts = session.modified_table_counts()
        self._sync_compare_bar(session)
        query = self.search_input.text().strip().lower()
        mod_only = self.mod_only_btn.isChecked()
        cmp_only = self.cmp_diff_only_btn.isChecked() and session.has_compare
        cmp_counts = compute_compare_counts(session) if cmp_only else None
        grouped = self._collect_grouped_params(session, mod_counts, cmp_counts)

        live_ctx = self._live_badge_context(session)
        first_tbl: TableDef | None = None
        for category, tables in grouped.items():
            if first_tbl is None and tables:
                first_tbl = tables[0]
            is_collapsed = (category in self._collapsed) and not (query or mod_only or cmp_only)
            self._add_section_header(category, len(tables), is_collapsed=is_collapsed)
            if not is_collapsed:
                for tbl in tables:
                    self._add_param_row(tbl, live_ctx, is_modified=mod_counts.get(tbl.id, 0) > 0)

        if first_tbl is not None:
            chosen = next(
                (tb for tlist in grouped.values() for tb in tlist if tb.id == self._active_tid),
                first_tbl,
            )
            self._set_inspector(chosen)
        else:
            self._active_tid = None
            self.inspector_label.setText("")
            self.inspector_label.setToolTip("")
        self._container_layout.addStretch(1)
        self._scroll_area.setWidget(self._container)
        self._update_active_row_styles()
        self._apply_pending_focus()

    def refresh_live_state(self) -> None:
        session = self._get_session()
        if session is None or not self._row_refs:
            return
        live_ctx = self._live_badge_context(session)
        for ref in self._row_refs.values():
            badge = ref.get("live_badge")
            tbl = ref.get("tbl")
            if badge is not None and tbl is not None:
                self._apply_live_badge(badge, tbl, live_ctx)

    def _resolve_sync_targets(self, only_table_id: str | None) -> list[tuple[str, _ParamRowRef]]:
        if only_table_id is None or only_table_id not in self._row_refs:
            return list(self._row_refs.items())
        edited_ranges = table_byte_ranges(self._row_refs[only_table_id]["tbl"])
        targets: list[tuple[str, _ParamRowRef]] = []
        for tid, ref in self._row_refs.items():
            if tid == only_table_id or any(
                o_start < e_end and e_start < o_end
                for o_start, o_end in table_byte_ranges(ref["tbl"])
                for e_start, e_end in edited_ranges
            ):
                targets.append((tid, ref))
        return targets

    def _sync_scalar_row(
        self,
        session: RomSession,
        tid: str,
        ref: _ParamRowRef,
        cmp_info: ParamCompareInfo | None,
    ) -> None:
        edit = ref["edit"]
        tbl = ref["tbl"]
        is_mod = ref["modified"]
        scaling = session.active_scaling(tid)
        ref["scaling"] = scaling
        help_txt = self._param_help_text(tbl)
        ref["name_lbl"].setToolTip(help_txt)
        ref["help_btn"].setToolTip(help_txt)
        cur_txt = scaling.format_value(session.read_cell(tid, 0, 0))
        pres = resolve_scalar_presentation(
            ScalarRowContext(
                cur_txt=cur_txt,
                scaling_writable=scaling.is_writable,
                is_modified=is_mod,
                has_compare=session.has_compare,
                view_mode=self._view_mode,
            ),
            cmp_info,
            self._theme,
        )
        edit.setReadOnly(pres.read_only)
        edit.setToolTip(pres.tooltip)
        unit_lbl = ref.get("unit_lbl")
        if unit_lbl is not None:
            if unit_lbl.text() != scaling.units:
                unit_lbl.setText(scaling.units)
            unit_lbl.setVisible(bool(scaling.units) and pres.show_units)
        if edit.text() != pres.display_text:
            with QSignalBlocker(edit):
                edit.setText(pres.display_text)
        edit.setStyleSheet(
            self._scalar_edit_style(is_modified=is_mod, color_override=pres.value_color)
        )
        apply_cmp_badge(ref["cmp_badge"], pres.badge)

    def _sync_switch_row(
        self,
        session: RomSession,
        tid: str,
        ref: _ParamRowRef,
        cmp_info: ParamCompareInfo | None,
    ) -> None:
        editable = self._view_mode == "current"
        disp_name, unk_lbl = resolve_switch_display_state(session, tid, self._view_mode, cmp_info)
        if ref.get("kind") == "switch_seg":
            for sname, is_on, btn in ref.get("buttons", ()):
                active = disp_name is not None and sname.casefold() == disp_name.casefold()
                btn.setStyleSheet(self._switch_btn_style(active=active, is_on=is_on))
                btn.setEnabled(editable)
        else:
            apply_switch_combo_state(
                ref["combo"], state_name=disp_name, unknown_label=unk_lbl, enabled=editable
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
            self._sync_scalar_row(session, tid, ref, cmp_info)
            return
        cmp_only = cmp_info if session.has_compare else None
        if kind is not None:
            apply_cmp_badge(
                ref["cmp_badge"],
                resolve_non_scalar_badge(kind, self._view_mode, cmp_only, self._theme),
            )
        if kind == "bitwise":
            sync_bitwise_checkboxes(
                ref.get("checks", []),
                resolve_bitwise_display_states(session, tid, self._view_mode, cmp_info),
                cmp_only,
                self._theme,
                editable=self._view_mode == "current",
                query=self.search_input.text(),
            )
        elif kind in ("switch_seg", "switch_combo"):
            self._sync_switch_row(session, tid, ref, cmp_info)
        elif kind == "raw_hex":
            ref["raw_lbl"].setText(resolve_raw_hex_display(session, tid, self._view_mode, cmp_info))

    def sync_values_in_place(self, *, only_table_id: str | None = None) -> None:
        """Update parameter values and modified/compare badges without rebuilding widgets."""
        session = self._get_session()
        if (
            session is None
            or self.mod_only_btn.isChecked()
            or self.cmp_diff_only_btn.isChecked()
            or not self._row_refs
        ):
            self.rebuild_list()
            return
        self._last_session_id = id(session)
        self._last_revision = session.revision
        self._last_compare_sig = compare_session_signature(session, self._view_mode)
        mod_counts = session.modified_table_counts()
        self._sync_compare_bar(session)
        live_ctx = self._live_badge_context(session)
        for tid, ref in self._resolve_sync_targets(only_table_id):
            tbl = ref["tbl"]
            is_mod = mod_counts.get(tid, 0) > 0
            cmp_info = resolve_param_compare_info(session, tid, self._view_mode)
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
            self._set_inspector(self._row_refs[self._active_tid]["tbl"])

    def _jump_focus(self, current_idx: int, delta: int) -> None:
        if not self._param_controls:
            return
        nxt = max(0, min(len(self._param_controls) - 1, current_idx + delta))
        _tid, ctrl = self._param_controls[nxt]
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
            changed = apply_scalar_expression(session, table_id, eff_scaling, expr)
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
        cur_id = id(session) if session is not None else None
        cur_rev = session.revision if session is not None else -1
        cur_cmp_sig = compare_session_signature(session, self._view_mode)
        if cur_id != self._last_session_id:
            self.rebuild_list()
        elif cur_rev != self._last_revision or cur_cmp_sig != self._last_compare_sig:
            self.sync_values_in_place()


__all__ = ["RomParamsWidgetCard", "_ParamRowEventFilter", "_ScalarParamEdit"]
