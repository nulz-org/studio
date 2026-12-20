"""ROM Parameters widget card with group scoping, inline help, math input, and O(1) in-place sync."""

from __future__ import annotations

import math
import textwrap
from typing import Any, Callable

from PySide6.QtCore import QEvent, QObject, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QFocusEvent, QKeyEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.rom.dialogs import RomDiffSummaryDialog
from nulz.qt_ui.rom.table_canvas import live_badge_presentation
from nulz.qt_ui.theme import MONO_CSS, ThemeTokens, format_axis_value, scaled_px
from nulz.rom.defs import ScalingDef, TableDef
from nulz.rom.engine import RomSession
from nulz.rom.live_tuning import LiveSyncState
from nulz.rom.ops import apply_pclink_math
from nulz.workspace import WidgetSpec


class _ScalarParamEdit(QLineEdit):
    """Inline numeric / math-expression parameter editor with Up/Down/PgUp/PgDn stepping and Esc revert."""

    step_requested = Signal(int, bool)
    revert_text_requested = Signal()
    focus_step_requested = Signal(int)
    focused = Signal()

    def focusInEvent(self, event: QFocusEvent) -> None:
        self.focused.emit()
        super().focusInEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        if alt and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.focus_step_requested.emit(-1 if key == Qt.Key.Key_Up else 1)
            event.accept()
            return
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.step_requested.emit(1 if key == Qt.Key.Key_Up else -1, shift)
            event.accept()
            return
        if key in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
            self.step_requested.emit(1 if key == Qt.Key.Key_PageUp else -1, True)
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            self.revert_text_requested.emit()
            self.clearFocus()
            event.accept()
            return
        super().keyPressEvent(event)


