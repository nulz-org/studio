"""ROM Calibration Tree side dock with category grouping, search, modified filter, and D&D."""

from __future__ import annotations

from PySide6.QtCore import QMimeData, QPoint, Qt, Signal
from PySide6.QtGui import QDrag, QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.qt_ui.icons import render_icon
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens
from tools.can_dashboard.rom.engine import RomSession

ROM_TABLE_MIME_TYPE = "application/x-vq-rom-table-id"


class _DraggableRomTree(QTreeWidget):
    """Tree widget supporting drag-and-drop of calibration tables onto the 28..112 grid."""

    table_activated = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setHeaderHidden(True)
        self.setIndentation(14)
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
    load_defs_requested = Signal()
    open_rom_requested = Signal()
    compare_rom_requested = Signal()
    export_rom_requested = Signal()
    open_params_requested = Signal()
    close_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("RomCalibrationTreeDock")
        self._theme: ThemeTokens = DARK_THEME
        self._session: RomSession | None = None
        self._pack_summary: str = "No definitions loaded"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(6)
        title = QLabel("ROM Calibration")
        title.setStyleSheet("font-weight: 600; font-size: 13px;")
        header.addWidget(title)
        header.addStretch(1)

        self.close_btn = QPushButton()
        self.close_btn.setFixedSize(24, 24)
        self.close_btn.setToolTip("Hide ROM Calibration Tree (Alt+M)")
        self.close_btn.clicked.connect(self.close_requested.emit)
        header.addWidget(self.close_btn)
        layout.addLayout(header)

        # Quick ROM actions bar.
        quick = QHBoxLayout()
        quick.setSpacing(4)
        self.open_btn = QPushButton("Open .bin", self)
        self.open_btn.clicked.connect(self.open_rom_requested.emit)
        quick.addWidget(self.open_btn)

        self.compare_btn = QPushButton("Compare", self)
        self.compare_btn.clicked.connect(self.compare_rom_requested.emit)
        quick.addWidget(self.compare_btn)

        self.export_btn = QPushButton("Export", self)
        self.export_btn.clicked.connect(self.export_rom_requested.emit)
        quick.addWidget(self.export_btn)
        layout.addLayout(quick)

        self.info_label = QLabel(self._pack_summary, self)
        self.info_label.setProperty("role", "muted")
        self.info_label.setWordWrap(True)
        layout.addWidget(self.info_label)

        # Search + modified-only (*) filter.
        search_row = QHBoxLayout()
        search_row.setSpacing(4)
        self.search_input = QLineEdit(self)
        self.search_input.setPlaceholderText("Search tables or categories...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.rebuild_tree)
        search_row.addWidget(self.search_input, 1)

        self.modified_only_btn = QToolButton(self)
        self.modified_only_btn.setText("*")
        self.modified_only_btn.setCheckable(True)
        self.modified_only_btn.setFixedSize(26, 26)
        self.modified_only_btn.setToolTip("Show modified tables only")
        self.modified_only_btn.toggled.connect(self.rebuild_tree)
        search_row.addWidget(self.modified_only_btn)
        layout.addLayout(search_row)

        self.tree = _DraggableRomTree(self)
        self.tree.table_activated.connect(self.table_open_requested.emit)
        layout.addWidget(self.tree, 1)

        footer_row = QHBoxLayout()
        footer_row.setSpacing(4)
        self.defs_btn = QPushButton("Load Defs...", self)
        self.defs_btn.clicked.connect(self.load_defs_requested.emit)
        footer_row.addWidget(self.defs_btn)

        self.params_btn = QPushButton("Parameters", self)
        self.params_btn.clicked.connect(self.open_params_requested.emit)
        footer_row.addWidget(self.params_btn)
        layout.addLayout(footer_row)

        self.set_theme(DARK_THEME)
        self._sync_buttons()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.close_btn.setIcon(render_icon("close", theme.soft, 12))

    def set_pack_summary(self, summary: str) -> None:
        self._pack_summary = summary
        if self._session is None:
            self.info_label.setText(summary)

    def set_session(self, session: RomSession | None) -> None:
        self._session = session
        self._sync_buttons()
        self.rebuild_tree()

    def _sync_buttons(self) -> None:
        has_rom = self._session is not None
        self.compare_btn.setEnabled(has_rom)
        self.export_btn.setEnabled(has_rom)
        self.params_btn.setEnabled(has_rom)

    def rebuild_tree(self) -> None:
        self.tree.clear()
        if self._session is None:
            self.info_label.setText(self._pack_summary)
            return
        rid = self._session.definition.rom_id
        mod_counts = self._session.modified_table_counts()
        total_mod = sum(mod_counts.values())
        cmp_note = (
            f" · CMP:{self._session.compare_path.name}"
            if self._session.compare_bytes is not None and self._session.compare_path is not None
            else ""
        )
        self.info_label.setText(
            f"{rid.xmlid} ({rid.memmodel}) · {len(self._session.definition.tables)} tables"
            f"{f' · *{total_mod}' if total_mod else ''}{cmp_note}"
        )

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

        for category, entries in grouped.items():
            cat_mod = sum(n for _t, n in entries)
            cat_label = f"{category} ({len(entries)})" + (f" [*{cat_mod}]" if cat_mod else "")
            cat_item = QTreeWidgetItem([cat_label])
            cat_item.setFlags(cat_item.flags() & ~Qt.ItemFlag.ItemIsDragEnabled)
            for tbl, mod_n in entries:
                badge = "3D" if tbl.is_3d else ("2D" if tbl.is_2d else "PRM")
                star = f" [*{mod_n}]" if mod_n else ""
                child = QTreeWidgetItem([f"[{badge}] {tbl.name}{star}"])
                child.setData(0, Qt.ItemDataRole.UserRole, tbl.id)
                if tbl.description:
                    child.setToolTip(0, tbl.description)
                cat_item.addChild(child)
            self.tree.addTopLevelItem(cat_item)
            if query or mod_only:
                cat_item.setExpanded(True)
