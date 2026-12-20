"""ROM Calibration Tree side dock with hierarchical categories, vector type icons, and action buttons."""

from __future__ import annotations

import textwrap
from typing import Any, Callable

from PySide6.QtCore import QMimeData, QPoint, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDrag,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPalette,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px
from nulz.rom.engine import RomSession
from nulz.rom.live_tuning import LiveSyncState
from nulz.rom.manager import ManagedRomSession, find_matching_table

ROM_TABLE_MIME_TYPE = "application/x-nulz-rom-table-id"
CAT_PATH_ROLE = Qt.ItemDataRole.UserRole + 2
CAT_META_ROLE = Qt.ItemDataRole.UserRole + 3
LIVE_BADGE_ROLE = Qt.ItemDataRole.UserRole + 4


def _tree_live_badge_kind(
    tbl,
    *,
    rom_has_live_tuning: bool = False,
    live_state: LiveSyncState = LiveSyncState.IDLE,
) -> str:
    """Return compact QPainter badge kind for live-tunable tree items, or ``''`` for flash-only."""
    if not rom_has_live_tuning:
        return ""
    if tbl.live_tuning is None or not tbl.live_tuning.is_live_tunable:
        return ""
    if live_state == LiveSyncState.FAILED:
        return "failed"
    if live_state == LiveSyncState.PENDING:
        return "pending"
    if live_state == LiveSyncState.SYNCED:
        return "synced"
    return "live"


def _tree_item_label(
    tbl,
    mod_n: int,
    *,
    rom_has_live_tuning: bool = False,
    live_state: LiveSyncState = LiveSyncState.IDLE,
    live_armed: bool = False,
) -> str:
    sync_tag = (
        f" [{tbl.copy_count}x]"
        if tbl.mirrors
        else (" [sync]" if tbl.has_mirrors else "")
    )
    lt_tag = ""
    if rom_has_live_tuning:
        is_live = bool(tbl.live_tuning is not None and tbl.live_tuning.is_live_tunable)
        if is_live:
            if live_state == LiveSyncState.FAILED:
                lt_tag = " [FAILED]"
            elif live_state == LiveSyncState.PENDING:
                lt_tag = " [PENDING]"
            elif live_state == LiveSyncState.SYNCED:
                lt_tag = " [SYNCED]"
        elif (live_armed and mod_n > 0) or live_state == LiveSyncState.FAILED:
            lt_tag = " [LOCAL]"
    star = f"  *{mod_n}" if mod_n else ""
    return f"{tbl.name}{sync_tag}{lt_tag}{star}"


def _tree_item_tooltip(
    tbl,
    *,
    rom_has_live_tuning: bool = False,
    live_state: LiveSyncState = LiveSyncState.IDLE,
    mod_n: int = 0,
    live_armed: bool = False,
) -> str:
    tip_parts = [f"{tbl.name} ({tbl.type})"]
    if rom_has_live_tuning:
        if tbl.live_tuning is not None and tbl.live_tuning.is_live_tunable:
            st_sfx = (
                f" \u00b7 {live_state.value.upper()}"
                if live_state != LiveSyncState.IDLE
                else ""
            )
            tip_parts.append(
                f"Live Tuning: LIVE ({tbl.live_tuning.capability}){st_sfx}"
            )
        else:
            st_sfx = (
                " \u00b7 LOCAL ONLY"
                if ((live_armed and mod_n > 0) or live_state == LiveSyncState.FAILED)
                else ""
            )
            tip_parts.append(f"Live Tuning: FLASH-ONLY (requires ROM flash){st_sfx}")
    if tbl.has_mirrors:
        tip_parts.extend(tbl.mirror_summary_lines())
    if tbl.description:
        tip_parts.append(textwrap.fill(tbl.description, width=68))
    return "\n".join(tip_parts)


