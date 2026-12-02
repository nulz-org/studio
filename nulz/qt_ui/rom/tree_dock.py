"""ROM Calibration Tree side dock with hierarchical categories, vector type icons, and action buttons."""

from __future__ import annotations

import textwrap

from PySide6.QtCore import QMimeData, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QColor, QDrag, QMouseEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.qt_ui.icons import render_icon
from tools.can_dashboard.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens
from tools.can_dashboard.rom.engine import RomSession

ROM_TABLE_MIME_TYPE = "application/x-vq-rom-table-id"


class _DraggableRomTree(QTreeWidget):
    """Tree widget supporting drag-and-drop of calibration tables onto the 28..112 grid."""

    table_activated = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHeaderHidden(True)
        self.setIndentation(14)
        self.setIconSize(QSize(13, 13))
        self.setDragEnabled(True)
        self.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self._press_pos: QPoint | None = None
        self.itemDoubleClicked.connect(self._on_activate)

    def _on_activate(self, item: QTreeWidgetItem, _col: int) -> None:
        table_id = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(table_id, str) and table_id:
            self.table_activated.emit(table_id)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            self._press_pos is not None
            and (event.buttons() & Qt.MouseButton.LeftButton)
            and (event.position().toPoint() - self._press_pos).manhattanLength() >= 6
        ):
            item = self.currentItem()
            if item is not None:
                table_id = item.data(0, Qt.ItemDataRole.UserRole)
                if isinstance(table_id, str) and table_id:
                    drag = QDrag(self)
                    mime = QMimeData()
                    mime.setData(ROM_TABLE_MIME_TYPE, table_id.encode("utf-8"))
                    mime.setText(table_id)
                    drag.setMimeData(mime)
                    drag.exec(Qt.DropAction.CopyAction)
                    self._press_pos = None
                    return
        super().mouseMoveEvent(event)


