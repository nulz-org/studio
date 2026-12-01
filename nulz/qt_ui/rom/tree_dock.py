"""ROM Calibration Tree side dock matching the prototype's compact dock layout."""

from __future__ import annotations

from PySide6.QtCore import QMimeData, QPoint, Qt, Signal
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
        self.setIndentation(12)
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
    """Searchable ROM calibration tree dock attached via DockRegistry."""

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

        # Prototype 23px dock header: ROM + ID badge + close button.
        head_bar = QWidget(self)
        head_bar.setObjectName("WidgetHead")
        head_bar.setFixedHeight(23)
        header = QHBoxLayout(head_bar)
        header.setContentsMargins(9, 0, 4, 0)
        header.setSpacing(6)

        title = QLabel("ROM", head_bar)
        title.setStyleSheet("font-weight: 700; font-size: 12px;")
        header.addWidget(title)

        self.rom_id_badge = QLabel("NONE", head_bar)
        header.addWidget(self.rom_id_badge)
        header.addStretch(1)

        self.close_btn = QPushButton(head_bar)
        self.close_btn.setObjectName("DockCloseBtn")
        self.close_btn.setFixedSize(20, 18)
        self.close_btn.setToolTip("Hide ROM Calibration Tree (Alt+M)")
        self.close_btn.clicked.connect(self.close_requested.emit)
        header.addWidget(self.close_btn)
        layout.addWidget(head_bar)

        # Action bar: [Open .bin] [Compare] [Export]
        top_controls = QWidget(self)
        top_v = QVBoxLayout(top_controls)
        top_v.setContentsMargins(6, 6, 6, 6)
        top_v.setSpacing(5)

        quick = QHBoxLayout()
        quick.setSpacing(4)
        self.open_btn = QPushButton("Open .bin", top_controls)
        self.open_btn.setFixedHeight(24)
        self.open_btn.clicked.connect(self.open_rom_requested.emit)
        quick.addWidget(self.open_btn, 1)

        self.compare_btn = QPushButton("Compare", top_controls)
        self.compare_btn.setFixedHeight(24)
        self.compare_btn.clicked.connect(self.compare_rom_requested.emit)
        quick.addWidget(self.compare_btn, 1)

        self.export_btn = QPushButton("Export", top_controls)
        self.export_btn.setFixedHeight(24)
        self.export_btn.setProperty("accent", "true")
        self.export_btn.clicked.connect(self.export_rom_requested.emit)
        quick.addWidget(self.export_btn, 1)
        top_v.addLayout(quick)

        # Search + Mod filter button (exact prototype rom-tree-search).
        search_row = QHBoxLayout()
        search_row.setSpacing(4)
        self.search_input = QLineEdit(top_controls)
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
        self.diff_btn.setFixedHeight(23)
        self.diff_btn.clicked.connect(self.diff_requested.emit)
        footer_row.addWidget(self.diff_btn, 1)

        self.defs_btn = QPushButton("Defs...", foot)
        self.defs_btn.setFixedHeight(23)
        self.defs_btn.clicked.connect(self.load_defs_requested.emit)
        footer_row.addWidget(self.defs_btn)

        self.info_btn = QPushButton("Info", foot)
        self.info_btn.setFixedHeight(23)
        self.info_btn.clicked.connect(self.info_requested.emit)
        footer_row.addWidget(self.info_btn)
        layout.addWidget(foot)

        self.set_theme(DARK_THEME)
        self._sync_buttons()

    def _on_mod_toggled(self, checked: bool) -> None:
        t = self._theme
        if checked:
            self.modified_only_btn.setStyleSheet(
                f"color: {t.amber}; border: 1px solid {t.amber}; font-family: {MONO_CSS}; font-size: 11px; font-weight: 600;"
            )
        else:
            self.modified_only_btn.setStyleSheet(
                f"color: {t.muted}; font-family: {MONO_CSS}; font-size: 11px; font-weight: 600;"
            )
        self.rebuild_tree()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.close_btn.setIcon(render_icon("close", theme.soft, 11))
        self._update_id_badge_style()
        self._on_mod_toggled(self.modified_only_btn.isChecked())

    def _update_id_badge_style(self) -> None:
        t = self._theme
        has_rom = self._session is not None
        col = t.cyan if has_rom else t.muted
        border = t.cyan if has_rom else t.line
        self.rom_id_badge.setStyleSheet(
            f"color: {col}; border: 1px solid {border}; border-radius: 2px; "
            f"padding: 1px 5px; font-family: {MONO_CSS}; font-size: 10px; font-weight: 700;"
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
        grouped: dict[str, list] = {}
        for tbl in self._session.definition.tables:
            mod_n = mod_counts.get(tbl.id, 0)
            if mod_only and mod_n == 0:
                continue
            if query and query not in tbl.name.lower() and query not in tbl.category.lower():
                continue
            grouped.setdefault(tbl.category, []).append((tbl, mod_n))

        c_3d = QColor(t.cyan)
        c_2d = QColor(t.green)
        c_cfg = QColor(t.soft)
        c_mod = QColor(t.amber)

        def _cat_rank(item: tuple[str, list]) -> tuple[int, str]:
            cat_name, entries = item
            low = cat_name.lower()
            if "dtc" in low or "diagnostic" in low:
                return (3, cat_name)
            has_maps = any(tbl.is_3d or tbl.is_2d for tbl, _m in entries)
            if has_maps:
                for prio, kw in enumerate(("ignition", "fuel", "cvtc", "vvel", "idle", "throttle", "maf", "airflow")):
                    if kw in low:
                        return (0, f"{prio:02d}_{cat_name}")
                return (1, cat_name)
            return (2, cat_name)

        ordered = sorted(grouped.items(), key=_cat_rank)
        for idx, (category, entries) in enumerate(ordered):
            cat_mod = sum(n for _t, n in entries)
            cat_label = f"{category} ({len(entries)})" + (f"  *{cat_mod}" if cat_mod else "")
            cat_item = QTreeWidgetItem([cat_label])
            cat_item.setForeground(0, QColor(t.soft))
            cat_item.setFlags(cat_item.flags() & ~Qt.ItemFlag.ItemIsDragEnabled)
            for tbl, mod_n in entries:
                badge = "3D" if tbl.is_3d else ("2D" if tbl.is_2d else "CFG")
                star = f"  *{mod_n}" if mod_n else ""
                child = QTreeWidgetItem([f"[{badge}]  {tbl.name}{star}"])
                child.setData(0, Qt.ItemDataRole.UserRole, tbl.id)
                if mod_n:
                    child.setForeground(0, c_mod)
                elif tbl.is_3d:
                    child.setForeground(0, c_3d)
                elif tbl.is_2d:
                    child.setForeground(0, c_2d)
                else:
                    child.setForeground(0, c_cfg)
                if tbl.description:
                    child.setToolTip(0, tbl.description)
                cat_item.addChild(child)
            self.tree.addTopLevelItem(cat_item)
            is_dtc = "dtc" in category.lower() or "diagnostic" in category.lower()
            if query or mod_only or (not is_dtc and idx < 4):
                cat_item.setExpanded(True)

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
            "Open Parameters Panel" if tbl.is_param else "Open Table",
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