class _RomTreeItemDelegate(QStyledItemDelegate):
    """Paints a compact QPainter lightning icon on live-tunable ROM tree items."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme: ThemeTokens = DARK_THEME

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme

    def _badge_color(self, kind: str) -> QColor:
        t = self._theme
        if kind == "synced":
            return QColor("#22c55e" if t.is_dark else "#15803d")
        if kind == "pending":
            return QColor("#f59e0b" if t.is_dark else "#b45309")
        if kind == "failed":
            return QColor("#ef4444" if t.is_dark else "#dc2626")
        return QColor(t.cyan)

    @staticmethod
    def _badge_width() -> int:
        return max(14, scaled_px(16))

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:
        size = super().sizeHint(option, index)
        badge = index.data(LIVE_BADGE_ROLE)
        if isinstance(badge, str) and badge:
            return QSize(size.width() + self._badge_width(), size.height())
        return size

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        badge = index.data(LIVE_BADGE_ROLE)
        if not isinstance(badge, str) or not badge:
            super().paint(painter, option, index)
            return

        badge_w = self._badge_width()
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = opt.widget.style() if opt.widget is not None else QApplication.style()

        bg_opt = QStyleOptionViewItem(opt)
        bg_opt.text = ""
        bg_opt.icon = QIcon()
        bg_opt.features &= ~(
            QStyleOptionViewItem.ViewItemFeature.HasDisplay
            | QStyleOptionViewItem.ViewItemFeature.HasDecoration
        )
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, bg_opt, painter, opt.widget)

        text_opt = QStyleOptionViewItem(opt)
        text_opt.rect = option.rect.adjusted(0, 0, -badge_w, 0)
        text_opt.state &= ~(
            QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_HasFocus
        )
        text_opt.backgroundBrush = QBrush(Qt.BrushStyle.NoBrush)
        pal = QPalette(text_opt.palette)
        pal.setColor(QPalette.ColorRole.Highlight, QColor(0, 0, 0, 0))
        pal.setBrush(QPalette.ColorRole.Highlight, QBrush(Qt.BrushStyle.NoBrush))
        text_opt.palette = pal
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, text_opt, painter, opt.widget)

        # Draw crisp compact lightning-bolt indicator in the reserved right strip.
        bx = float(option.rect.right() - badge_w + 1)
        by = float(option.rect.top())
        bh = float(option.rect.height())
        cx = bx + badge_w * 0.5
        cy = by + bh * 0.5
        s = max(4.0, min(5.5, bh * 0.28))
        bolt = QPolygonF([
            QPointF(cx + s * 0.12, cy - s * 0.95),
            QPointF(cx - s * 0.62, cy + s * 0.08),
            QPointF(cx - s * 0.04, cy + s * 0.08),
            QPointF(cx - s * 0.22, cy + s * 0.95),
            QPointF(cx + s * 0.62, cy - s * 0.12),
            QPointF(cx + s * 0.04, cy - s * 0.12),
        ])
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._badge_color(badge))
        painter.drawPolygon(bolt)
        painter.restore()


class _ElidedPushButton(QPushButton):
    """Push button that elides its label with '...' instead of hard-clipping when narrowed."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self._full_text: str = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setText(text)

    def fullText(self) -> str:
        return self._full_text

    def setText(self, text: str) -> None:  # type: ignore[override]
        self._full_text = str(text)
        self._apply_elided()

    def setIcon(self, icon) -> None:  # type: ignore[override]
        super().setIcon(icon)
        self._apply_elided()

    def _apply_elided(self) -> None:
        icon_reserve = (self.iconSize().width() + 5) if not self.icon().isNull() else 0
        avail = max(12, self.width() - icon_reserve - 10)
        elided = self.fontMetrics().elidedText(
            self._full_text, Qt.TextElideMode.ElideRight, avail
        )
        if super().text() != elided:
            super().setText(elided)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_elided()


