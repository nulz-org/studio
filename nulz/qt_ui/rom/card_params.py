"""ROM Parameters widget card with group scoping, inline help, math input, and O(1) sync."""

from __future__ import annotations

import contextlib
import math
import re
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

from nulz.qt_ui.rom.card_params_rows import (
    _ParamRowEventFilter,
    _ParamRowRef,
    _RomParamsCardBase,
    _ScalarParamEdit,
)
from nulz.qt_ui.rom.dialogs import RomDiffSummaryDialog, TablePropertiesDialog
from nulz.qt_ui.rom.ui_helpers import push_window_toast
from nulz.qt_ui.theme import MONO_CSS, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.rom.ops import apply_pclink_math

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.qt_ui.grid import WidgetRenderContext
    from nulz.rom.defs import ScalingDef, TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.live_tuning import LiveTuningManagerProtocol
    from nulz.workspace import WidgetSpec

_PCT_DIRECT_RE = re.compile(r"(?:=\s*)?-?(?:(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*%?")
_NEG_LITERAL_RE = re.compile(r"-(?:0[xX][0-9a-fA-F]+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)")


def _table_byte_ranges(tbl: TableDef) -> list[tuple[int, int]]:
    if tbl.is_multi_segment_switch:
        return [(addr, addr + max(1, seg_len)) for addr, seg_len in tbl.switch_regions]
    return [(addr, addr + max(1, tbl.byte_length)) for addr in tbl.all_addresses]