class _ParamRowEventFilter(QObject):
    """Updates inspector and active row accent on click/focus and handles Alt+Up/Down navigation."""

    def __init__(
        self,
        on_focus: Callable[[], None],
        on_focus_step: Callable[[int], None],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_focus = on_focus
        self._on_focus_step = on_focus_step

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        etype = event.type()
        if etype in (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress):
            self._on_focus()
        elif etype == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            if (event.modifiers() & Qt.KeyboardModifier.AltModifier) and event.key() in (
                Qt.Key.Key_Up,
                Qt.Key.Key_Down,
            ):
                self._on_focus_step(-1 if event.key() == Qt.Key.Key_Up else 1)
                return True
        return False


class RomParamsWidgetCard(WidgetCardBase):
    """Collapsible property grid matching the prototype's dense rows, inline (?) help, and math input."""

    def __init__(
        self,
        spec: WidgetSpec,
        *,
        get_session: Callable[[], RomSession | None],
        on_rom_edited: Callable[[], None],
        get_live_tuning: Callable[[], Any | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(spec, parent)
        self._get_session = get_session
        self._on_rom_edited = on_rom_edited
        self._get_live_tuning = get_live_tuning
        self._category_filter: str = str(spec.options.get("category", "")).strip()
        self._collapsed: set[str] = set()
        self._defaults_collapsed_session: int | None = None
        self._last_session_id: int | None = None
        self._last_revision: int = -1
        self._param_controls: list[tuple[str, QWidget]] = []
        self._row_frames: dict[str, QFrame] = {}
        self._row_refs: dict[str, dict] = {}
        self._active_tid: str | None = str(spec.options.get("focus_table_id", "")).strip() or None
        self._pending_focus_tid: str | None = self._active_tid
        self._rebuilding: bool = False

        vbox = QVBoxLayout(self.body)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        self._search_wrap = QWidget(self.body)
        self._search_wrap.setObjectName("ParamSearchWrap")
        search_row = QHBoxLayout(self._search_wrap)
        search_row.setContentsMargins(6, 5, 6, 5)
        search_row.setSpacing(4)
        self.search_input = QLineEdit(self._search_wrap)
        self.search_input.setFixedHeight(24)
        self.search_input.setPlaceholderText("Filter params...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.rebuild_list)
        search_row.addWidget(self.search_input, 1)

        self.mod_only_btn = QPushButton("Mod", self._search_wrap)
        self.mod_only_btn.setCheckable(True)
        self.mod_only_btn.setFixedHeight(24)
        self.mod_only_btn.setToolTip("Show modified parameters only")
        self.mod_only_btn.toggled.connect(self._on_mod_toggled)
        search_row.addWidget(self.mod_only_btn)
        vbox.addWidget(self._search_wrap)

        self.scroll = QScrollArea(self.body)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._container = QWidget(self.scroll)
        self._container_layout = QVBoxLayout(self._container)
        self._container_layout.setContentsMargins(0, 0, 0, 0)
        self._container_layout.setSpacing(0)
        self.scroll.setWidget(self._container)
        vbox.addWidget(self.scroll, 1)

        self.inspector_label = QLabel("", self.body)
        self.inspector_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.inspector_label.setStyleSheet(
            f"padding: 4px 8px; font-family: {MONO_CSS}; font-size: 10px;"
        )
        vbox.addWidget(self.inspector_label)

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
                self.scroll.ensureWidgetVisible(ctrl)
                break
        self._update_active_row_styles()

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
        if session is not None and self._active_tid:
            menu.addAction(
                "Active Parameter Properties & Raw Hex...",
                self._open_active_properties,
            )
            try:
                active_tbl = session.table(self._active_tid)
                if active_tbl.is_1d:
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
            except KeyError:
                pass
        rev_act = menu.addAction("Revert Visible Parameters to Stock", self._revert_all_params)
        rev_act.setEnabled(session is not None)

    def _clear_category_filter(self) -> None:
        self._category_filter = ""
        opts = dict(self.spec.options)
        opts.pop("category", None)
        self.options_updated.emit(self.spec.id, opts)
        self.rebuild_list()

    def _open_active_properties(self) -> None:
        from nulz.qt_ui.rom.dialogs import TablePropertiesDialog

        session = self._get_session()
        if session is None or not self._active_tid:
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
        try:
            self._set_inspector(session.table(table_id))
        except KeyError:
            pass

    def _open_diff_summary(self) -> None:
        session = self._get_session()
        if session is None:
            return
        win = self.window()
        rom_plugin = getattr(win, "rom_plugin", None)
        on_jump = (
            rom_plugin.open_table_widget
            if rom_plugin is not None and hasattr(rom_plugin, "open_table_widget")
            else None
        )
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

    def _on_mod_toggled(self, checked: bool) -> None:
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
            f"QWidget#ParamSearchWrap {{ background-color: {theme.surface}; border-bottom: 1px solid {theme.thin}; }}"
        )
        self.inspector_label.setStyleSheet(
            f"color: {theme.muted}; background-color: {theme.panel_head}; "
            f"border-top: 1px solid {theme.thin}; padding: 4px 8px; "
            f"font-family: {MONO_CSS}; font-size: {scaled_px(10)}px;"
        )
        self._on_mod_toggled(self.mod_only_btn.isChecked())

    def rebuild_list(self) -> None:
        if self._rebuilding:
            return
        self._rebuilding = True
        try:
            self._rebuild_list_impl()
        finally:
            self._rebuilding = False

    def _rebuild_list_impl(self) -> None:
        # Block signals on old editors before hiding/detaching so focus loss
        # never commits stale text from a previous ROM into a newly opened ROM.
        for ref in self._row_refs.values():
            ed = ref.get("edit")
            if ed is not None:
                ed.blockSignals(True)
                if ed.hasFocus():
                    ed.clearFocus()
            combo = ref.get("combo")
            if combo is not None:
                combo.blockSignals(True)
            for _bname, chk in ref.get("checks", ()):
                chk.blockSignals(True)
        old = self.scroll.takeWidget()
        if old is not None:
            old.hide()
            old.setParent(None)
            old.deleteLater()
        self._container = QWidget(self.scroll)
        self._container_layout = QVBoxLayout(self._container)
        self._container_layout.setContentsMargins(0, 0, 0, 0)
        self._container_layout.setSpacing(0)
        self._param_controls = []
        self._row_frames = {}
        self._row_refs = {}

        session = self._get_session()
        if session is None:
            lbl = QLabel("Open a ROM (.bin) to inspect parameters", self._container)
            lbl.setProperty("role", "muted")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setStyleSheet("padding: 14px;")
            self._container_layout.addWidget(lbl)
            self._container_layout.addStretch(1)
            self.scroll.setWidget(self._container)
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
        t = self._theme

        grouped: dict[str, list[TableDef]] = {}
        for tbl in session.definition.tables:
            if not tbl.is_param:
                continue
            if not self._matches_category(tbl.category):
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

        first_tbl: TableDef | None = None
        for category, tables in grouped.items():
            if first_tbl is None and tables:
                first_tbl = tables[0]
            is_collapsed = (
                (category in self._collapsed)
                and not (query or mod_only)
            )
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
            sec_btn.clicked.connect(
                lambda _c=False, cat=category: self._toggle_section(cat)
            )
            sh.addWidget(sec_btn, 1)
            cnt_lbl = QLabel(str(len(tables)), sec_wrap)
            cnt_lbl.setStyleSheet(f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px; border: none;")
            sh.addWidget(cnt_lbl)
            self._container_layout.addWidget(sec_wrap)

            if is_collapsed:
                continue
            for tbl in tables:
                self._add_param_row(session, tbl, is_modified=mod_counts.get(tbl.id, 0) > 0)

        if first_tbl is not None:
            chosen = next(
                (
                    tb
                    for tlist in grouped.values()
                    for tb in tlist
                    if tb.id == self._active_tid
                ),
                first_tbl,
            )
            self._set_inspector(chosen)
        else:
            self._active_tid = None
            self.inspector_label.setText("")
            self.inspector_label.setToolTip("")
        self._container_layout.addStretch(1)
        self.scroll.setWidget(self._container)
        self._update_active_row_styles()
        if self._pending_focus_tid:
            target_tid = self._pending_focus_tid
            self._pending_focus_tid = None
            for tid, ctrl in self._param_controls:
                if tid == target_tid:
                    ctrl.setFocus()
                    if isinstance(ctrl, QLineEdit):
                        ctrl.selectAll()
                    self.scroll.ensureWidgetVisible(ctrl)
                    break

    def _param_help_text(self, tbl: TableDef) -> str:
        parts = [tbl.name]
        meta = []
        if isinstance(tbl.address, int):
            meta.append(f"0x{tbl.address:06X}")
        if tbl.storage_type:
            meta.append(tbl.storage_type)
        session = self._get_session()
        active_sc = session.active_scaling(tbl.id) if session is not None else tbl.scaling
        if active_sc and active_sc.units:
            meta.append(active_sc.units)
        if meta:
            parts.append(" \u00b7 ".join(meta))
        if tbl.has_mirrors:
            parts.extend(tbl.mirror_summary_lines())
        if tbl.description:
            parts.append(textwrap.fill(tbl.description, width=68))
        return "\n".join(parts)

    def _set_inspector(self, tbl: TableDef) -> None:
        self._active_tid = tbl.id
        self._update_active_row_styles()
        session = self._get_session()
        parts: list[str] = []
        if tbl.is_1d:
            scaling = (
                session.active_scaling(tbl.id)
                if session is not None
                else (tbl.scaling or ScalingDef())
            )
            step = scaling.fine_step()
            unit_sfx = f" {scaling.units}" if scaling.units else ""
            parts.append(f"Step {format_axis_value(step, step)}{unit_sfx}")
            if session is not None:
                try:
                    stock_val = session.read_cell(tbl.id, 0, 0, source="stock")
                except (ValueError, IndexError):
                    stock_val = None
                if stock_val is not None:
                    parts.append(f"Stock {scaling.format_value(stock_val)}{unit_sfx}")
            if tbl.mirrors:
                parts.append(f"{tbl.copy_count}x synced")
            parts.append("\u2191/\u2193 step \u00b7 math: = + - * / %")
        else:
            parts.append(tbl.name)
            if isinstance(tbl.address, int):
                parts.append(f"0x{tbl.address:06X}")
            if tbl.storage_type:
                parts.append(tbl.storage_type)
            if tbl.mirrors:
                parts.append(f"{tbl.copy_count}x synced")
        txt = "  \u00b7  ".join(parts)
        self.inspector_label.setText(txt)
        self.inspector_label.setToolTip(self._param_help_text(tbl))

    def _update_active_row_styles(self) -> None:
        t = self._theme
        for tid, frame in self._row_frames.items():
            is_act = tid == self._active_tid
            if is_act:
                bg = "#141820" if t.is_dark else "#edf3fb"
                frame.setStyleSheet(
                    f"QFrame#ParamRow {{ background-color: {bg}; "
                    f"border-left: 2px solid {t.cyan}; border-bottom: 1px solid {t.thin}; }}"
                )
            else:
                frame.setStyleSheet(
                    f"QFrame#ParamRow {{ background: transparent; "
                    f"border-left: 2px solid transparent; border-bottom: 1px solid {t.thin}; }}"
                )

    def _toggle_section(self, category: str) -> None:
        if category in self._collapsed:
            self._collapsed.remove(category)
        else:
            self._collapsed.add(category)
        self.rebuild_list()

    def _show_help_popup(self, btn: QPushButton, tbl: TableDef) -> None:
        self._set_inspector(tbl)
        QToolTip.showText(btn.mapToGlobal(QPoint(0, btn.height() + 2)), self._param_help_text(tbl), btn)

    def _scalar_edit_style(self, is_modified: bool) -> str:
        t = self._theme
        return (
            "QLineEdit { "
            "border: 1px solid transparent; border-radius: 3px; background: transparent; "
            f"color: {t.amber if is_modified else t.text}; "
            f"font-family: {MONO_CSS}; font-size: 12px; font-weight: 700; padding: 0 4px; min-height: 0px; "
            "} "
            f"QLineEdit:hover {{ border-color: {t.line}; }} "
            f"QLineEdit:focus {{ border-color: {t.cyan}; background-color: {t.bg}; }}"
        )

    def _name_lbl_style(self, is_modified: bool) -> str:
        t = self._theme
        return (
            f"color: {t.amber if is_modified else t.soft}; font-size: 11px; "
            f"font-weight: {'600' if is_modified else '400'}; border: none; background: transparent;"
        )

    def _switch_btn_style(self, active: bool, is_on: bool) -> str:
        t = self._theme
        col = t.green if (active and is_on) else (t.text if active else t.muted)
        border = t.green if (active and is_on) else (t.line if active else t.thin)
        return (
            f"color: {col}; border: 1px solid {border}; border-radius: 2px; "
            f"padding: 0 8px; min-height: 0px; font-family: {MONO_CSS}; font-size: 10px; font-weight: 700;"
        )

    def _add_param_row(
        self, session: RomSession, tbl: TableDef, *, is_modified: bool
    ) -> None:
        t = self._theme
        row_widget = QFrame(self._container)
        row_widget.setObjectName("ParamRow")
        row_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._row_frames[tbl.id] = row_widget

        focus_idx = len(self._param_controls)
        row_filter = _ParamRowEventFilter(
            on_focus=lambda tb=tbl: self._set_inspector(tb),
            on_focus_step=lambda delta, idx=focus_idx: self._jump_focus(idx, delta),
            parent=row_widget,
        )
        row_widget.installEventFilter(row_filter)
        primary_ctrl: QWidget | None = None

        rev_btn = QToolButton(row_widget)
        rev_btn.setFixedSize(18, 18)
        rev_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        rev_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        rev_btn.setIcon(render_icon("revert", t.amber, 12))
        rev_btn.setIconSize(QSize(12, 12))
        rev_btn.setToolTip(f"Revert {tbl.name} to stock")
        rev_btn.setStyleSheet(
            "QToolButton { background: transparent; border: none; padding: 0; min-height: 0px; border-radius: 2px; } "
            f"QToolButton:hover {{ background-color: {t.raised}; }}"
        )
        rev_btn.clicked.connect(lambda _c=False, tid=tbl.id: self._revert_single_param(tid))
        rev_btn.setVisible(is_modified)

        # Build the left title + inline (?) help badge + revert button right after (?).
        name_wrap = QWidget(row_widget)
        name_wrap.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        nrow = QHBoxLayout(name_wrap)
        nrow.setContentsMargins(0, 0, 0, 0)
        nrow.setSpacing(5)
        name_lbl = QLabel(tbl.name, name_wrap)
        name_lbl.setWordWrap(False)
        name_lbl.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        name_lbl.setStyleSheet(self._name_lbl_style(is_modified))
        name_lbl.setToolTip(self._param_help_text(tbl))
        nrow.addWidget(name_lbl, 0)

        help_btn = QPushButton("?", name_wrap)
        help_btn.setObjectName("HelpBadgeBtn")
        help_btn.setFixedSize(16, 16)
        help_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        help_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        help_btn.setToolTip(self._param_help_text(tbl))
        help_btn.clicked.connect(
            lambda _c=False, b=help_btn, tb=tbl: self._show_help_popup(b, tb)
        )
        nrow.addWidget(help_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        nrow.addWidget(rev_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        live_badge = QLabel("", name_wrap)
        live_badge.setObjectName("ParamLiveBadge")
        live_badge.setFixedHeight(16)
        self._apply_live_badge(live_badge, tbl, session)
        nrow.addWidget(live_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        nrow.addStretch(1)

        row_ref: dict = {
            "tbl": tbl,
            "name_lbl": name_lbl,
            "help_btn": help_btn,
            "rev_btn": rev_btn,
            "live_badge": live_badge,
            "modified": is_modified,
        }

        if tbl.is_bitwise and tbl.bits:
            # Multi-bit flags get a clean vertical layout so checkboxes never squash.
            vbox_row = QVBoxLayout(row_widget)
            vbox_row.setContentsMargins(10, 5, 8, 6)
            vbox_row.setSpacing(4)
            top_line = QHBoxLayout()
            top_line.setContentsMargins(0, 0, 0, 0)
            top_line.setSpacing(6)
            top_line.addWidget(name_wrap, 1)
            vbox_row.addLayout(top_line)

            try:
                state_map = session.read_bitwise_state(tbl.id)
            except (ValueError, IndexError, KeyError):
                state_map = {}
            bit_checks: list[tuple[str, QCheckBox]] = []
            for bit in tbl.bits:
                chk = QCheckBox(bit.name, row_widget)
                chk.setMinimumHeight(20)
                chk.setChecked(state_map.get(bit.name, False))
                chk.setStyleSheet(f"font-size: 11px; color: {t.text}; padding-left: 6px;")
                chk.installEventFilter(row_filter)
                chk.toggled.connect(
                    lambda val, tid=tbl.id, bname=bit.name, tb=tbl: (
                        self._set_inspector(tb),
                        self._commit_bit(tid, bname, val),
                    )
                )
                if primary_ctrl is None:
                    primary_ctrl = chk
                bit_checks.append((bit.name, chk))
                vbox_row.addWidget(chk)
            row_ref["kind"] = "bitwise"
            row_ref["checks"] = bit_checks
        else:
            row_widget.setMinimumHeight(29)
            hbox = QHBoxLayout(row_widget)
            hbox.setContentsMargins(10, 3, 8, 3)
            hbox.setSpacing(6)
            hbox.addWidget(name_wrap, 1)

            if tbl.is_switch and tbl.states and len(tbl.states) == 2 and all(len(st.name) <= 9 for st in tbl.states):
                try:
                    cur_name, _raw = session.read_switch_state(tbl.id)
                except (ValueError, IndexError, KeyError):
                    cur_name = None
                seg_box = QHBoxLayout()
                seg_box.setSpacing(2)
                seg_btns: list[tuple[str, bool, QPushButton]] = []
                for idx, st in enumerate(tbl.states):
                    active = st.name == cur_name
                    short_txt = "ON" if st.name.lower() in ("enabled", "on") else ("OFF" if st.name.lower() in ("disabled", "off") else st.name)
                    b = QPushButton(short_txt, row_widget)
                    b.setFixedHeight(21)
                    is_on = short_txt == "ON" or (short_txt != "OFF" and idx == 0)
                    b.setStyleSheet(self._switch_btn_style(active, is_on))
                    b.installEventFilter(row_filter)
                    b.clicked.connect(
                        lambda _c=False, tid=tbl.id, sname=st.name, tb=tbl: (
                            self._set_inspector(tb),
                            self._commit_switch(tid, sname),
                        )
                    )
                    if primary_ctrl is None:
                        primary_ctrl = b
                    seg_btns.append((st.name, is_on, b))
                    seg_box.addWidget(b)
                hbox.addLayout(seg_box)
                row_ref["kind"] = "switch_seg"
                row_ref["buttons"] = seg_btns
            elif tbl.is_switch and tbl.states:
                combo = QComboBox(row_widget)
                combo.setFixedHeight(22)
                combo.setMinimumWidth(118)
                combo.setMaximumWidth(165)
                combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContentsOnFirstShow)
                try:
                    cur_name, cur_raw = session.read_switch_state(tbl.id)
                except (ValueError, IndexError, KeyError):
                    cur_name, cur_raw = None, b""
                if cur_name is None:
                    combo.addItem(f"(unknown: {cur_raw.hex(' ').upper()})", None)
                for st in tbl.states:
                    combo.addItem(st.name, st.name)
                if cur_name is not None:
                    idx = combo.findData(cur_name)
                    if idx >= 0:
                        combo.setCurrentIndex(idx)
                combo.installEventFilter(row_filter)
                combo.currentIndexChanged.connect(
                    lambda _i, tid=tbl.id, cb=combo, tb=tbl: (
                        self._set_inspector(tb),
                        self._commit_switch(tid, cb.currentData()),
                    )
                )
                primary_ctrl = combo
                hbox.addWidget(combo)
                row_ref["kind"] = "switch_combo"
                row_ref["combo"] = combo
            elif tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
                try:
                    raw_hex = session.read_table_raw_bytes(tbl.id).hex(" ").upper()
                except (ValueError, IndexError, KeyError):
                    raw_hex = ""
                raw_lbl = QLabel(raw_hex or "--", row_widget)
                raw_lbl.setStyleSheet(
                    f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px; border: none; background: transparent;"
                )
                raw_lbl.setToolTip("Read-only raw bytes (no states/bits declared)")
                hbox.addWidget(raw_lbl)
                row_ref["kind"] = "raw_hex"
                row_ref["raw_lbl"] = raw_lbl
            else:
                scaling = session.active_scaling(tbl.id)
                try:
                    val = session.read_cell(tbl.id, 0, 0)
                except (ValueError, IndexError, KeyError):
                    val = math.nan
                edit = _ScalarParamEdit(scaling.format_value(val), row_widget)
                edit.setAlignment(Qt.AlignmentFlag.AlignRight)
                edit.setFixedSize(84, 22)
                edit.setReadOnly(not scaling.is_writable)
                edit.setToolTip(
                    "Read-only scaling (no inverse expression)"
                    if not scaling.is_writable
                    else "Enter value (-10, 42) or math (=V, +V, - V, *V, /V, +V%, -V%)"
                )
                edit.setStyleSheet(self._scalar_edit_style(is_modified))
                edit.focused.connect(lambda tb=tbl: self._set_inspector(tb))
                edit.step_requested.connect(
                    lambda direction, coarse, tid=tbl.id, tb=tbl: self._step_scalar(
                        tid, tb, direction, coarse
                    )
                )
                edit.revert_text_requested.connect(
                    lambda tid=tbl.id, ed=edit: self._reset_scalar_text(tid, ed)
                )
                edit.focus_step_requested.connect(
                    lambda delta, idx=focus_idx: self._jump_focus(idx, delta)
                )
                edit.editingFinished.connect(
                    lambda tid=tbl.id, ed=edit, tb=tbl: (
                        self._set_inspector(tb),
                        self._commit_scalar(tid, ed),
                    )
                )
                primary_ctrl = edit
                hbox.addWidget(edit)
                unit_lbl = QLabel(scaling.units, row_widget)
                unit_lbl.setStyleSheet(
                    f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px; border: none; background: transparent;"
                )
                unit_lbl.setVisible(bool(scaling.units))
                hbox.addWidget(unit_lbl)
                row_ref["kind"] = "scalar"
                row_ref["edit"] = edit
                row_ref["unit_lbl"] = unit_lbl
                row_ref["scaling"] = scaling

        if primary_ctrl is not None:
            self._param_controls.append((tbl.id, primary_ctrl))

        self._row_refs[tbl.id] = row_ref
        self._container_layout.addWidget(row_widget)

    def _table_live_state(self, session: RomSession, tbl: TableDef) -> LiveSyncState:
        if self._get_live_tuning is None:
            return LiveSyncState.IDLE
        mgr = self._get_live_tuning()
        if mgr is None or mgr.session is not session:
            return LiveSyncState.IDLE
        try:
            return mgr.table_state(tbl)
        except TypeError:
            try:
                return mgr.table_state(tbl.id)
            except KeyError:
                return LiveSyncState.IDLE
        except KeyError:
            return LiveSyncState.IDLE

    def _apply_live_badge(
        self, badge: QLabel, tbl: TableDef, session: RomSession
    ) -> None:
        if session.definition.live_tuning is None:
            badge.hide()
            return
        lt_state = self._table_live_state(session, tbl)
        mgr = self._get_live_tuning() if self._get_live_tuning is not None else None
        lt_armed = bool(mgr is not None and mgr.session is session and mgr.armed)
        is_mod = session.is_table_modified(tbl.id)
        lbl, accent, tip = live_badge_presentation(
            tbl,
            lt_state,
            self._theme,
            is_modified=is_mod,
            live_armed=lt_armed,
        )
        badge.setText(lbl)
        badge.setToolTip(tip)
        badge.setStyleSheet(
            f"color: {accent}; border: 1px solid {accent}; border-radius: 3px; "
            f"background: transparent; padding: 0px 4px; font-family: {MONO_CSS}; "
            f"font-size: {scaled_px(9)}px; font-weight: 700;"
        )
        badge.show()

    def refresh_live_state(self) -> None:
        session = self._get_session()
        if session is None or not self._row_refs:
            return
        for ref in self._row_refs.values():
            badge = ref.get("live_badge")
            if badge is not None:
                self._apply_live_badge(badge, ref["tbl"], session)

    def sync_values_in_place(self, *, only_table_id: str | None = None) -> None:
        """Update parameter values and modified badges in-place in <1 ms without rebuilding widgets."""
        session = self._get_session()
        if session is None or self.mod_only_btn.isChecked() or not self._row_refs:
            self.rebuild_list()
            return
        self._last_session_id = id(session)
        self._last_revision = session.revision
        mod_counts = session.modified_table_counts()
        if only_table_id is not None and only_table_id in self._row_refs:
            edited_tbl: TableDef = self._row_refs[only_table_id]["tbl"]
            edited_ranges = (
                [(addr, addr + max(1, seg_len)) for addr, seg_len in edited_tbl.switch_regions]
                if edited_tbl.is_multi_segment_switch
                else [
                    (addr, addr + max(1, edited_tbl.byte_length))
                    for addr in edited_tbl.all_addresses
                ]
            )
            targets: list[tuple[str, dict]] = []
            for tid, ref in self._row_refs.items():
                if tid == only_table_id:
                    targets.append((tid, ref))
                    continue
                other: TableDef = ref["tbl"]
                other_ranges = (
                    [(addr, addr + max(1, seg_len)) for addr, seg_len in other.switch_regions]
                    if other.is_multi_segment_switch
                    else [(o_addr, o_addr + max(1, other.byte_length)) for o_addr in other.all_addresses]
                )
                if any(
                    o_start < e_end and e_start < o_end
                    for o_start, o_end in other_ranges
                    for e_start, e_end in edited_ranges
                ):
                    targets.append((tid, ref))
        else:
            targets = list(self._row_refs.items())
        for tid, ref in targets:
            tbl: TableDef = ref["tbl"]
            is_mod = mod_counts.get(tid, 0) > 0
            if is_mod != ref["modified"]:
                ref["modified"] = is_mod
                ref["name_lbl"].setStyleSheet(self._name_lbl_style(is_mod))
                ref["rev_btn"].setVisible(is_mod)
            badge = ref.get("live_badge")
            if badge is not None:
                self._apply_live_badge(badge, tbl, session)
            kind = ref.get("kind")
            try:
                if kind == "scalar":
                    edit: QLineEdit = ref["edit"]
                    scaling = session.active_scaling(tid)
                    ref["scaling"] = scaling
                    edit.setReadOnly(not scaling.is_writable)
                    edit.setToolTip(
                        "Read-only scaling (no inverse expression)"
                        if not scaling.is_writable
                        else "Enter value (-10, 42) or math (=V, +V, - V, *V, /V, +V%, -V%)"
                    )
                    help_txt = self._param_help_text(tbl)
                    if ref.get("name_lbl") is not None:
                        ref["name_lbl"].setToolTip(help_txt)
                    if ref.get("help_btn") is not None:
                        ref["help_btn"].setToolTip(help_txt)
                    unit_lbl = ref.get("unit_lbl")
                    if unit_lbl is not None:
                        if unit_lbl.text() != scaling.units:
                            unit_lbl.setText(scaling.units)
                        unit_lbl.setVisible(bool(scaling.units))
                    txt = scaling.format_value(session.read_cell(tid, 0, 0))
                    if edit.text() != txt:
                        edit.blockSignals(True)
                        edit.setText(txt)
                        edit.blockSignals(False)
                    edit.setStyleSheet(self._scalar_edit_style(is_mod))
                elif kind == "bitwise":
                    state_map = session.read_bitwise_state(tid)
                    for bname, chk in ref["checks"]:
                        want = state_map.get(bname, False)
                        if chk.isChecked() != want:
                            chk.blockSignals(True)
                            chk.setChecked(want)
                            chk.blockSignals(False)
                elif kind == "switch_seg":
                    cur_name, _raw = session.read_switch_state(tid)
                    for sname, is_on, btn in ref["buttons"]:
                        btn.setStyleSheet(self._switch_btn_style(sname == cur_name, is_on))
                elif kind == "switch_combo":
                    combo: QComboBox = ref["combo"]
                    cur_name, cur_raw = session.read_switch_state(tid)
                    combo.blockSignals(True)
                    try:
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
                    finally:
                        combo.blockSignals(False)
                elif kind == "raw_hex":
                    raw_lbl: QLabel = ref["raw_lbl"]
                    raw_lbl.setText(
                        session.read_table_raw_bytes(tid).hex(" ").upper() or "--"
                    )
            except (KeyError, ValueError, IndexError):
                pass

    def _jump_focus(self, current_idx: int, delta: int) -> None:
        if not self._param_controls:
            return
        nxt = max(0, min(len(self._param_controls) - 1, current_idx + delta))
        _tid, ctrl = self._param_controls[nxt]
        ctrl.setFocus()
        if isinstance(ctrl, QLineEdit):
            ctrl.selectAll()
        self.scroll.ensureWidgetVisible(ctrl)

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
        edit.blockSignals(True)
        edit.setText(eff_scaling.format_value(val))
        edit.blockSignals(False)

    def _step_scalar(
        self, table_id: str, tbl: TableDef, direction: int, coarse: bool
    ) -> None:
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
            win = self.window()
            if hasattr(win, "toasts"):
                win.toasts.push(f"Reverted {name} to stock (Ctrl+Z to undo)")
            self._on_rom_edited()
            self.sync_values_in_place(only_table_id=table_id)

    def _commit_switch(self, table_id: str, state_name: str) -> None:
        if self._rebuilding:
            return
        session = self._get_session()
        if session is not None and state_name:
            try:
                changed = session.write_switch_state(table_id, state_name)
            except (KeyError, ValueError, IndexError):
                self.sync_values_in_place(only_table_id=table_id)
                return
            if changed:
                self._on_rom_edited()
                self.sync_values_in_place(only_table_id=table_id)
            else:
                self.sync_values_in_place(only_table_id=table_id)

    def _commit_bit(self, table_id: str, bit_name: str, enabled: bool) -> None:
        if self._rebuilding:
            return
        session = self._get_session()
        if session is not None:
            try:
                changed = session.write_bitwise_bit(table_id, bit_name, enabled)
            except (KeyError, ValueError, IndexError):
                self.sync_values_in_place(only_table_id=table_id)
                return
            if changed:
                self._on_rom_edited()
                self.sync_values_in_place(only_table_id=table_id)
            else:
                self.sync_values_in_place(only_table_id=table_id)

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
        if not eff_scaling.is_writable:
            self._reset_scalar_text(table_id, edit, eff_scaling)
            return
        expr = edit.text().strip()
        if not expr:
            self._reset_scalar_text(table_id, edit, eff_scaling)
            return
        # Pressing Enter without changing displayed text must never overwrite rounded/negative values.
        if expr == eff_scaling.format_value(cur_val):
            return
        # On percent-formatted scalings, direct values like "30%" or "30" assign rather than doing +30% math.
        import re as _re

        if eff_scaling.has_percent_suffix and _re.fullmatch(
            r"(?:=\s*)?-?(?:(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*%?",
            expr,
        ):
            raw_tok = expr[1:].strip() if expr.startswith("=") else expr
            try:
                target_val = eff_scaling.parse_display_value(raw_tok)
                changed = (
                    1
                    if session.write_table_cells(
                        table_id, {(0, 0): target_val}, label="Edit parameter"
                    )
                    else 0
                )
            except (KeyError, ValueError, ZeroDivisionError, IndexError, OverflowError):
                self._reset_scalar_text(table_id, edit, eff_scaling)
                return
            if changed > 0:
                self._on_rom_edited()
                self.sync_values_in_place(only_table_id=table_id)
            else:
                self._reset_scalar_text(table_id, edit, eff_scaling)
            return
        # Plain negative literals (-10, -5.5, -0x05) assign the negative value instead of subtracting.
        if _re.fullmatch(
            r"-(?:0[xX][0-9a-fA-F]+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)",
            expr,
        ):
            expr = f"={expr}"
        # Support both plain numbers and math formulas (=V, +V, - V, *V, /V, +V%, -V%, %V).
        try:
            changed = apply_pclink_math(session, table_id, [(0, 0)], expr)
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
        session = self._get_session()
        cur_id = id(session) if session is not None else None
        cur_rev = session.revision if session is not None else -1
        if cur_id != self._last_session_id:
            self.rebuild_list()
        elif cur_rev != self._last_revision:
            self.sync_values_in_place()