class _DraggableRomTree(QTreeWidget):
    """Tree widget supporting drag-and-drop and keyboard Enter activation of calibration tables."""

    table_activated = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.StyledPanel)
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

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            item = self.currentItem()
            if item is not None:
                table_id = item.data(0, Qt.ItemDataRole.UserRole)
                if isinstance(table_id, str) and table_id:
                    self.table_activated.emit(table_id)
                elif item.childCount() > 0:
                    item.setExpanded(not item.isExpanded())
                event.accept()
                return
        super().keyPressEvent(event)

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
    table_properties_requested = Signal(str)
    table_copy_from_requested = Signal(str, str)  # (source_session_id, target_table_id)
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
        self._get_live_tuning: Callable[[], Any | None] | None = None
        self._open_sessions: tuple[ManagedRomSession, ...] = ()
        self._active_session_id: str | None = None
        self._pack_summary: str = "No definitions loaded"
        self._table_items: dict[str, QTreeWidgetItem] = {}
        self._cat_items: list[tuple[QTreeWidgetItem, str, int, list[str]]] = []
        self._has_user_tree_state: bool = False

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
        # Hidden when hosted inside a PySide6-QtAds CDockWidget (which provides native title, Pin, Float, Close).
        head_bar.hide()
        layout.addWidget(head_bar)

        # Action bar: [Open .bin] [Compare] [Export]
        top_controls = QWidget(self)
        top_v = QVBoxLayout(top_controls)
        top_v.setContentsMargins(6, 6, 6, 6)
        top_v.setSpacing(5)

        quick = QHBoxLayout()
        quick.setSpacing(4)
        self.open_btn = _ElidedPushButton("Open", top_controls)
        self.open_btn.setIconSize(QSize(13, 13))
        self.open_btn.setFixedHeight(26)
        self.open_btn.setToolTip("Open ECU ROM image (.bin)")
        self.open_btn.clicked.connect(self.open_rom_requested.emit)
        quick.addWidget(self.open_btn, 3)

        self.compare_btn = _ElidedPushButton("Compare", top_controls)
        self.compare_btn.setIconSize(QSize(13, 13))
        self.compare_btn.setFixedHeight(26)
        self.compare_btn.setToolTip("Compare active ROM against another open ROM or .bin image")
        self.compare_btn.clicked.connect(self.compare_rom_requested.emit)
        quick.addWidget(self.compare_btn, 4)

        self.export_btn = _ElidedPushButton("Export", top_controls)
        self.export_btn.setIconSize(QSize(13, 13))
        self.export_btn.setFixedHeight(26)
        self.export_btn.setToolTip("Export modified ROM image (.bin)")
        self.export_btn.clicked.connect(self.export_rom_requested.emit)
        quick.addWidget(self.export_btn, 3)
        top_v.addLayout(quick)

        # Multi-ROM active session selector (visible whenever 1+ ROMs are open).
        self._rom_bar = QWidget(top_controls)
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
        self.close_rom_btn.setStyleSheet(
            "padding: 0px; min-height: 0px; font-weight: 600;"
        )
        self.close_rom_btn.setToolTip("Close active ROM")
        self.close_rom_btn.clicked.connect(self._on_close_rom_clicked)
        rom_bar_l.addWidget(self.close_rom_btn)
        self._rom_bar.hide()
        top_v.addWidget(self._rom_bar)

        # Search + User Level (1..5) + Mod filter button.
        search_row = QHBoxLayout()
        search_row.setSpacing(4)
        self.search_input = QLineEdit(top_controls)
        self.search_input.setFixedHeight(26)
        self.search_input.setPlaceholderText("Filter maps...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.rebuild_tree)
        search_row.addWidget(self.search_input, 1)

        self.user_level_combo = QComboBox(top_controls)
        self.user_level_combo.setFixedHeight(26)
        self.user_level_combo.setFixedWidth(scaled_px(60))
        self.user_level_combo.setToolTip("Max User Level filter (1 = Beginner .. 5 = Debug/All)")
        for lvl in range(1, 6):
            self.user_level_combo.addItem(f"L{lvl}", lvl)
        self.user_level_combo.setCurrentIndex(4)  # L5 = show all levels by default
        self.user_level_combo.currentIndexChanged.connect(self.rebuild_tree)
        search_row.addWidget(self.user_level_combo)

        self.modified_only_btn = QPushButton("Mod", top_controls)
        self.modified_only_btn.setCheckable(True)
        self.modified_only_btn.setFixedHeight(26)
        self.modified_only_btn.setFixedWidth(scaled_px(48))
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
        self._tree_delegate = _RomTreeItemDelegate(self.tree)
        self.tree.setItemDelegate(self._tree_delegate)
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
        layout.addWidget(foot)

        self.set_theme(DARK_THEME)
        self._sync_buttons()

    def _on_mod_toggled(self, checked: bool) -> None:
        t = self._theme
        self.modified_only_btn.setFixedHeight(scaled_px(26))
        self.modified_only_btn.setFixedWidth(scaled_px(48))
        self.modified_only_btn.setStyleSheet(
            f"color: {t.amber}; font-weight: 600;" if checked else ""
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
        self._on_mod_toggled(self.modified_only_btn.isChecked())
        self.tree.viewport().update()

    def _update_id_badge_style(self) -> None:
        t = self._theme
        has_rom = self._session is not None
        col = t.cyan if has_rom else t.muted
        border = t.cyan if has_rom else t.line
        self.rom_id_badge.setStyleSheet(
            f"color: {col}; border: 1px solid {border}; border-radius: 3px; "
            f"padding: 0px 6px; font-family: {MONO_CSS}; font-size: {scaled_px(10)}px; font-weight: 700;"
        )

    def set_pack_summary(self, summary: str) -> None:
        self._pack_summary = summary
        if self._session is None:
            self.info_label.setText(summary)
            self.info_label.show()

    def set_live_tuning_getter(
        self, getter: Callable[[], Any | None] | None
    ) -> None:
        self._get_live_tuning = getter
        self.refresh_live_state()

    def _is_live_armed(self) -> bool:
        if self._get_live_tuning is None or self._session is None:
            return False
        mgr = self._get_live_tuning()
        return bool(mgr is not None and mgr.session is self._session and mgr.armed)

    def _table_live_state(self, tbl: Any) -> LiveSyncState:
        if self._get_live_tuning is None or self._session is None:
            return LiveSyncState.IDLE
        mgr = self._get_live_tuning()
        if mgr is None or mgr.session is not self._session:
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
        self.rom_selector.blockSignals(True)
        try:
            self.rom_selector.clear()
            sel_idx = -1
            for idx, entry in enumerate(self._open_sessions):
                self.rom_selector.addItem(entry.display_title(), entry.session_id)
                if entry.session_id == active_session_id:
                    sel_idx = idx
            if sel_idx >= 0:
                self.rom_selector.setCurrentIndex(sel_idx)
        finally:
            self.rom_selector.blockSignals(False)
        self._rom_bar.setVisible(len(self._open_sessions) > 0)
        self.close_rom_btn.setEnabled(active_session_id is not None)

    def _on_rom_selector_changed(self, idx: int) -> None:
        sid = self.rom_selector.itemData(idx)
        if isinstance(sid, str) and sid and sid != self._active_session_id:
            self.session_selected.emit(sid)

    def _on_close_rom_clicked(self) -> None:
        if self._active_session_id:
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

    def _sync_session_info(self) -> None:
        if self._session is None:
            self.rom_id_badge.setText("NONE")
            self.rom_id_badge.setToolTip("")
            self.info_label.setText(self._pack_summary)
            self.info_label.setToolTip("")
            self.info_label.show()
            return
        rid = self._session.definition.rom_id
        self.rom_id_badge.setText(rid.xmlid)
        self.rom_id_badge.setToolTip(
            str(self._session.source_path) if self._session.source_path is not None else ""
        )
        info_lines: list[str] = []
        if self._session.source_path is not None:
            info_lines.append(self._session.source_path.name)
        if self._session.has_compare:
            cmp_lbl = (
                self._session.compare_label
                or (self._session.compare_path.name if self._session.compare_path else "Compare ROM")
            )
            info_lines.append(f"Compare: {cmp_lbl}")
        if info_lines:
            self.info_label.setText("\n".join(info_lines))
            self.info_label.setToolTip(
                str(self._session.source_path) if self._session.source_path is not None else ""
            )
            self.info_label.show()
        else:
            self.info_label.hide()

    def refresh_modified_state(self) -> None:
        """Update modified badges, icons, and Diff count in-place without collapsing the tree."""
        if self._session is None:
            self.rebuild_tree()
            return
        if self.modified_only_btn.isChecked() or not self._table_items:
            self.rebuild_tree()
            return
        self._sync_session_info()
        t = self._theme
        mod_counts = self._session.modified_table_counts()
        total_mod = sum(mod_counts.values())
        self.diff_btn.setText(f"Diff ({total_mod})")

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

        for cat_item, cat_name, cnt, tids in self._cat_items:
            mod_sum = sum(mod_counts.get(tid, 0) for tid in tids)
            label = f"{cat_name} ({cnt})" + (f"  *{mod_sum}" if mod_sum else "")
            if cat_item.text(0) != label:
                cat_item.setText(0, label)
                cat_item.setToolTip(0, label)

        rom_has_lt = self._session.definition.live_tuning is not None
        live_armed = self._is_live_armed() if rom_has_lt else False
        badge_changed = False
        for tbl_id, child in self._table_items.items():
            try:
                tbl = self._session.table(tbl_id)
            except KeyError:
                continue
            mod_n = mod_counts.get(tbl_id, 0)
            lt_state = self._table_live_state(tbl) if rom_has_lt else LiveSyncState.IDLE
            want_txt = _tree_item_label(
                tbl,
                mod_n,
                rom_has_live_tuning=rom_has_lt,
                live_state=lt_state,
                live_armed=live_armed,
            )
            want_tip = _tree_item_tooltip(
                tbl,
                rom_has_live_tuning=rom_has_lt,
                live_state=lt_state,
                mod_n=mod_n,
                live_armed=live_armed,
            )
            want_badge = _tree_live_badge_kind(
                tbl, rom_has_live_tuning=rom_has_lt, live_state=lt_state
            )
            if child.data(0, LIVE_BADGE_ROLE) != want_badge:
                child.setData(0, LIVE_BADGE_ROLE, want_badge)
                badge_changed = True
            if child.toolTip(0) != want_tip:
                child.setToolTip(0, want_tip)
            if child.text(0) != want_txt:
                child.setText(0, want_txt)
                if tbl.is_3d:
                    child.setIcon(0, ico_3d_mod if mod_n else ico_3d)
                    child.setForeground(0, c_mod if mod_n else c_3d)
                elif tbl.is_2d:
                    child.setIcon(0, ico_2d_mod if mod_n else ico_2d)
                    child.setForeground(0, c_mod if mod_n else c_2d)
                else:
                    child.setIcon(0, ico_cfg_mod if mod_n else ico_cfg)
                    child.setForeground(0, c_mod if mod_n else c_cfg)
        if badge_changed:
            self.tree.viewport().update()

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
        t = self._theme
        if self._session is None:
            self.diff_btn.setText("Diff (0)")
            self._sync_session_info()
            return
        self._sync_session_info()
        mod_counts = self._session.modified_table_counts()
        total_mod = sum(mod_counts.values())
        self.diff_btn.setText(f"Diff ({total_mod})")

        query = self.search_input.text().strip().lower()
        mod_only = self.modified_only_btn.isChecked()
        max_lvl = self.max_user_level()

        # Build a nested hierarchy by splitting category paths on " / ".
        root_node: dict = {"children": {}, "tables": []}
        for tbl in self._session.definition.tables:
            mod_n = mod_counts.get(tbl.id, 0)
            if tbl.userlevel > max_lvl:
                continue
            if mod_only and mod_n == 0:
                continue
            if query and query not in tbl.name.lower() and query not in tbl.category.lower():
                continue
            raw_cat = tbl.category or "General"
            if "//" in raw_cat:
                parts = [p.strip() for p in raw_cat.split("//") if p.strip()]
            else:
                parts = [p.strip() for p in raw_cat.split(" / ") if p.strip()]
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

        def _subtree_meta(node: dict) -> tuple[int, int, bool, list[str]]:
            total = len(node["tables"])
            mods = sum(m for _tbl, m in node["tables"])
            has_maps = any(tbl.is_3d or tbl.is_2d for tbl, _m in node["tables"])
            tids = [tbl.id for tbl, _m in node["tables"]]
            for child_node in node["children"].values():
                ct, cm, chm, ctids = _subtree_meta(child_node)
                total += ct
                mods += cm
                has_maps = has_maps or chm
                tids.extend(ctids)
            return total, mods, has_maps, tids

        def _rank_name(name: str, node: dict) -> tuple[int, str]:
            low = name.lower()
            if "dtc" in low or "diagnostic" in low:
                return (3, name)
            _ct, _cm, has_maps, _tids = _subtree_meta(node)
            if has_maps:
                for prio, kw in enumerate(
                    ("ignition", "fuel", "variable valve", "vvt", "cam", "valve", "electronic throttle", "idle", "limiters", "torque", "maf", "airflow")
                ):
                    if kw in low:
                        return (0, f"{prio:02d}_{name}")
                return (1, name)
            return (2, name)

        def _populate(parent_item: QTreeWidgetItem | None, node: dict, depth: int, path_prefix: str) -> None:
            ordered_children = sorted(
                node["children"].items(),
                key=lambda kv: _rank_name(kv[0], kv[1]),
            )
            for idx, (cat_name, child_node) in enumerate(ordered_children):
                cnt, mod_sum, _hm, tids = _subtree_meta(child_node)
                if cnt == 0:
                    continue
                cat_path = f"{path_prefix}/{cat_name}" if path_prefix else cat_name
                label = f"{cat_name} ({cnt})" + (f"  *{mod_sum}" if mod_sum else "")
                cat_item = QTreeWidgetItem([label])
                cat_item.setData(0, CAT_PATH_ROLE, cat_path)
                cat_item.setForeground(0, QColor(t.text if depth == 0 else t.soft))
                cat_item.setToolTip(0, label)
                cat_item.setFlags(cat_item.flags() & ~Qt.ItemFlag.ItemIsDragEnabled)
                if parent_item is None:
                    self.tree.addTopLevelItem(cat_item)
                else:
                    parent_item.addChild(cat_item)
                self._cat_items.append((cat_item, cat_name, cnt, tids))
                _populate(cat_item, child_node, depth + 1, cat_path)
                is_dtc = "dtc" in cat_name.lower() or "diagnostic" in cat_name.lower()
                if query or mod_only:
                    cat_item.setExpanded(True)
                elif preserve_state:
                    cat_item.setExpanded(cat_path in prev_expanded)
                elif depth == 0 and not is_dtc and idx < 3:
                    cat_item.setExpanded(True)

            rom_has_lt = bool(
                self._session is not None and self._session.definition.live_tuning is not None
            )
            live_armed = self._is_live_armed() if rom_has_lt else False
            for tbl, mod_n in node["tables"]:
                lt_state = self._table_live_state(tbl) if rom_has_lt else LiveSyncState.IDLE
                child = QTreeWidgetItem(
                    [
                        _tree_item_label(
                            tbl,
                            mod_n,
                            rom_has_live_tuning=rom_has_lt,
                            live_state=lt_state,
                            live_armed=live_armed,
                        )
                    ]
                )
                child.setData(0, Qt.ItemDataRole.UserRole, tbl.id)
                child.setData(
                    0,
                    LIVE_BADGE_ROLE,
                    _tree_live_badge_kind(
                        tbl, rom_has_live_tuning=rom_has_lt, live_state=lt_state
                    ),
                )
                if tbl.is_3d:
                    child.setIcon(0, ico_3d_mod if mod_n else ico_3d)
                    child.setForeground(0, c_mod if mod_n else c_3d)
                elif tbl.is_2d:
                    child.setIcon(0, ico_2d_mod if mod_n else ico_2d)
                    child.setForeground(0, c_mod if mod_n else c_2d)
                else:
                    child.setIcon(0, ico_cfg_mod if mod_n else ico_cfg)
                    child.setForeground(0, c_mod if mod_n else c_cfg)
                child.setToolTip(
                    0,
                    _tree_item_tooltip(
                        tbl,
                        rom_has_live_tuning=rom_has_lt,
                        live_state=lt_state,
                        mod_n=mod_n,
                        live_armed=live_armed,
                    ),
                )
                if parent_item is None:
                    self.tree.addTopLevelItem(child)
                else:
                    parent_item.addChild(child)
                self._table_items[tbl.id] = child

        _populate(None, root_node, 0, "")
        self._has_user_tree_state = True
        if prev_sel_tid and prev_sel_tid in self._table_items:
            self.tree.setCurrentItem(self._table_items[prev_sel_tid])
        if preserve_state and prev_scroll > 0:
            self.tree.verticalScrollBar().setValue(prev_scroll)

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
        can_copy_target = tbl.is_switch or (
            tbl.storage_type != "bloblist"
            and (tbl.is_bitwise or self._session.active_scaling(tbl.id).is_writable)
        )
        other_matches = []
        if can_copy_target:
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
                other_matches.append(entry)
        if other_matches:
            copy_menu = menu.addMenu("Copy Table From Open ROM")
            for entry in other_matches:
                copy_menu.addAction(
                    entry.display_title(),
                    lambda sid=entry.session_id, tid=table_id: self.table_copy_from_requested.emit(sid, tid),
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
            if tbl.has_mirrors:
                all_text = "\n".join(tbl.mirror_summary_lines())
                menu.addAction(
                    f"Copy Mirrored Addresses ({tbl.copy_count}x)",
                    lambda txt=all_text: QApplication.clipboard().setText(txt),
                )
        agent_plugin = getattr(self.window(), "agent_plugin", None)
        if agent_plugin is not None:
            menu.addSeparator()

            def _attach_table(tid=table_id) -> None:
                from nulz.qt_ui.agent.element_picker import build_rom_attachment

                att = build_rom_attachment(self.window(), tid)
                if att is not None:
                    agent_plugin.attach_to_chat(att)

            menu.addAction("Attach to AI Chat", _attach_table)
        menu.exec(self.tree.viewport().mapToGlobal(pos))