class RomCalibrationTreeDock(QFrame):
    """Searchable hierarchical ROM calibration tree dock attached via DockRegistry."""

    table_open_requested = Signal(str)
    table_revert_requested = Signal(str)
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
        self._pack_summary: str = "No definitions loaded"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Compact 26px dock header matching prototype: ROM + ID badge + close button.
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
        layout.addWidget(head_bar)

        # Action bar: [Open .bin] [Compare] [Export]
        top_controls = QWidget(self)
        top_v = QVBoxLayout(top_controls)
        top_v.setContentsMargins(6, 6, 6, 6)
        top_v.setSpacing(5)

        quick = QHBoxLayout()
        quick.setSpacing(4)
        compact_btn_css = "padding: 0 4px; font-size: 11px;"
        self.open_btn = QPushButton("Open", top_controls)
        self.open_btn.setFixedHeight(24)
        self.open_btn.setIconSize(QSize(12, 12))
        self.open_btn.setStyleSheet(compact_btn_css)
        self.open_btn.setToolTip("Open SH7058/SH7059 ROM image (.bin)")
        self.open_btn.clicked.connect(self.open_rom_requested.emit)
        quick.addWidget(self.open_btn, 1)

        self.compare_btn = QPushButton("Compare", top_controls)
        self.compare_btn.setFixedHeight(24)
        self.compare_btn.setIconSize(QSize(12, 12))
        self.compare_btn.setStyleSheet(compact_btn_css)
        self.compare_btn.setToolTip("Load a second ROM image for comparison")
        self.compare_btn.clicked.connect(self.compare_rom_requested.emit)
        quick.addWidget(self.compare_btn, 1)

        self.export_btn = QPushButton("Export", top_controls)
        self.export_btn.setFixedHeight(24)
        self.export_btn.setIconSize(QSize(12, 12))
        self.export_btn.setStyleSheet(compact_btn_css)
        self.export_btn.setProperty("accent", "true")
        self.export_btn.setToolTip("Export modified ROM image with recalculated checksums")
        self.export_btn.clicked.connect(self.export_rom_requested.emit)
        quick.addWidget(self.export_btn, 1)
        top_v.addLayout(quick)

        # Search + Mod filter button (exact matched 24px height).
        search_row = QHBoxLayout()
        search_row.setSpacing(4)
        self.search_input = QLineEdit(top_controls)
        self.search_input.setFixedHeight(24)
        self.search_input.setPlaceholderText("Find map or parameter")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.rebuild_tree)
        search_row.addWidget(self.search_input, 1)

        self.modified_only_btn = QPushButton("Mod", top_controls)
        self.modified_only_btn.setCheckable(True)
        self.modified_only_btn.setFixedHeight(24)
        self.modified_only_btn.setToolTip("Show modified tables only")
        self.modified_only_btn.toggled.connect(self._on_mod_toggled)
        search_row.addWidget(self.modified_only_btn)
        top_v.addLayout(search_row)

        self.info_label = QLabel(self._pack_summary, top_controls)
        self.info_label.setProperty("role", "muted")
        self.info_label.setWordWrap(True)
        top_v.addWidget(self.info_label)
        layout.addWidget(top_controls)

        self.tree = _DraggableRomTree(self)
        self.tree.table_activated.connect(self.table_open_requested.emit)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._open_tree_context_menu)
        layout.addWidget(self.tree, 1)

        # Prototype footer strip: [Diff (N)] [Defs...] [Info]
        foot = QWidget(self)
        foot.setObjectName("RomTreeFoot")
        footer_row = QHBoxLayout(foot)
        footer_row.setContentsMargins(6, 5, 6, 5)
        footer_row.setSpacing(4)

        self.diff_btn = QPushButton("Diff (0)", foot)
        self.diff_btn.setFixedHeight(24)
        self.diff_btn.setIconSize(QSize(12, 12))
        self.diff_btn.setToolTip("Open ROM Diff Summary")
        self.diff_btn.clicked.connect(self.diff_requested.emit)
        footer_row.addWidget(self.diff_btn, 1)

        self.defs_btn = QPushButton("Defs", foot)
        self.defs_btn.setFixedHeight(24)
        self.defs_btn.setIconSize(QSize(12, 12))
        self.defs_btn.setToolTip("Load ROM definition pack (.json / .zip)")
        self.defs_btn.clicked.connect(self.load_defs_requested.emit)
        footer_row.addWidget(self.defs_btn)

        self.info_btn = QPushButton("Info", foot)
        self.info_btn.setFixedHeight(24)
        self.info_btn.setIconSize(QSize(12, 12))
        self.info_btn.setToolTip("Show ROM identity and checksum details")
        self.info_btn.clicked.connect(self.info_requested.emit)
        footer_row.addWidget(self.info_btn)
        layout.addWidget(foot)

        self.set_theme(DARK_THEME)
        self._sync_buttons()

    def _on_mod_toggled(self, checked: bool) -> None:
        t = self._theme
        if checked:
            self.modified_only_btn.setStyleSheet(
                f"color: {t.amber}; border: 1px solid {t.amber}; padding: 0 8px; "
                f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600;"
            )
        else:
            self.modified_only_btn.setStyleSheet(
                f"color: {t.muted}; padding: 0 8px; "
                f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600;"
            )
        self.rebuild_tree()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.close_btn.setIcon(render_icon("close", theme.soft, 11))
        self.open_btn.setIcon(render_icon("folderOpen", theme.soft, 12))
        self.compare_btn.setIcon(render_icon("compare", theme.soft, 12))
        self.export_btn.setIcon(render_icon("export", theme.cyan, 12))
        self.diff_btn.setIcon(render_icon("diff", theme.soft, 12))
        self.defs_btn.setIcon(render_icon("defs", theme.soft, 12))
        self.info_btn.setIcon(render_icon("info", theme.soft, 12))
        self._update_id_badge_style()
        self._on_mod_toggled(self.modified_only_btn.isChecked())

    def _update_id_badge_style(self) -> None:
        t = self._theme
        has_rom = self._session is not None
        col = t.cyan if has_rom else t.muted
        border = t.cyan if has_rom else t.line
        self.rom_id_badge.setStyleSheet(
            f"color: {col}; border: 1px solid {border}; border-radius: 3px; "
            f"padding: 0px 6px; font-family: {MONO_CSS}; font-size: 10px; font-weight: 700;"
        )

    def set_pack_summary(self, summary: str) -> None:
        self._pack_summary = summary
        if self._session is None:
            self.info_label.setText(summary)
            self.info_label.show()

    def set_session(self, session: RomSession | None) -> None:
        self._session = session
        self._sync_buttons()
        self._update_id_badge_style()
        self.rebuild_tree()

    def _sync_buttons(self) -> None:
        has_rom = self._session is not None
        self.compare_btn.setEnabled(has_rom)
        self.export_btn.setEnabled(has_rom)
        self.diff_btn.setEnabled(has_rom)
        self.info_btn.setEnabled(has_rom)

    def rebuild_tree(self) -> None:
        self.tree.clear()
        t = self._theme
        if self._session is None:
            self.rom_id_badge.setText("NONE")
            self.diff_btn.setText("Diff (0)")
            self.info_label.setText(self._pack_summary)
            self.info_label.show()
            return
        rid = self._session.definition.rom_id
        self.rom_id_badge.setText(rid.xmlid)
        mod_counts = self._session.modified_table_counts()
        total_mod = sum(mod_counts.values())
        self.diff_btn.setText(f"Diff ({total_mod})")
        if self._session.compare_bytes is not None and self._session.compare_path is not None:
            self.info_label.setText(f"Compare: {self._session.compare_path.name}")
            self.info_label.show()
        else:
            self.info_label.hide()

        query = self.search_input.text().strip().lower()
        mod_only = self.modified_only_btn.isChecked()

        # Build a nested hierarchy by splitting category paths on " / ".
        root_node: dict = {"children": {}, "tables": []}
        for tbl in self._session.definition.tables:
            mod_n = mod_counts.get(tbl.id, 0)
            if mod_only and mod_n == 0:
                continue
            if query and query not in tbl.name.lower() and query not in tbl.category.lower():
                continue
            parts = [p.strip() for p in (tbl.category or "General").split("/") if p.strip()]
            if not parts:
                parts = ["General"]
            node = root_node
            for part in parts:
                node = node["children"].setdefault(part, {"children": {}, "tables": []})
            node["tables"].append((tbl, mod_n))

        c_3d = QColor(t.cyan)
        c_2d = QColor(t.green)
        c_cfg = QColor(t.soft)
        c_mod = QColor(t.amber)
        ico_3d = render_icon("grid3d", t.cyan, 13)
        ico_2d = render_icon("curve2d", t.green, 13)
        ico_cfg = render_icon("param", t.soft, 13)
        ico_3d_mod = render_icon("grid3d", t.amber, 13)
        ico_2d_mod = render_icon("curve2d", t.amber, 13)
        ico_cfg_mod = render_icon("param", t.amber, 13)

        def _subtree_counts(node: dict) -> tuple[int, int, bool]:
            total = len(node["tables"])
            mods = sum(m for _tbl, m in node["tables"])
            has_maps = any(tbl.is_3d or tbl.is_2d for tbl, _m in node["tables"])
            for child_node in node["children"].values():
                ct, cm, chm = _subtree_counts(child_node)
                total += ct
                mods += cm
                has_maps = has_maps or chm
            return total, mods, has_maps

        def _rank_name(name: str, node: dict) -> tuple[int, str]:
            low = name.lower()
            if "dtc" in low or "diagnostic" in low:
                return (3, name)
            _ct, _cm, has_maps = _subtree_counts(node)
            if has_maps:
                for prio, kw in enumerate(
                    ("ignition", "fuel", "variable valve", "cvtc", "vvel", "electronic throttle", "idle", "limiters", "torque", "maf", "airflow")
                ):
                    if kw in low:
                        return (0, f"{prio:02d}_{name}")
                return (1, name)
            return (2, name)

        def _populate(parent_item: QTreeWidgetItem | None, node: dict, depth: int) -> None:
            ordered_children = sorted(
                node["children"].items(),
                key=lambda kv: _rank_name(kv[0], kv[1]),
            )
            for idx, (cat_name, child_node) in enumerate(ordered_children):
                cnt, mod_sum, _hm = _subtree_counts(child_node)
                if cnt == 0:
                    continue
                label = f"{cat_name} ({cnt})" + (f"  *{mod_sum}" if mod_sum else "")
                cat_item = QTreeWidgetItem([label])
                cat_item.setForeground(0, QColor(t.text if depth == 0 else t.soft))
                cat_item.setToolTip(0, label)
                cat_item.setFlags(cat_item.flags() & ~Qt.ItemFlag.ItemIsDragEnabled)
                if parent_item is None:
                    self.tree.addTopLevelItem(cat_item)
                else:
                    parent_item.addChild(cat_item)
                _populate(cat_item, child_node, depth + 1)
                is_dtc = "dtc" in cat_name.lower() or "diagnostic" in cat_name.lower()
                if query or mod_only or (depth == 0 and not is_dtc and idx < 3):
                    cat_item.setExpanded(True)

            for tbl, mod_n in node["tables"]:
                star = f"  *{mod_n}" if mod_n else ""
                child = QTreeWidgetItem([f"{tbl.name}{star}"])
                child.setData(0, Qt.ItemDataRole.UserRole, tbl.id)
                if tbl.is_3d:
                    child.setIcon(0, ico_3d_mod if mod_n else ico_3d)
                    child.setForeground(0, c_mod if mod_n else c_3d)
                elif tbl.is_2d:
                    child.setIcon(0, ico_2d_mod if mod_n else ico_2d)
                    child.setForeground(0, c_mod if mod_n else c_2d)
                else:
                    child.setIcon(0, ico_cfg_mod if mod_n else ico_cfg)
                    child.setForeground(0, c_mod if mod_n else c_cfg)
                tip_parts = [f"{tbl.name} ({tbl.type})"]
                if tbl.description:
                    tip_parts.append(textwrap.fill(tbl.description, width=68))
                child.setToolTip(0, "\n".join(tip_parts))
                if parent_item is None:
                    self.tree.addTopLevelItem(child)
                else:
                    parent_item.addChild(child)

        _populate(None, root_node, 0)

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
        rev_act = menu.addAction(
            "Revert Table to Stock",
            lambda tid=table_id: self.table_revert_requested.emit(tid),
        )
        rev_act.setEnabled(self._session.is_table_modified(table_id))
        raw_addr = getattr(tbl, "address", None)
        if isinstance(raw_addr, int):
            addr_hex = f"0x{raw_addr:06X}"
            menu.addSeparator()
            menu.addAction(
                f"Copy Address ({addr_hex})",
                lambda a=addr_hex: QApplication.clipboard().setText(a),
            )
        menu.exec(self.tree.viewport().mapToGlobal(pos))
