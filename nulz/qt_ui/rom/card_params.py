"""ROM Parameters widget card with collapsible sections, [ON][OFF] switches, and O(1) revision sync."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import Qt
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
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.rom.dialogs import RomDiffSummaryDialog
from tools.can_dashboard.qt_ui.theme import MONO_CSS, ThemeTokens
from tools.can_dashboard.rom.defs import ScalingDef, TableDef
from tools.can_dashboard.rom.engine import RomSession
from tools.can_dashboard.workspace import WidgetSpec


class RomParamsWidgetCard(WidgetCardBase):
    """Collapsible property grid matching the prototype's dense parameter rows and inspector footer."""

    def __init__(
        self,
        spec: WidgetSpec,
        *,
        get_session: Callable[[], RomSession | None],
        on_rom_edited: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(spec, parent)
        self._get_session = get_session
        self._on_rom_edited = on_rom_edited
        self._collapsed: set[str] = set()
        self._last_session_id: int | None = None
        self._last_revision: int = -1

        vbox = QVBoxLayout(self.body)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        self._search_wrap = QWidget(self.body)
        search_row = QHBoxLayout(self._search_wrap)
        search_row.setContentsMargins(6, 5, 6, 5)
        search_row.setSpacing(4)
        self.search_input = QLineEdit(self._search_wrap)
        self.search_input.setPlaceholderText("Filter params...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.rebuild_list)
        search_row.addWidget(self.search_input, 1)

        self.mod_only_btn = QPushButton("Mod", self._search_wrap)
        self.mod_only_btn.setCheckable(True)
        self.mod_only_btn.setFixedHeight(22)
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
        self.inspector_label.setStyleSheet(
            f"padding: 3px 8px; font-family: {MONO_CSS}; font-size: 10px;"
        )
        vbox.addWidget(self.inspector_label)

        self.rebuild_list()

    def extra_menu_actions(self, menu: QMenu) -> None:
        session = self._get_session()
        mod_act = menu.addAction("Modified Only")
        mod_act.setCheckable(True)
        mod_act.setChecked(self.mod_only_btn.isChecked())
        mod_act.triggered.connect(self.mod_only_btn.setChecked)

        diff_act = menu.addAction("ROM Diff Summary...", self._open_diff_summary)
        diff_act.setEnabled(session is not None)
        rev_act = menu.addAction("Revert All Parameters to Stock", self._revert_all_params)
        rev_act.setEnabled(session is not None)

    def _open_diff_summary(self) -> None:
        session = self._get_session()
        if session is None:
            return
        dlg = RomDiffSummaryDialog(session, parent=self)
        dlg.exec()

    def _revert_all_params(self) -> None:
        session = self._get_session()
        if session is None:
            return
        param_ids = [
            tbl.id
            for tbl in session.definition.tables
            if tbl.is_param and session.is_table_modified(tbl.id)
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
        if checked:
            self.mod_only_btn.setStyleSheet(
                f"color: {t.amber}; border: 1px solid {t.amber}; font-family: {MONO_CSS}; font-size: 10px; font-weight: 600;"
            )
        else:
            self.mod_only_btn.setStyleSheet(
                f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px; font-weight: 600;"
            )
        self.rebuild_list()

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._search_wrap.setStyleSheet(
            f"background-color: {theme.surface}; border-bottom: 1px solid {theme.thin};"
        )
        self.inspector_label.setStyleSheet(
            f"color: {theme.muted}; background-color: {theme.panel_head}; "
            f"border-top: 1px solid {theme.thin}; padding: 3px 8px; "
            f"font-family: {MONO_CSS}; font-size: 10px;"
        )
        self._on_mod_toggled(self.mod_only_btn.isChecked())

    def rebuild_list(self) -> None:
        old = self.scroll.takeWidget()
        if old is not None:
            old.hide()
            old.setParent(None)
            old.deleteLater()
        self._container = QWidget(self.scroll)
        self._container_layout = QVBoxLayout(self._container)
        self._container_layout.setContentsMargins(0, 0, 0, 0)
        self._container_layout.setSpacing(0)

        session = self._get_session()
        if session is None:
            lbl = QLabel("Open a ROM (.bin) to inspect parameters", self._container)
            lbl.setProperty("role", "muted")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setStyleSheet("padding: 14px;")
            self._container_layout.addWidget(lbl)
            self._container_layout.addStretch(1)
            self.scroll.setWidget(self._container)
            self.inspector_label.setText("")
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
            if mod_only and mod_counts.get(tbl.id, 0) == 0:
                continue
            if query and query not in tbl.name.lower() and query not in tbl.category.lower():
                continue
            grouped.setdefault(tbl.category, []).append(tbl)

        if not query and not mod_only and not self._collapsed:
            for cat in grouped:
                if "dtc" in cat.lower() or "diagnostic" in cat.lower():
                    self._collapsed.add(cat)

        first_tbl: TableDef | None = None
        for category, tables in grouped.items():
            if first_tbl is None and tables:
                first_tbl = tables[0]
            is_collapsed = (category in self._collapsed) and not (query or mod_only)
            sec_wrap = QFrame(self._container)
            sec_wrap.setFixedHeight(22)
            sec_wrap.setStyleSheet(
                f"background-color: {t.panel_head}; border-top: 1px solid {t.thin}; border-bottom: 1px solid {t.thin};"
            )
            sh = QHBoxLayout(sec_wrap)
            sh.setContentsMargins(8, 2, 8, 2)
            sh.setSpacing(4)
            caret = "\u25b8" if is_collapsed else "\u25be"
            sec_btn = QPushButton(f"{caret}  {category}", sec_wrap)
            sec_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            sec_btn.setStyleSheet(
                f"text-align: left; border: none; background: transparent; padding: 1px 0; "
                f"color: {t.text}; font-size: 11px; font-weight: 600;"
            )
            sec_btn.clicked.connect(
                lambda _c=False, cat=category: self._toggle_section(cat)
            )
            sh.addWidget(sec_btn, 1)
            cnt_lbl = QLabel(str(len(tables)), sec_wrap)
            cnt_lbl.setStyleSheet(f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px;")
            sh.addWidget(cnt_lbl)
            self._container_layout.addWidget(sec_wrap)

            if is_collapsed:
                continue
            for tbl in tables:
                self._add_param_row(session, tbl, is_modified=mod_counts.get(tbl.id, 0) > 0)

        if first_tbl is not None:
            self._set_inspector(first_tbl)
        self._container_layout.addStretch(1)
        self.scroll.setWidget(self._container)

    def _set_inspector(self, tbl: TableDef) -> None:
        raw_addr = getattr(tbl, "address", None)
        addr = f"0x{raw_addr:06X}" if isinstance(raw_addr, int) else ""
        st = getattr(tbl, "storage_type", "") or ""
        parts = [tbl.name]
        if addr:
            parts.append(addr)
        if st:
            parts.append(st)
        self.inspector_label.setText(" \u00b7 ".join(parts))

    def _toggle_section(self, category: str) -> None:
        if category in self._collapsed:
            self._collapsed.remove(category)
        else:
            self._collapsed.add(category)
        self.rebuild_list()

    def _add_param_row(
        self, session: RomSession, tbl: TableDef, *, is_modified: bool
    ) -> None:
        t = self._theme
        row_widget = QFrame(self._container)
        row_widget.setMinimumHeight(26)
        row_widget.setStyleSheet(
            f"QFrame {{ border-bottom: 1px solid {t.thin}; background: transparent; }}"
        )
        hbox = QHBoxLayout(row_widget)
        hbox.setContentsMargins(10, 3, 8, 3)
        hbox.setSpacing(6)

        star = "* " if is_modified else ""
        lbl = QLabel(f"{star}{tbl.name}", row_widget)
        lbl.setWordWrap(False)
        lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lbl.setStyleSheet(
            f"color: {t.amber if is_modified else t.soft}; font-size: 11px; "
            f"font-weight: {'600' if is_modified else '400'}; border: none;"
        )
        if tbl.description:
            lbl.setToolTip(tbl.description)
        hbox.addWidget(lbl, 1)

        if tbl.is_switch and tbl.states and len(tbl.states) == 2 and all(len(st.name) <= 9 for st in tbl.states):
            cur_name, _raw = session.read_switch_state(tbl.id)
            seg_box = QHBoxLayout()
            seg_box.setSpacing(1)
            for idx, st in enumerate(tbl.states):
                active = st.name == cur_name
                short_txt = "ON" if st.name.lower() in ("enabled", "on") else ("OFF" if st.name.lower() in ("disabled", "off") else st.name)
                b = QPushButton(short_txt, row_widget)
                b.setFixedHeight(20)
                is_on = short_txt == "ON" or (short_txt != "OFF" and idx == 0)
                col = t.green if (active and is_on) else (t.text if active else t.muted)
                border = t.green if (active and is_on) else (t.line if active else t.thin)
                b.setStyleSheet(
                    f"color: {col}; border: 1px solid {border}; border-radius: 2px; "
                    f"padding: 0 7px; font-family: {MONO_CSS}; font-size: 10px; font-weight: 600;"
                )
                b.clicked.connect(
                    lambda _c=False, tid=tbl.id, sname=st.name, tb=tbl: (
                        self._set_inspector(tb),
                        self._commit_switch(tid, sname),
                    )
                )
                seg_box.addWidget(b)
            hbox.addLayout(seg_box)
        elif tbl.is_switch and tbl.states:
            combo = QComboBox(row_widget)
            combo.setFixedHeight(21)
            combo.setMaximumWidth(135)
            cur_name, _raw = session.read_switch_state(tbl.id)
            for st in tbl.states:
                combo.addItem(st.name, st.name)
            if cur_name is not None:
                idx = combo.findData(cur_name)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            combo.currentIndexChanged.connect(
                lambda _i, tid=tbl.id, cb=combo, tb=tbl: (
                    self._set_inspector(tb),
                    self._commit_switch(tid, cb.currentData()),
                )
            )
            hbox.addWidget(combo)
        elif tbl.is_bitwise and tbl.bits:
            bits_box = QVBoxLayout()
            bits_box.setSpacing(2)
            state_map = session.read_bitwise_state(tbl.id)
            for bit in tbl.bits:
                chk = QCheckBox(bit.name, row_widget)
                chk.setChecked(state_map.get(bit.name, False))
                chk.toggled.connect(
                    lambda val, tid=tbl.id, bname=bit.name, tb=tbl: (
                        self._set_inspector(tb),
                        self._commit_bit(tid, bname, val),
                    )
                )
                bits_box.addWidget(chk)
            hbox.addLayout(bits_box)
        else:
            scaling = tbl.scaling or ScalingDef()
            val = session.read_cell(tbl.id, 0, 0)
            edit = QLineEdit(scaling.format_value(val), row_widget)
            edit.setAlignment(Qt.AlignmentFlag.AlignRight)
            edit.setFixedSize(76, 21)
            edit.setStyleSheet(
                f"border: none; border-bottom: 1px solid {t.thin}; background: transparent; "
                f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600; padding: 0 3px;"
            )
            edit.editingFinished.connect(
                lambda tid=tbl.id, ed=edit, tb=tbl: (
                    self._set_inspector(tb),
                    self._commit_scalar(tid, ed.text()),
                )
            )
            hbox.addWidget(edit)
            if scaling.units:
                unit_lbl = QLabel(scaling.units, row_widget)
                unit_lbl.setStyleSheet(
                    f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 10px; border: none;"
                )
                hbox.addWidget(unit_lbl)

        self._container_layout.addWidget(row_widget)

    def _commit_switch(self, table_id: str, state_name: str) -> None:
        session = self._get_session()
        if session is not None and state_name:
            if session.write_switch_state(table_id, state_name):
                self._on_rom_edited()
                self.rebuild_list()

    def _commit_bit(self, table_id: str, bit_name: str, enabled: bool) -> None:
        session = self._get_session()
        if session is not None:
            if session.write_bitwise_bit(table_id, bit_name, enabled):
                self._on_rom_edited()
                self.rebuild_list()

    def _commit_scalar(self, table_id: str, text: str) -> None:
        session = self._get_session()
        if session is None:
            return
        try:
            val = float(text.strip())
        except ValueError:
            return
        if session.write_table_cells(table_id, {(0, 0): val}, label="Edit parameter"):
            self._on_rom_edited()
            self.rebuild_list()

    def refresh(self, ctx: WidgetRenderContext) -> None:
        super().refresh(ctx)
        self.render_tick(ctx)

    def render_tick(self, ctx: WidgetRenderContext) -> None:
        session = self._get_session()
        cur_id = id(session) if session is not None else None
        cur_rev = session.revision if session is not None else -1
        if cur_id != self._last_session_id or cur_rev != self._last_revision:
            self.rebuild_list()
