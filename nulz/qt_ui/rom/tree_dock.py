"""ROM Calibration Tree side dock with hierarchical categories, vector icons, and actions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.rom.compare_ui import stock_diff_badge_count
from nulz.qt_ui.rom.tree_widgets import (
    CAT_META_ROLE,
    CAT_PATH_ROLE,
    LIVE_BADGE_ROLE,
    ROM_TABLE_MIME_TYPE,
    _apply_tree_item_visuals,
    _build_category_hierarchy,
    _build_icon_palette,
    _CategoryTreeNode,
    _DraggableRomTree,
    _ElidedPushButton,
    _format_cat_label,
    _rank_category_name,
    _RomTreeItemDelegate,
    _subtree_meta,
    _tree_item_label,
    _tree_item_tooltip,
    _tree_live_badge_kind,
    _TreeBuildContext,
)
from nulz.qt_ui.rom.ui_helpers import (
    attach_rom_table_to_chat,
    has_agent_plugin,
    is_live_tuning_active,
    safe_table_live_state,
)
from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.rom.live_tuning import LiveSyncState, LiveTuningManagerProtocol
from nulz.rom.manager import ManagedRomSession, find_matching_table
from nulz.rom.ops import compare_table_availability, compute_compare_counts

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.rom.defs import TableDef
    from nulz.rom.engine import RomSession


class RomCalibrationTreeDock(QFrame):
    """Searchable hierarchical ROM calibration tree dock attached via DockRegistry."""

    table_open_requested = Signal(str)
    table_revert_requested = Signal(str)
    table_properties_requested = Signal(str)
    table_copy_from_requested = Signal(str, str)  # (source_session_id, target_table_id)
    table_copy_from_compare_requested = Signal(str)  # (target_table_id,)
    session_selected = Signal(str)
    session_close_requested = Signal(str)
    load_defs_requested = Signal()
    open_rom_requested = Signal()
    compare_rom_requested = Signal()
    export_rom_requested = Signal()
    open_params_requested = Signal()
    diff_requested = Signal()
    info_requested = Signal()
    close_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("RomTreeDock")
        self._theme: ThemeTokens = DARK_THEME
        self._session: RomSession | None = None
        self._get_live_tuning: Callable[[], LiveTuningManagerProtocol | None] | None = None
        self._open_sessions: tuple[ManagedRomSession, ...] = ()
        self._active_session_id: str | None = None
        self._pack_summary: str = "No definitions loaded"
        self._table_items: dict[str, QTreeWidgetItem] = {}
        self._cat_items: list[tuple[QTreeWidgetItem, str, int, list[str]]] = []
        self._has_user_tree_state: bool = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        layout.addWidget(self._build_header_bar())
        layout.addWidget(self._build_top_controls())

        self.tree = _DraggableRomTree(self)
        self._tree_delegate = _RomTreeItemDelegate(self.tree)
        self.tree.setItemDelegate(self._tree_delegate)
        self.tree.table_activated.connect(self.table_open_requested.emit)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._open_tree_context_menu)
        layout.addWidget(self.tree, 1)

        layout.addWidget(self._build_footer_bar())

        set_ui_ids(
            (
                (self, "dock.rom_tree"),
                (self.open_btn, "dock.rom_tree.open_btn"),
                (self.compare_btn, "dock.rom_tree.compare_btn"),
                (self.export_btn, "dock.rom_tree.export_btn"),
                (self.rom_selector, "dock.rom_tree.rom_selector"),
                (self.close_rom_btn, "dock.rom_tree.close_rom_btn"),
                (self.search_input, "dock.rom_tree.search"),
                (self.user_level_combo, "dock.rom_tree.user_level"),
                (self.modified_only_btn, "dock.rom_tree.modified_only_btn"),
                (self.compare_diff_only_btn, "dock.rom_tree.compare_diff_only_btn"),
                (self.tree, "dock.rom_tree.tree"),
                (self.diff_btn, "dock.rom_tree.diff_btn"),
                (self.defs_btn, "dock.rom_tree.defs_btn"),
                (self.info_btn, "dock.rom_tree.info_btn"),
                (self.rom_id_badge, "dock.rom_tree.rom_id_badge"),
                (self.info_label, "dock.rom_tree.info_label"),
                (self.close_btn, "dock.rom_tree.close_btn"),
            )
        )
        self.set_theme(DARK_THEME)
        self._sync_buttons()

    def _build_header_bar(self) -> QWidget:
        head_bar = QWidget(self)
        head_bar.setObjectName("WidgetHead")
        head_bar.setFixedHeight(26)
        header = QHBoxLayout(head_bar)
        header.setContentsMargins(9, 0, 4, 0)
        header.setSpacing(6)

        title = QLabel("ROM", head_bar)
        title.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        title.setStyleSheet("font-weight: 700; font-size: 12px;")
        header.addWidget(title)

        self.rom_id_badge = QLabel("NONE", head_bar)
        self.rom_id_badge.setFixedHeight(18)
        self.rom_id_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.addWidget(self.rom_id_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addStretch(1)

        self.close_btn = QPushButton(head_bar)
        self.close_btn.setObjectName("DockCloseBtn")
        self.close_btn.setFixedSize(20, 18)
        self.close_btn.setToolTip("Hide ROM Calibration Tree (Alt+M)")
        self.close_btn.clicked.connect(self.close_requested.emit)
        header.addWidget(self.close_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        # Hidden when hosted inside a PySide6-QtAds CDockWidget.
        head_bar.hide()
        return head_bar

    def _build_top_controls(self) -> QWidget:
        top_controls = QWidget(self)
        top_v = QVBoxLayout(top_controls)
        top_v.setContentsMargins(6, 6, 6, 6)
        top_v.setSpacing(5)

        top_v.addLayout(self._build_quick_action_row(top_controls))
        top_v.addWidget(self._build_rom_selector_bar(top_controls))
        top_v.addLayout(self._build_filter_row(top_controls))

        self.info_label = QLabel(self._pack_summary, top_controls)
        self.info_label.setProperty("role", "muted")
        self.info_label.setWordWrap(True)
        top_v.addWidget(self.info_label)
        return top_controls

    def _build_quick_action_row(self, parent: QWidget) -> QHBoxLayout:
        quick = QHBoxLayout()
        quick.setSpacing(4)
        self.open_btn = _ElidedPushButton("Open", parent)
        self.open_btn.setIconSize(QSize(13, 13))
        self.open_btn.setFixedHeight(26)
        self.open_btn.setToolTip("Open ECU ROM image (.bin)")
        self.open_btn.clicked.connect(self.open_rom_requested.emit)
        quick.addWidget(self.open_btn, 3)

        self.compare_btn = _ElidedPushButton("Compare", parent)
        self.compare_btn.setIconSize(QSize(13, 13))
        self.compare_btn.setFixedHeight(26)
        self.compare_btn.setToolTip("Compare active ROM against another open ROM or .bin image")
        self.compare_btn.clicked.connect(self.compare_rom_requested.emit)
        quick.addWidget(self.compare_btn, 4)

        self.export_btn = _ElidedPushButton("Export", parent)
        self.export_btn.setIconSize(QSize(13, 13))
        self.export_btn.setFixedHeight(26)
        self.export_btn.setToolTip("Export modified ROM image (.bin)")
        self.export_btn.clicked.connect(self.export_rom_requested.emit)
        quick.addWidget(self.export_btn, 3)
        return quick

    def _build_rom_selector_bar(self, parent: QWidget) -> QWidget:
        self._rom_bar = QWidget(parent)
        rom_bar_l = QHBoxLayout(self._rom_bar)
        rom_bar_l.setContentsMargins(0, 0, 0, 0)
        rom_bar_l.setSpacing(4)
        self.rom_selector = QComboBox(self._rom_bar)
        self.rom_selector.setFixedHeight(24)
        self.rom_selector.setToolTip("Switch active open ROM")
        self.rom_selector.currentIndexChanged.connect(self._on_rom_selector_changed)
        rom_bar_l.addWidget(self.rom_selector, 1)
        self.close_rom_btn = QPushButton("x", self._rom_bar)
        self.close_rom_btn.setObjectName("DockCloseBtn")
        self.close_rom_btn.setFixedSize(22, 24)
        self.close_rom_btn.setStyleSheet("padding: 0px; min-height: 0px; font-weight: 600;")
        self.close_rom_btn.setToolTip("Close active ROM")
        self.close_rom_btn.clicked.connect(self._on_close_rom_clicked)
        rom_bar_l.addWidget(self.close_rom_btn)
        self._rom_bar.hide()
        return self._rom_bar

    def _build_filter_row(self, parent: QWidget) -> QHBoxLayout:
        search_row = QHBoxLayout()
        search_row.setSpacing(4)
        self.search_input = QLineEdit(parent)
        self.search_input.setFixedHeight(26)
        self.search_input.setPlaceholderText("Filter maps...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.rebuild_tree)
        search_row.addWidget(self.search_input, 1)

        self.user_level_combo = QComboBox(parent)
        self.user_level_combo.setFixedHeight(26)
        self.user_level_combo.setFixedWidth(scaled_px(60))
        self.user_level_combo.setToolTip("Max User Level filter (1 = Beginner .. 5 = Debug/All)")
        for lvl in range(1, 6):
            self.user_level_combo.addItem(f"L{lvl}", lvl)
        self.user_level_combo.setCurrentIndex(4)  # L5 = show all levels by default
        self.user_level_combo.currentIndexChanged.connect(self.rebuild_tree)
        search_row.addWidget(self.user_level_combo)

        self.modified_only_btn = QPushButton("Mod", parent)
        self.modified_only_btn.setCheckable(True)
        self.modified_only_btn.setFixedHeight(26)
        self.modified_only_btn.setFixedWidth(scaled_px(48))
        self.modified_only_btn.setToolTip("Show modified tables only")
        self.modified_only_btn.toggled.connect(
            lambda checked: self._on_mod_toggled(checked=checked)
        )
        search_row.addWidget(self.modified_only_btn)

        self.compare_diff_only_btn = QPushButton("Cmp", parent)
        self.compare_diff_only_btn.setCheckable(True)
        self.compare_diff_only_btn.setFixedHeight(26)
        self.compare_diff_only_btn.setFixedWidth(scaled_px(44))
        self.compare_diff_only_btn.setToolTip("Show tables differing from Compare ROM only")
        self.compare_diff_only_btn.toggled.connect(
            lambda checked: self._on_cmp_filter_toggled(checked=checked)
        )
        self.compare_diff_only_btn.hide()
        search_row.addWidget(self.compare_diff_only_btn)
        return search_row

    def _build_footer_bar(self) -> QWidget:
        foot = QWidget(self)
        foot.setObjectName("RomTreeFoot")
        footer_row = QHBoxLayout(foot)
        footer_row.setContentsMargins(6, 5, 6, 5)
        footer_row.setSpacing(4)

        self.diff_btn = _ElidedPushButton("Diff (0)", foot)
        self.diff_btn.setIconSize(QSize(13, 13))
        self.diff_btn.setFixedHeight(26)
        self.diff_btn.setToolTip("Open ROM Diff Summary")
        self.diff_btn.clicked.connect(self.diff_requested.emit)
        footer_row.addWidget(self.diff_btn, 2)

        self.defs_btn = _ElidedPushButton("Defs", foot)
        self.defs_btn.setIconSize(QSize(13, 13))
        self.defs_btn.setFixedHeight(26)
        self.defs_btn.setToolTip("Open ROM Definition Manager (.xml / .json / .zip)")
        self.defs_btn.clicked.connect(self.load_defs_requested.emit)
        footer_row.addWidget(self.defs_btn, 1)

        self.info_btn = _ElidedPushButton("Info", foot)
        self.info_btn.setIconSize(QSize(13, 13))
        self.info_btn.setFixedHeight(26)
        self.info_btn.setToolTip("Show ROM identity and checksum details")
        self.info_btn.clicked.connect(self.info_requested.emit)
        footer_row.addWidget(self.info_btn, 1)
        return foot

    def _on_mod_toggled(self, *, checked: bool) -> None:
        t = self._theme
        self.modified_only_btn.setFixedHeight(scaled_px(26))
        self.modified_only_btn.setFixedWidth(scaled_px(48))
        self.modified_only_btn.setStyleSheet(
            f"color: {t.amber}; font-weight: 600;" if checked else ""
        )
        self.rebuild_tree()

    def _on_cmp_filter_toggled(self, *, checked: bool) -> None:
        t = self._theme
        self.compare_diff_only_btn.setFixedHeight(scaled_px(26))
        self.compare_diff_only_btn.setFixedWidth(scaled_px(44))
        self.compare_diff_only_btn.setStyleSheet(
            f"color: {t.cyan}; font-weight: 600;" if checked else ""
        )
        self.rebuild_tree()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        ico11 = scaled_px(11)
        ico13 = scaled_px(13)
        btn_h = scaled_px(26)
        self.close_btn.setIconSize(QSize(ico11, ico11))
        self.close_btn.setIcon(render_icon("close", theme.soft, ico11))
        for btn, icon_name in (
            (self.open_btn, "folderOpen"),
            (self.compare_btn, "compare"),
            (self.export_btn, "exportUp"),
            (self.diff_btn, "diff"),
            (self.defs_btn, "defs"),
            (self.info_btn, "info"),
        ):
            btn.setFixedHeight(btn_h)
            btn.setIconSize(QSize(ico13, ico13))
            btn.setIcon(render_icon(icon_name, theme.soft, ico13))
        self._update_id_badge_style()
        row_h = scaled_px(24)
        self.rom_selector.setFixedHeight(row_h)
        self.close_rom_btn.setFixedSize(scaled_px(22), row_h)
        self.search_input.setFixedHeight(btn_h)
        self.user_level_combo.setFixedHeight(btn_h)
        self.user_level_combo.setFixedWidth(scaled_px(60))
        self._tree_delegate.set_theme(theme)
        self._on_mod_toggled(checked=self.modified_only_btn.isChecked())
        self._on_cmp_filter_toggled(checked=self.compare_diff_only_btn.isChecked())
        self.tree.viewport().update()

    def _update_id_badge_style(self) -> None:
        t = self._theme
        has_rom = self._session is not None
        col = t.cyan if has_rom else t.muted
        border = t.cyan if has_rom else t.line
        self.rom_id_badge.setStyleSheet(
            f"color: {col}; border: 1px solid {border}; border-radius: 3px; "
            f"padding: 0px 6px; font-family: {MONO_CSS}; "
            f"font-size: {scaled_px(10)}px; font-weight: 700;"
        )

    def set_pack_summary(self, summary: str) -> None:
        self._pack_summary = summary
        if self._session is None:
            self.info_label.setText(summary)
            self.info_label.show()

    def set_live_tuning_getter(
        self, getter: Callable[[], LiveTuningManagerProtocol | None] | None
    ) -> None:
        self._get_live_tuning = getter
        self.refresh_live_state()

    def _is_live_active(self) -> bool:
        if self._get_live_tuning is None or self._session is None:
            return False
        return is_live_tuning_active(self._get_live_tuning(), self._session)

    def _is_live_armed(self) -> bool:
        if self._get_live_tuning is None or self._session is None:
            return False
        mgr = self._get_live_tuning()
        return bool(mgr is not None and mgr.session is self._session and mgr.armed)

    def _table_live_state(self, tbl: TableDef) -> LiveSyncState:
        mgr = self._get_live_tuning() if self._get_live_tuning is not None else None
        return safe_table_live_state(mgr, self._session, tbl)

    def refresh_live_state(self) -> None:
        if self._session is None or not self._table_items:
            return
        self.refresh_modified_state()

    def set_session(self, session: RomSession | None) -> None:
        self._session = session
        self._has_user_tree_state = False
        self._sync_buttons()
        self._update_id_badge_style()
        self.rebuild_tree()

    def set_open_sessions(
        self,
        entries: tuple[ManagedRomSession, ...],
        active_session_id: str | None,
    ) -> None:
        self._open_sessions = tuple(entries)
        self._active_session_id = active_session_id
        with QSignalBlocker(self.rom_selector):
            self.rom_selector.clear()
            sel_idx = -1
            for idx, entry in enumerate(self._open_sessions):
                self.rom_selector.addItem(entry.display_title(), entry.session_id)
                if entry.session_id == active_session_id:
                    sel_idx = idx
            if sel_idx >= 0:
                self.rom_selector.setCurrentIndex(sel_idx)
        self._rom_bar.setVisible(len(self._open_sessions) > 0)
        self.close_rom_btn.setEnabled(active_session_id is not None)

    def _on_rom_selector_changed(self, idx: int) -> None:
        sid = self.rom_selector.itemData(idx)
        if isinstance(sid, str) and sid and sid != self._active_session_id:
            self.session_selected.emit(sid)

    def _on_close_rom_clicked(self) -> None:
        if self._active_session_id is not None and self._active_session_id:
            self.session_close_requested.emit(self._active_session_id)

    def max_user_level(self) -> int:
        val = self.user_level_combo.currentData()
        return int(val) if isinstance(val, int) else 5

    def set_max_user_level(self, level: int) -> None:
        clamped = max(1, min(5, int(level)))
        idx = self.user_level_combo.findData(clamped)
        if idx >= 0:
            self.user_level_combo.setCurrentIndex(idx)

    def _sync_buttons(self) -> None:
        has_rom = self._session is not None
        self.compare_btn.setEnabled(has_rom)
        self.export_btn.setEnabled(has_rom)
        self.diff_btn.setEnabled(has_rom)
        self.info_btn.setEnabled(has_rom)

    def _capture_tree_state(self) -> tuple[set[str], str | None, int]:
        expanded: set[str] = set()
        for cat_item, _cat_name, _cnt, _tids in self._cat_items:
            path = cat_item.data(0, CAT_PATH_ROLE)
            if isinstance(path, str) and cat_item.isExpanded():
                expanded.add(path)
        cur = self.tree.currentItem()
        sel_tid = cur.data(0, Qt.ItemDataRole.UserRole) if cur is not None else None
        scroll_val = self.tree.verticalScrollBar().value()
        return expanded, (sel_tid if isinstance(sel_tid, str) else None), scroll_val

    def _sync_compare_filter_visibility(self) -> None:
        has_cmp = bool(self._session is not None and self._session.has_compare)
        if not has_cmp and self.compare_diff_only_btn.isChecked():
            with QSignalBlocker(self.compare_diff_only_btn):
                self.compare_diff_only_btn.setChecked(False)
            self.compare_diff_only_btn.setStyleSheet("")
        self.compare_diff_only_btn.setVisible(has_cmp)

    def _sync_session_info(self, cmp_counts: dict[str, int] | None = None) -> None:
        self._sync_compare_filter_visibility()
        if self._session is None:
            self.rom_id_badge.setText("NONE")
            self.rom_id_badge.setToolTip("")
            self.info_label.setText(self._pack_summary)
            self.info_label.setToolTip("")
            self.info_label.show()
            return
        rid = self._session.definition.rom_id
        self.rom_id_badge.setText(rid.xmlid)
        src_tip = str(self._session.source_path) if self._session.source_path is not None else ""
        self.rom_id_badge.setToolTip(src_tip)
        info_lines: list[str] = []
        if self._session.source_path is not None:
            info_lines.append(self._session.source_path.name)
        if self._session.has_compare:
            cmp_lbl = self._session.compare_label or (
                self._session.compare_path.name if self._session.compare_path else "Compare ROM"
            )
            diff_n = len(cmp_counts) if cmp_counts is not None else 0
            info_lines.append(f"Compare: {cmp_lbl} ({diff_n} diff)")
        if info_lines:
            self.info_label.setText("\n".join(info_lines))
            self.info_label.setToolTip(src_tip)
            self.info_label.show()
        else:
            self.info_label.hide()

    def _sync_diff_button(self, mod_counts: dict[str, int], cmp_counts: dict[str, int]) -> None:
        has_cmp = bool(self._session is not None and self._session.has_compare)
        mod_cells = sum(mod_counts.values())
        if has_cmp:
            self.diff_btn.setText(f"Diff ({len(cmp_counts)})")
            self.diff_btn.setToolTip(
                f"Open ROM Diff Summary ({len(cmp_counts)} differing table(s) vs Compare ROM, "
                f"{mod_cells} locally modified cell(s))"
            )
        else:
            stock_n = stock_diff_badge_count(self._session, mod_cells)
            self.diff_btn.setText(f"Diff ({stock_n})")
            self.diff_btn.setToolTip("Open ROM Diff Summary")

    def refresh_modified_state(self) -> None:
        """Update modified/compare badges, icons, and Diff count without collapsing the tree."""
        if (
            self._session is None
            or self.modified_only_btn.isChecked()
            or self.compare_diff_only_btn.isChecked()
            or not self._table_items
        ):
            self.rebuild_tree()
            return
        mod_counts = self._session.modified_table_counts()
        cmp_counts = compute_compare_counts(self._session)
        self._sync_session_info(cmp_counts)
        self._sync_diff_button(mod_counts, cmp_counts)
        pal = _build_icon_palette(self._theme)

        for cat_item, cat_name, cnt, tids in self._cat_items:
            mod_sum = sum(mod_counts.get(tid, 0) for tid in tids)
            cmp_sum = sum(1 for tid in tids if cmp_counts.get(tid, 0) > 0)
            label = _format_cat_label(cat_name, cnt, mod_sum, cmp_sum)
            if cat_item.text(0) != label:
                cat_item.setText(0, label)
                cat_item.setToolTip(0, label)

        live_active = self._is_live_active()
        live_armed = self._is_live_armed() if live_active else False
        badge_changed = False
        for tbl_id, child in self._table_items.items():
            try:
                tbl = self._session.table(tbl_id)
            except KeyError:
                continue
            mod_n = mod_counts.get(tbl_id, 0)
            cmp_n = cmp_counts.get(tbl_id, 0)
            lt_state = self._table_live_state(tbl) if live_active else LiveSyncState.IDLE
            want_txt = _tree_item_label(
                tbl,
                mod_n,
                cmp_n=cmp_n,
                live_active=live_active,
                live_state=lt_state,
                live_armed=live_armed,
            )
            want_tip = _tree_item_tooltip(
                tbl,
                live_active=live_active,
                live_state=lt_state,
                mod_n=mod_n,
                cmp_n=cmp_n,
                live_armed=live_armed,
            )
            want_badge = _tree_live_badge_kind(tbl, live_active=live_active, live_state=lt_state)
            if child.data(0, LIVE_BADGE_ROLE) != want_badge:
                child.setData(0, LIVE_BADGE_ROLE, want_badge)
                badge_changed = True
            if child.toolTip(0) != want_tip:
                child.setToolTip(0, want_tip)
            if child.text(0) != want_txt:
                child.setText(0, want_txt)
                _apply_tree_item_visuals(child, tbl, mod_n, cmp_n, pal)
        if badge_changed:
            self.tree.viewport().update()

    def _populate_category_node(
        self,
        parent_item: QTreeWidgetItem | None,
        node: _CategoryTreeNode,
        depth: int,
        path_prefix: str,
        ctx: _TreeBuildContext,
    ) -> None:
        ordered_children = sorted(
            node.children.items(),
            key=lambda kv: _rank_category_name(kv[0], kv[1]),
        )
        for idx, (cat_name, child_node) in enumerate(ordered_children):
            cnt, mod_sum, cmp_sum, _hm, tids = _subtree_meta(child_node)
            if cnt == 0:
                continue
            cat_path = f"{path_prefix}/{cat_name}" if path_prefix else cat_name
            label = _format_cat_label(cat_name, cnt, mod_sum, cmp_sum)
            cat_item = QTreeWidgetItem([label])
            cat_item.setData(0, CAT_PATH_ROLE, cat_path)
            cat_item.setForeground(0, QColor(self._theme.text if depth == 0 else self._theme.soft))
            cat_item.setToolTip(0, label)
            cat_item.setFlags(cat_item.flags() & ~Qt.ItemFlag.ItemIsDragEnabled)
            if parent_item is None:
                self.tree.addTopLevelItem(cat_item)
            else:
                parent_item.addChild(cat_item)
            self._cat_items.append((cat_item, cat_name, cnt, tids))
            self._populate_category_node(cat_item, child_node, depth + 1, cat_path, ctx)
            is_dtc = "dtc" in cat_name.lower() or "diagnostic" in cat_name.lower()
            if ctx.query or ctx.mod_only or ctx.cmp_only:
                cat_item.setExpanded(True)
            elif ctx.preserve_state:
                cat_item.setExpanded(cat_path in ctx.prev_expanded)
            elif depth == 0 and not is_dtc and idx < 3:
                cat_item.setExpanded(True)

        for tbl, mod_n, cmp_n in node.tables:
            lt_state = self._table_live_state(tbl) if ctx.live_active else LiveSyncState.IDLE
            child = QTreeWidgetItem(
                [
                    _tree_item_label(
                        tbl,
                        mod_n,
                        cmp_n=cmp_n,
                        live_active=ctx.live_active,
                        live_state=lt_state,
                        live_armed=ctx.live_armed,
                    )
                ]
            )
            child.setData(0, Qt.ItemDataRole.UserRole, tbl.id)
            child.setData(
                0,
                LIVE_BADGE_ROLE,
                _tree_live_badge_kind(tbl, live_active=ctx.live_active, live_state=lt_state),
            )
            _apply_tree_item_visuals(child, tbl, mod_n, cmp_n, ctx.palette)
            child.setToolTip(
                0,
                _tree_item_tooltip(
                    tbl,
                    live_active=ctx.live_active,
                    live_state=lt_state,
                    mod_n=mod_n,
                    cmp_n=cmp_n,
                    live_armed=ctx.live_armed,
                ),
            )
            if parent_item is None:
                self.tree.addTopLevelItem(child)
            else:
                parent_item.addChild(child)
            self._table_items[tbl.id] = child

    def rebuild_tree(self) -> None:
        prev_expanded: set[str] = set()
        prev_sel_tid: str | None = None
        prev_scroll = 0
        preserve_state = self._has_user_tree_state and bool(self._cat_items)
        if preserve_state:
            prev_expanded, prev_sel_tid, prev_scroll = self._capture_tree_state()
        self.tree.clear()
        self._table_items.clear()
        self._cat_items.clear()
        if self._session is None:
            self.diff_btn.setText("Diff (0)")
            self._sync_session_info()
            return
        mod_counts = self._session.modified_table_counts()
        cmp_counts = compute_compare_counts(self._session)
        self._sync_session_info(cmp_counts)
        self._sync_diff_button(mod_counts, cmp_counts)

        query = self.search_input.text().strip().lower()
        mod_only = self.modified_only_btn.isChecked()
        cmp_only = self.compare_diff_only_btn.isChecked() and self._session.has_compare
        root_node = _build_category_hierarchy(
            self._session,
            mod_counts,
            cmp_counts,
            query,
            mod_only=mod_only,
            cmp_only=cmp_only,
            max_lvl=self.max_user_level(),
        )
        live_active = self._is_live_active()
        ctx = _TreeBuildContext(
            palette=_build_icon_palette(self._theme),
            query=query,
            mod_only=mod_only,
            cmp_only=cmp_only,
            preserve_state=preserve_state,
            prev_expanded=prev_expanded,
            live_active=live_active,
            live_armed=self._is_live_armed() if live_active else False,
        )
        self._populate_category_node(None, root_node, 0, "", ctx)
        self._has_user_tree_state = True
        if prev_sel_tid is not None and prev_sel_tid in self._table_items:
            self.tree.setCurrentItem(self._table_items[prev_sel_tid])
        if preserve_state and prev_scroll > 0:
            self.tree.verticalScrollBar().setValue(prev_scroll)

    def _can_copy_into_target(self, tbl: TableDef) -> bool:
        if self._session is None:
            return False
        return tbl.is_switch or (
            tbl.storage_type != "bloblist"
            and (tbl.is_bitwise or self._session.active_scaling(tbl.id).is_writable)
        )

    def _find_copy_sources(self, tbl: TableDef) -> list[ManagedRomSession]:
        if self._session is None or not self._can_copy_into_target(tbl):
            return []
        matches: list[ManagedRomSession] = []
        for entry in self._open_sessions:
            if entry.session is self._session:
                continue
            cand = find_matching_table(tbl, entry.session.definition)
            if cand is None:
                continue
            if cand.is_switch != tbl.is_switch or cand.is_bitwise != tbl.is_bitwise:
                continue
            if not tbl.is_switch and cand.storage_type == "bloblist":
                continue
            matches.append(entry)
        return matches

    def _open_tree_context_menu(self, pos: QPoint) -> None:
        if self._session is None:
            return
        item = self.tree.itemAt(pos)
        if item is None:
            return
        table_id = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(table_id, str) or not table_id:
            return
        try:
            tbl = self._session.table(table_id)
        except KeyError:
            return
        menu = QMenu(self)
        menu.addAction(
            "Open Parameters Group" if tbl.is_param else "Open Table",
            lambda tid=table_id: self.table_open_requested.emit(tid),
        )
        menu.addAction(
            "Table Properties & Raw Hex...",
            lambda tid=table_id: self.table_properties_requested.emit(tid),
        )
        if (
            self._session.has_compare
            and self._can_copy_into_target(tbl)
            and compare_table_availability(self._session, table_id)[0]
        ):
            menu.addAction(
                "Copy Table From Compare ROM",
                lambda tid=table_id: self.table_copy_from_compare_requested.emit(tid),
            )
        other_matches = self._find_copy_sources(tbl)
        if other_matches:
            copy_menu = menu.addMenu("Copy Table From Open ROM")
            for entry in other_matches:
                copy_menu.addAction(
                    entry.display_title(),
                    lambda sid=entry.session_id, tid=table_id: self.table_copy_from_requested.emit(
                        sid, tid
                    ),
                )
        rev_act = menu.addAction(
            "Revert Table to Stock",
            lambda tid=table_id: self.table_revert_requested.emit(tid),
        )
        rev_act.setEnabled(self._session.is_table_modified(table_id))
        addr_hex = f"0x{tbl.address:06X}"
        menu.addSeparator()
        menu.addAction(
            f"Copy Address ({addr_hex})",
            lambda a=addr_hex: QApplication.clipboard().setText(a),
        )
        if tbl.has_mirrors:
            all_text = "\n".join(tbl.mirror_summary_lines())
            menu.addAction(
                f"Copy Mirrored Addresses ({tbl.copy_count}x)",
                lambda txt=all_text: QApplication.clipboard().setText(txt),
            )
        if has_agent_plugin(self):
            menu.addSeparator()
            menu.addAction(
                "Attach to AI Chat",
                lambda tid=table_id: attach_rom_table_to_chat(self, tid),
            )
        menu.exec(self.tree.viewport().mapToGlobal(pos))


__all__ = [
    "CAT_META_ROLE",
    "CAT_PATH_ROLE",
    "LIVE_BADGE_ROLE",
    "ROM_TABLE_MIME_TYPE",
    "RomCalibrationTreeDock",
    "_DraggableRomTree",
    "_ElidedPushButton",
    "_RomTreeItemDelegate",
    "_tree_item_label",
    "_tree_item_tooltip",
    "_tree_live_badge_kind",
]