class RomParamsWidgetCard(_RomParamsCardBase):
    """Collapsible property grid with dense rows, inline (?) help, and math input."""

    def __init__(
        self,
        spec: WidgetSpec,
        *,
        get_session: Callable[[], RomSession | None],
        on_rom_edited: Callable[[], None],
        get_live_tuning: Callable[[], LiveTuningManagerProtocol | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(
            spec,
            get_session=get_session,
            on_rom_edited=on_rom_edited,
            get_live_tuning=get_live_tuning,
            parent=parent,
        )
        self.search_input.textChanged.connect(self.rebuild_list)
        self.mod_only_btn.toggled.connect(lambda c: self._on_mod_toggled(checked=c))
        set_ui_ids(
            (
                (self.search_input, "romparams.search"),
                (self.mod_only_btn, "romparams.mod_only_btn"),
                (self.inspector_label, "romparams.inspector"),
            )
        )
        self.rebuild_list()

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

    def _add_active_param_unit_menu(
        self, menu: QMenu, session: RomSession, active_tid: str
    ) -> None:
        try:
            active_tbl = session.table(active_tid)
        except KeyError:
            return
        if not active_tbl.is_1d:
            return
        units_sub = menu.addMenu("Active Parameter Units")
        active_sc = session.active_scaling(active_tbl.id)
        avail = list(active_tbl.available_scalings)
        has_raw = any(
            s.expression.strip().lower() in ("", "x")
            and (s.units.strip().lower() == "raw" or s.name.strip().lower() == "raw")
            for s in avail
        )
        for idx, sc in enumerate(avail):
            act = units_sub.addAction(sc.units or sc.name or f"Scaling {idx + 1}")
            act.setCheckable(True)
            act.setChecked(sc == active_sc)
            act.triggered.connect(
                lambda _c=False, tid=active_tbl.id, i=idx: self._select_param_scaling(tid, i)
            )
        if not has_raw:
            ra = units_sub.addAction("Raw (unscaled)")
            ra.setCheckable(True)
            ra.setChecked(
                active_sc.expression.strip().lower() in ("", "x")
                and active_sc.units.strip().lower() == "raw"
            )
            ra.triggered.connect(
                lambda _c=False, tid=active_tbl.id: self._select_param_scaling(tid, "raw")
            )

    def extra_menu_actions(self, menu: QMenu) -> None:
        session = self._get_session()
        mod_act = menu.addAction("Modified Only")
        mod_act.setCheckable(True)
        mod_act.setChecked(self.mod_only_btn.isChecked())
        mod_act.triggered.connect(lambda c=False: self.mod_only_btn.setChecked(bool(c)))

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
            self._add_active_param_unit_menu(menu, session, self._active_tid)
        rev_act = menu.addAction("Revert Visible Parameters to Stock", self._revert_all_params)
        rev_act.setEnabled(session is not None)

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
        dlg = RomDiffSummaryDialog(
            session,
            on_changed=self._on_rom_edited,
            on_jump=on_jump,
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

    def _on_mod_toggled(self, *, checked: bool) -> None:
        t = self._theme
        fs = scaled_px(10)
        if checked:
            self.mod_only_btn.setStyleSheet(
                f"color: {t.amber}; border: 1px solid {t.amber}; padding: 0 8px; "
                f"font-family: {MONO_CSS}; font-size: {fs}px; font-weight: 600;"
            )
        else:
            self.mod_only_btn.setStyleSheet(
                f"color: {t.muted}; padding: 0 8px; "
                f"font-family: {MONO_CSS}; font-size: {fs}px; font-weight: 600;"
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
        self, session: RomSession, mod_counts: dict[str, int], query: str, *, mod_only: bool
    ) -> dict[str, list[TableDef]]:
        grouped: dict[str, list[TableDef]] = {}
        for tbl in session.definition.tables:
            if not tbl.is_param or not self._matches_category(tbl.category):
                continue
            if mod_only and mod_counts.get(tbl.id, 0) == 0:
                continue
            if query and query not in tbl.name.lower() and query not in tbl.category.lower():
                continue
            grouped.setdefault(tbl.category, []).append(tbl)
        if (
            self._defaults_collapsed_session != id(session)
            and not query
            and not mod_only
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
            return

        self._last_session_id = id(session)
        self._last_revision = session.revision
        query = self.search_input.text().strip().lower()
        mod_only = self.mod_only_btn.isChecked()
        mod_counts = session.modified_table_counts()
        grouped = self._collect_grouped_params(session, mod_counts, query, mod_only=mod_only)

        first_tbl: TableDef | None = None
        for category, tables in grouped.items():
            if first_tbl is None and tables:
                first_tbl = tables[0]
            is_collapsed = (category in self._collapsed) and not (query or mod_only)
            self._add_section_header(category, len(tables), is_collapsed=is_collapsed)
            if not is_collapsed:
                for tbl in tables:
                    self._add_param_row(session, tbl, is_modified=mod_counts.get(tbl.id, 0) > 0)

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
        for ref in self._row_refs.values():
            badge = ref.get("live_badge")
            tbl = ref.get("tbl")
            if badge is not None and tbl is not None:
                self._apply_live_badge(badge, tbl, session)

    def _resolve_sync_targets(self, only_table_id: str | None) -> list[tuple[str, _ParamRowRef]]:
        if only_table_id is None or only_table_id not in self._row_refs:
            return list(self._row_refs.items())
        edited_tbl = self._row_refs[only_table_id]["tbl"]
        edited_ranges = _table_byte_ranges(edited_tbl)
        targets: list[tuple[str, _ParamRowRef]] = []
        for tid, ref in self._row_refs.items():
            if tid == only_table_id:
                targets.append((tid, ref))
                continue
            other_ranges = _table_byte_ranges(ref["tbl"])
            if any(
                o_start < e_end and e_start < o_end
                for o_start, o_end in other_ranges
                for e_start, e_end in edited_ranges
            ):
                targets.append((tid, ref))
        return targets

    def _sync_scalar_row(
        self, session: RomSession, tid: str, ref: _ParamRowRef, *, is_mod: bool
    ) -> None:
        edit = ref["edit"]
        tbl = ref["tbl"]
        scaling = session.active_scaling(tid)
        ref["scaling"] = scaling
        edit.setReadOnly(not scaling.is_writable)
        edit.setToolTip(
            "Read-only scaling (no inverse expression)"
            if not scaling.is_writable
            else "Enter value (-10, 42) or math (=V, +V, - V, *V, /V, +V%, -V%)"
        )
        help_txt = self._param_help_text(tbl)
        ref["name_lbl"].setToolTip(help_txt)
        ref["help_btn"].setToolTip(help_txt)
        unit_lbl = ref.get("unit_lbl")
        if unit_lbl is not None:
            if unit_lbl.text() != scaling.units:
                unit_lbl.setText(scaling.units)
            unit_lbl.setVisible(bool(scaling.units))
        txt = scaling.format_value(session.read_cell(tid, 0, 0))
        if edit.text() != txt:
            with QSignalBlocker(edit):
                edit.setText(txt)
        edit.setStyleSheet(self._scalar_edit_style(is_modified=is_mod))

    @staticmethod
    def _sync_switch_combo_row(session: RomSession, tid: str, ref: _ParamRowRef) -> None:
        combo = ref["combo"]
        cur_name, cur_raw = session.read_switch_state(tid)
        with QSignalBlocker(combo):
            unk_idx = combo.findData(None)
            if cur_name is not None:
                if unk_idx >= 0:
                    combo.removeItem(unk_idx)
                idx = combo.findData(cur_name)
                if idx >= 0 and combo.currentIndex() != idx:
                    combo.setCurrentIndex(idx)
            else:
                unk_txt = f"(unknown: {cur_raw.hex(' ').upper()})"
                if unk_idx < 0:
                    combo.insertItem(0, unk_txt, None)
                    unk_idx = 0
                else:
                    combo.setItemText(unk_idx, unk_txt)
                combo.setCurrentIndex(unk_idx)

    def _sync_row_value(
        self, session: RomSession, tid: str, ref: _ParamRowRef, *, is_mod: bool
    ) -> None:
        kind = ref.get("kind")
        if kind == "scalar":
            self._sync_scalar_row(session, tid, ref, is_mod=is_mod)
        elif kind == "bitwise":
            state_map = session.read_bitwise_state(tid)
            for bname, chk in ref.get("checks", ()):
                want = state_map.get(bname, False)
                if chk.isChecked() != want:
                    with QSignalBlocker(chk):
                        chk.setChecked(want)
        elif kind == "switch_seg":
            cur_name, _raw = session.read_switch_state(tid)
            for sname, is_on, btn in ref.get("buttons", ()):
                btn.setStyleSheet(self._switch_btn_style(active=sname == cur_name, is_on=is_on))
        elif kind == "switch_combo":
            self._sync_switch_combo_row(session, tid, ref)
        elif kind == "raw_hex":
            ref["raw_lbl"].setText(session.read_table_raw_bytes(tid).hex(" ").upper() or "--")

    def sync_values_in_place(self, *, only_table_id: str | None = None) -> None:
        """Update parameter values and modified badges in-place without rebuilding widgets."""
        session = self._get_session()
        if session is None or self.mod_only_btn.isChecked() or not self._row_refs:
            self.rebuild_list()
            return
        self._last_session_id = id(session)
        self._last_revision = session.revision
        mod_counts = session.modified_table_counts()
        for tid, ref in self._resolve_sync_targets(only_table_id):
            tbl = ref["tbl"]
            is_mod = mod_counts.get(tid, 0) > 0
            if is_mod != ref["modified"]:
                ref["modified"] = is_mod
                ref["name_lbl"].setStyleSheet(self._name_lbl_style(is_modified=is_mod))
                ref["rev_btn"].setVisible(is_mod)
            badge = ref.get("live_badge")
            if badge is not None:
                self._apply_live_badge(badge, tbl, session)
            with contextlib.suppress(KeyError, ValueError, IndexError):
                self._sync_row_value(session, tid, ref, is_mod=is_mod)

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
        if session is None:
            return
        try:
            scaling = session.active_scaling(table_id)
            if not scaling.is_writable:
                return
            step = scaling.coarse_step() if coarse else scaling.fine_step()
            cur = session.read_cell(table_id, 0, 0)
        except (KeyError, ValueError, IndexError):
            return
        if not math.isfinite(cur):
            return
        nxt = cur + direction * step
        if not math.isfinite(nxt):
            return
        try:
            changed = session.write_table_cells(
                table_id,
                {(0, 0): nxt},
                label="Step parameter",
            )
        except (KeyError, ValueError, ZeroDivisionError, IndexError):
            return
        if changed:
            self._set_inspector(tbl)
            self._on_rom_edited()
            self.sync_values_in_place(only_table_id=table_id)

    def _revert_single_param(self, table_id: str) -> None:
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
        if self._rebuilding:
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
        if self._rebuilding:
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

    def _apply_scalar_expression(
        self, session: RomSession, table_id: str, eff_scaling: ScalingDef, expr: str
    ) -> int:
        if eff_scaling.has_percent_suffix and _PCT_DIRECT_RE.fullmatch(expr):
            raw_tok = expr[1:].strip() if expr.startswith("=") else expr
            target_val = eff_scaling.parse_display_value(raw_tok)
            wrote = session.write_table_cells(
                table_id, {(0, 0): target_val}, label="Edit parameter"
            )
            return 1 if wrote else 0
        norm_expr = f"={expr}" if _NEG_LITERAL_RE.fullmatch(expr) else expr
        return apply_pclink_math(session, table_id, [(0, 0)], norm_expr)

    def _commit_scalar(
        self, table_id: str, edit: QLineEdit, scaling: ScalingDef | None = None
    ) -> None:
        if self._rebuilding:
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
            changed = self._apply_scalar_expression(session, table_id, eff_scaling, expr)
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
        if cur_id != self._last_session_id:
            self.rebuild_list()
        elif cur_rev != self._last_revision:
            self.sync_values_in_place()


__all__ = ["RomParamsWidgetCard", "_ParamRowEventFilter", "_ScalarParamEdit"]
