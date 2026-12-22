"""Auxiliary widgets, delegates, and label/tooltip helpers for the ROM Calibration Tree."""

from __future__ import annotations

import textwrap
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PySide6.QtCore import (
    QMimeData,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QPointF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDrag,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPalette,
    QPixmap,
    QPolygonF,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from nulz.rom.live_tuning import LiveSyncState

if TYPE_CHECKING:
    from nulz.rom.defs import TableDef

ROM_TABLE_MIME_TYPE = "application/x-nulz-rom-table-id"
CAT_PATH_ROLE = Qt.ItemDataRole.UserRole + 2
CAT_META_ROLE = Qt.ItemDataRole.UserRole + 3
LIVE_BADGE_ROLE = Qt.ItemDataRole.UserRole + 4

_CATEGORY_PRIORITY_KEYWORDS: tuple[str, ...] = (
    "ignition",
    "fuel",
    "variable valve",
    "vvt",
    "cam",
    "valve",
    "electronic throttle",
    "idle",
    "limiters",
    "torque",
    "maf",
    "airflow",
)


@dataclass
class _CategoryTreeNode:
    children: dict[str, _CategoryTreeNode] = field(default_factory=dict)
    tables: list[tuple[TableDef, int]] = field(default_factory=list)


def _subtree_meta(node: _CategoryTreeNode) -> tuple[int, int, bool, list[str]]:
    total = len(node.tables)
    mods = sum(m for _tbl, m in node.tables)
    has_maps = any(tbl.is_3d or tbl.is_2d for tbl, _m in node.tables)
    tids = [tbl.id for tbl, _m in node.tables]
    for child_node in node.children.values():
        ct, cm, chm, ctids = _subtree_meta(child_node)
        total += ct
        mods += cm
        has_maps = has_maps or chm
        tids.extend(ctids)
    return total, mods, has_maps, tids


def _rank_category_name(name: str, node: _CategoryTreeNode) -> tuple[int, str]:
    low = name.lower()
    if "dtc" in low or "diagnostic" in low:
        return (3, name)
    _ct, _cm, has_maps, _tids = _subtree_meta(node)
    if has_maps:
        for prio, kw in enumerate(_CATEGORY_PRIORITY_KEYWORDS):
            if kw in low:
                return (0, f"{prio:02d}_{name}")
        return (1, name)
    return (2, name)


def _tree_live_badge_kind(
    tbl: TableDef,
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
    tbl: TableDef,
    mod_n: int,
    *,
    rom_has_live_tuning: bool = False,
    live_state: LiveSyncState = LiveSyncState.IDLE,
    live_armed: bool = False,
) -> str:
    sync_tag = f" [{tbl.copy_count}x]" if tbl.mirrors else (" [sync]" if tbl.has_mirrors else "")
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
    tbl: TableDef,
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
                f" \u00b7 {live_state.value.upper()}" if live_state != LiveSyncState.IDLE else ""
            )
            tip_parts.append(f"Live Tuning: LIVE ({tbl.live_tuning.mode}){st_sfx}")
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

    def sizeHint(
        self,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QSize:
        size = super().sizeHint(option, index)
        badge = index.data(LIVE_BADGE_ROLE)
        if isinstance(badge, str) and badge:
            return QSize(size.width() + self._badge_width(), size.height())
        return size

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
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
        text_opt.state &= ~(QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_HasFocus)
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
        bolt = QPolygonF(
            [
                QPointF(cx + s * 0.12, cy - s * 0.95),
                QPointF(cx - s * 0.62, cy + s * 0.08),
                QPointF(cx - s * 0.04, cy + s * 0.08),
                QPointF(cx - s * 0.22, cy + s * 0.95),
                QPointF(cx + s * 0.62, cy - s * 0.12),
                QPointF(cx + s * 0.04, cy - s * 0.12),
            ]
        )
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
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

    def setText(self, text: str) -> None:
        self._full_text = str(text)
        self._apply_elided()

    def setIcon(self, icon: QIcon | QPixmap) -> None:
        super().setIcon(icon)
        self._apply_elided()

    def _apply_elided(self) -> None:
        icon_reserve = (self.iconSize().width() + 5) if not self.icon().isNull() else 0
        avail = max(12, self.width() - icon_reserve - 10)
        elided = self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        if super().text() != elided:
            super().setText(elided)

    def resizeEvent(self, event: QResizeEvent) -> None:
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
