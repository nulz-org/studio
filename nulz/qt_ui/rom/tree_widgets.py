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
    QRectF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDrag,
    QFont,
    QFontMetrics,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHeaderView,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionButton,
    QStyleOptionViewItem,
    QStylePainter,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.rom.compare_ui import COMPARE_FALLBACK_SYMBOL
from nulz.qt_ui.rom.heatmap import rom_mono_font
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from nulz.rom.live_tuning import LiveSyncState
from nulz.rom.manager import ManagedRomSession, find_matching_table_with_fallback
from nulz.rom.ops import CompareTableStatus, compare_table_status

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from PySide6.QtWidgets import QMenu

    from nulz.rom.defs import TableDef
    from nulz.rom.engine import RomSession

ROM_TABLE_MIME_TYPE = "application/x-nulz-rom-table-id"
CAT_PATH_ROLE = Qt.ItemDataRole.UserRole + 2
CAT_META_ROLE = Qt.ItemDataRole.UserRole + 3
LIVE_BADGE_ROLE = Qt.ItemDataRole.UserRole + 4
CMP_TAG_ROLE = Qt.ItemDataRole.UserRole + 5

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


@dataclass(frozen=True)
class _TreeIconPalette:
    c_3d: QColor
    c_2d: QColor
    c_cfg: QColor
    c_mod: QColor
    c_cmp: QColor
    ico_3d: QIcon
    ico_2d: QIcon
    ico_cfg: QIcon
    ico_3d_mod: QIcon
    ico_2d_mod: QIcon
    ico_cfg_mod: QIcon


@dataclass(frozen=True)
class _TreeBuildContext:
    palette: _TreeIconPalette
    query: str
    mod_only: bool
    cmp_only: bool
    preserve_state: bool
    prev_expanded: set[str]
    live_active: bool
    live_armed: bool


@dataclass
class _CategoryTreeNode:
    children: dict[str, _CategoryTreeNode] = field(default_factory=dict)
    tables: list[tuple[TableDef, int, int]] = field(default_factory=list)


def _subtree_meta(node: _CategoryTreeNode) -> tuple[int, int, int, bool, list[str]]:
    total = len(node.tables)
    mods = sum(m for _tbl, m, _c in node.tables)
    cmps = sum(1 for _tbl, _m, c in node.tables if c > 0)
    has_maps = any(tbl.is_3d or tbl.is_2d for tbl, _m, _c in node.tables)
    tids = [tbl.id for tbl, _m, _c in node.tables]
    for child_node in node.children.values():
        ct, cm, cc, chm, ctids = _subtree_meta(child_node)
        total += ct
        mods += cm
        cmps += cc
        has_maps = has_maps or chm
        tids.extend(ctids)
    return total, mods, cmps, has_maps, tids


def _rank_category_name(name: str, node: _CategoryTreeNode) -> tuple[int, str]:
    low = name.lower()
    if "dtc" in low or "diagnostic" in low:
        return (3, name)
    _ct, _cm, _cc, has_maps, _tids = _subtree_meta(node)
    if has_maps:
        for prio, kw in enumerate(_CATEGORY_PRIORITY_KEYWORDS):
            if kw in low:
                return (0, f"{prio:02d}_{name}")
        return (1, name)
    return (2, name)


def _tree_live_badge_kind(
    tbl: TableDef,
    *,
    live_active: bool = False,
    live_state: LiveSyncState = LiveSyncState.IDLE,
) -> str:
    """Return compact QPainter badge kind for live-tunable tree items, or ``''`` when inactive."""
    if not live_active:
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


def _tree_cmp_tag(
    tbl: TableDef,
    cmp_n: int,
    *,
    cmp_status: CompareTableStatus | None = None,
) -> tuple[str, str] | None:
    """Return compact right-aligned compare tag ``(label, kind)`` for tree items, or None."""
    if cmp_status is not None and not cmp_status.available and tbl.feature_id is not None:
        return ("N/A", "na")
    if cmp_n and cmp_status is not None and cmp_status.via_base_fallback:
        return (f"\u0394{cmp_n} {COMPARE_FALLBACK_SYMBOL}", "fallback")
    if cmp_n:
        return (f"\u0394{cmp_n}", "cmp")
    return None


def _tree_item_label(  # noqa: PLR0913
    tbl: TableDef,
    mod_n: int,
    *,
    cmp_n: int = 0,
    live_active: bool = False,
    live_state: LiveSyncState = LiveSyncState.IDLE,
    live_armed: bool = False,
    cmp_status: CompareTableStatus | None = None,
) -> str:
    del cmp_n, cmp_status
    sync_tag = f" [{tbl.copy_count}x]" if tbl.mirrors else (" [sync]" if tbl.has_mirrors else "")
    lt_tag = ""
    if live_active:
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


def _tree_item_tooltip(  # noqa: PLR0913
    tbl: TableDef,
    *,
    live_active: bool = False,
    live_state: LiveSyncState = LiveSyncState.IDLE,
    mod_n: int = 0,
    cmp_n: int = 0,
    live_armed: bool = False,
    cmp_status: CompareTableStatus | None = None,
) -> str:
    tip_parts = [f"{tbl.name} ({tbl.type})"]
    if cmp_status is not None and not cmp_status.available and tbl.feature_id is not None:
        tip_parts.append(f"Compare ROM: N/A ({cmp_status.reason})")
    elif cmp_status is not None and cmp_status.available and cmp_status.via_base_fallback:
        base_name = cmp_status.compare_table_name or cmp_status.compare_table_id or "Stock base"
        diff_sfx = f" \u00b7 {cmp_n} differing cell(s)/axis(es)" if cmp_n > 0 else " \u00b7 matches"
        tip_parts.append(f"Compare ROM: vs Stock base ({base_name}){diff_sfx}")
    elif cmp_n > 0:
        tip_parts.append(f"Compare ROM: {cmp_n} differing cell(s)/axis(es)")
    if live_active:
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
    if tbl.is_bitwise and tbl.bits is not None and bool(tbl.bits):
        bit_preview = ", ".join(bit.name for bit in tbl.bits[:6])
        if len(tbl.bits) > 6:
            bit_preview += f", ... (+{len(tbl.bits) - 6} more)"
        tip_parts.append(textwrap.fill(f"Bits: {bit_preview}", width=68))
    if tbl.description:
        tip_parts.append(textwrap.fill(tbl.description, width=68))
    return "\n".join(tip_parts)


def _build_icon_palette(theme: ThemeTokens) -> _TreeIconPalette:
    return _TreeIconPalette(
        c_3d=QColor(theme.cyan),
        c_2d=QColor(theme.green),
        c_cfg=QColor(theme.soft),
        c_mod=QColor(theme.amber),
        c_cmp=QColor(theme.cyan),
        ico_3d=render_icon("grid3d", theme.cyan, 13),
        ico_2d=render_icon("curve2d", theme.green, 13),
        ico_cfg=render_icon("param", theme.soft, 13),
        ico_3d_mod=render_icon("grid3d", theme.amber, 13),
        ico_2d_mod=render_icon("curve2d", theme.amber, 13),
        ico_cfg_mod=render_icon("param", theme.amber, 13),
    )


def _apply_tree_item_visuals(
    child: QTreeWidgetItem,
    tbl: TableDef,
    mod_n: int,
    cmp_n: int,
    pal: _TreeIconPalette,
) -> None:
    if tbl.is_3d:
        child.setIcon(0, pal.ico_3d_mod if mod_n else pal.ico_3d)
        child.setForeground(0, pal.c_mod if mod_n else pal.c_3d)
    elif tbl.is_2d:
        child.setIcon(0, pal.ico_2d_mod if mod_n else pal.ico_2d)
        child.setForeground(0, pal.c_mod if mod_n else (pal.c_cmp if cmp_n else pal.c_2d))
    else:
        child.setIcon(0, pal.ico_cfg_mod if mod_n else pal.ico_cfg)
        child.setForeground(0, pal.c_mod if mod_n else (pal.c_cmp if cmp_n else pal.c_cfg))
    font = child.font(0)
    want_bold = bool(mod_n or cmp_n)
    if font.bold() != want_bold:
        font.setBold(want_bold)
        child.setFont(0, font)


def _sync_table_tree_item(  # noqa: PLR0913
    child: QTreeWidgetItem,
    session: RomSession | None,
    tbl: TableDef,
    *,
    mod_n: int,
    cmp_n: int,
    pal: _TreeIconPalette,
    live_active: bool,
    live_state: LiveSyncState,
    live_armed: bool,
    initial: bool = False,
) -> bool:
    cmp_st = _overlay_compare_status(session, tbl)
    want_txt = _tree_item_label(
        tbl,
        mod_n,
        cmp_n=cmp_n,
        live_active=live_active,
        live_state=live_state,
        live_armed=live_armed,
        cmp_status=cmp_st,
    )
    want_tip = _tree_item_tooltip(
        tbl,
        live_active=live_active,
        live_state=live_state,
        mod_n=mod_n,
        cmp_n=cmp_n,
        live_armed=live_armed,
        cmp_status=cmp_st,
    )
    want_badge = _tree_live_badge_kind(tbl, live_active=live_active, live_state=live_state)
    want_cmp_tag = _tree_cmp_tag(tbl, cmp_n, cmp_status=cmp_st)
    badge_changed = False
    if initial or child.data(0, LIVE_BADGE_ROLE) != want_badge:
        child.setData(0, LIVE_BADGE_ROLE, want_badge)
        badge_changed = True
    cmp_tag_changed = initial or child.data(0, CMP_TAG_ROLE) != want_cmp_tag
    if cmp_tag_changed:
        child.setData(0, CMP_TAG_ROLE, want_cmp_tag)
        badge_changed = True
    if initial or child.toolTip(0) != want_tip:
        child.setToolTip(0, want_tip)
    if initial or child.text(0) != want_txt or cmp_tag_changed:
        child.setText(0, want_txt)
        _apply_tree_item_visuals(child, tbl, mod_n, cmp_n, pal)
    return badge_changed


def _format_cat_label(cat_name: str, cnt: int, mod_sum: int, cmp_sum: int) -> str:
    mod_tag = f"  *{mod_sum}" if mod_sum else ""
    cmp_tag = f"  \u0394{cmp_sum}" if cmp_sum else ""
    return f"{cat_name} ({cnt}){mod_tag}{cmp_tag}"


def _build_category_hierarchy(  # noqa: PLR0913
    session: RomSession | None,
    mod_counts: dict[str, int],
    cmp_counts: dict[str, int],
    query: str,
    *,
    mod_only: bool,
    cmp_only: bool,
    max_lvl: int,
) -> _CategoryTreeNode:
    root_node = _CategoryTreeNode()
    if session is None:
        return root_node
    for tbl in session.definition.tables:
        mod_n = mod_counts.get(tbl.id, 0)
        cmp_n = cmp_counts.get(tbl.id, 0)
        if tbl.userlevel > max_lvl:
            continue
        if mod_only and mod_n == 0:
            continue
        if cmp_only and cmp_n == 0:
            continue
        if query and not tbl.matches_query(query):
            continue
        raw_cat = tbl.category or "General"
        sep = "//" if "//" in raw_cat else " / "
        parts = [p.strip() for p in raw_cat.split(sep) if p.strip()] or ["General"]
        node = root_node
        for part in parts:
            node = node.children.setdefault(part, _CategoryTreeNode())
        node.tables.append((tbl, mod_n, cmp_n))
    return root_node


class _RomTreeItemDelegate(QStyledItemDelegate):
    """Paints right-aligned compare pills and live-tuning icons while eliding long table names."""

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

    def _tag_color(self, kind: str) -> QColor:
        t = self._theme
        if kind == "na":
            return QColor(t.muted)
        return QColor(t.cyan)

    @staticmethod
    def _badge_width() -> int:
        return max(14, scaled_px(16))

    @staticmethod
    def _tag_font() -> QFont:
        return rom_mono_font(max(8, scaled_px(9)), bold=True)

    @classmethod
    def _extract_cmp_tag(cls, index: QModelIndex | QPersistentModelIndex) -> tuple[str, str] | None:
        raw = index.data(CMP_TAG_ROLE)
        if (
            isinstance(raw, tuple)
            and len(raw) == 2
            and isinstance(raw[0], str)
            and raw[0]
            and isinstance(raw[1], str)
        ):
            return (raw[0], raw[1])
        return None

    @classmethod
    def _tag_pill_width(cls, tag_text: str) -> int:
        fm = QFontMetrics(cls._tag_font())
        return fm.horizontalAdvance(tag_text) + scaled_px(10)

    def sizeHint(
        self,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QSize:
        size = super().sizeHint(option, index)
        extra = 0
        badge = index.data(LIVE_BADGE_ROLE)
        if isinstance(badge, str) and badge:
            extra += self._badge_width()
        cmp_tag = self._extract_cmp_tag(index)
        if cmp_tag is not None:
            extra += self._tag_pill_width(cmp_tag[0]) + 10
        return QSize(size.width() + extra, size.height()) if extra else size

    def _paint_cmp_tag(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        cmp_tag: tuple[str, str],
        tag_pill_w: int,
        live_w: int,
    ) -> None:
        tag_txt, tag_kind = cmp_tag
        col = self._tag_color(tag_kind)
        border_col = QColor(col)
        border_col.setAlpha(155 if tag_kind != "na" else 130)
        pill_h = max(12.0, min(float(option.rect.height() - 4), float(scaled_px(15))))
        pill_right = float(option.rect.right() - live_w - 4)
        pill_rect = QRectF(
            pill_right - float(tag_pill_w),
            float(option.rect.top()) + (float(option.rect.height()) - pill_h) * 0.5,
            float(tag_pill_w),
            pill_h,
        )
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(border_col, 1.0))
        painter.drawRoundedRect(pill_rect, 2.5, 2.5)
        painter.setFont(self._tag_font())
        painter.setPen(col)
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, tag_txt)

    def _paint_live_bolt(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        badge: str,
        live_w: int,
    ) -> None:
        bx = float(option.rect.right() - live_w + 1)
        by = float(option.rect.top())
        bh = float(option.rect.height())
        cx = bx + live_w * 0.5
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
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._badge_color(badge))
        painter.drawPolygon(bolt)

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        badge = index.data(LIVE_BADGE_ROLE)
        has_live = isinstance(badge, str) and bool(badge)
        cmp_tag = self._extract_cmp_tag(index)
        if not has_live and cmp_tag is None:
            super().paint(painter, option, index)
            return

        live_w = self._badge_width() if has_live else 0
        tag_pill_w = self._tag_pill_width(cmp_tag[0]) if cmp_tag is not None else 0
        tag_reserve = (tag_pill_w + 10) if cmp_tag is not None else 0
        right_reserve = min(max(0, option.rect.width() - 48), live_w + tag_reserve)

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
        text_opt.rect = option.rect.adjusted(0, 0, -right_reserve, 0)
        text_opt.textElideMode = Qt.TextElideMode.ElideRight
        text_opt.state &= ~(QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_HasFocus)
        text_opt.backgroundBrush = QBrush(Qt.BrushStyle.NoBrush)
        pal = QPalette(text_opt.palette)
        pal.setColor(QPalette.ColorRole.Highlight, QColor(0, 0, 0, 0))
        pal.setBrush(QPalette.ColorRole.Highlight, QBrush(Qt.BrushStyle.NoBrush))
        text_opt.palette = pal
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, text_opt, painter, opt.widget)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if cmp_tag is not None and tag_pill_w > 0:
            self._paint_cmp_tag(painter, option, cmp_tag, tag_pill_w, live_w)
        if has_live:
            self._paint_live_bolt(painter, option, badge, live_w)
        painter.restore()


class _ElidedPushButton(QPushButton):
    """Push button that elides its painted label with '...' without mutating text()."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def fullText(self) -> str:
        return self.text()

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        painter = QStylePainter(self)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        icon_reserve = (self.iconSize().width() + 5) if not self.icon().isNull() else 0
        avail = max(12, self.width() - icon_reserve - 10)
        opt.text = self.fontMetrics().elidedText(opt.text, Qt.TextElideMode.ElideRight, avail)
        painter.drawControl(QStyle.ControlElement.CE_PushButton, opt)


class _DraggableRomTree(QTreeWidget):
    """Tree widget supporting drag-and-drop and keyboard Enter activation of calibration tables."""

    table_activated = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setHeaderHidden(True)
        self.setIndentation(14)
        self.setIconSize(QSize(13, 13))
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        hdr = self.header()
        hdr.setStretchLastSection(True)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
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


def _can_copy_into_target(session: RomSession | None, tbl: TableDef) -> bool:
    if session is None:
        return False
    return tbl.is_switch or (
        tbl.storage_type != "bloblist"
        and (tbl.is_bitwise or session.active_scaling(tbl.id).is_writable)
    )


def _overlay_compare_status(session: RomSession | None, tbl: TableDef) -> CompareTableStatus | None:
    if session is None or not session.has_compare or tbl.feature_id is None:
        return None
    return compare_table_status(session, tbl.id)


def _append_compare_copy_action(
    menu: QMenu,
    session: RomSession,
    tbl: TableDef,
    on_copy: Callable[[str], None],
) -> None:
    if not (session.has_compare and _can_copy_into_target(session, tbl)):
        return
    cmp_st = compare_table_status(session, tbl.id)
    if cmp_st.available:
        lbl = (
            "Copy Table From Compare ROM (vs Stock)"
            if cmp_st.via_base_fallback
            else "Copy Table From Compare ROM"
        )
        menu.addAction(lbl, lambda tid=tbl.id: on_copy(tid))
    elif tbl.feature_id is not None:
        na_act = menu.addAction("Copy Table From Compare ROM (N/A)")
        na_act.setEnabled(False)
        if cmp_st.reason:
            na_act.setToolTip(cmp_st.reason)


def _find_copy_sources(
    session: RomSession | None,
    open_sessions: Sequence[ManagedRomSession],
    tbl: TableDef,
) -> list[ManagedRomSession]:
    if session is None or not _can_copy_into_target(session, tbl):
        return []
    matches: list[ManagedRomSession] = []
    for entry in open_sessions:
        if entry.session is session:
            continue
        matched = find_matching_table_with_fallback(
            tbl,
            entry.session.definition,
            source_base_def=session.base_definition,
            target_base_def=entry.session.base_definition,
        )
        if matched is None:
            continue
        cand, _via_fallback = matched
        if cand.is_switch != tbl.is_switch or cand.is_bitwise != tbl.is_bitwise:
            continue
        if not tbl.is_switch and cand.storage_type == "bloblist":
            continue
        matches.append(entry)
    return matches


def make_rom_tree_action_btn(
    label: str,
    tooltip: str,
    on_click: Callable[[], object],
    parent: QWidget,
) -> _ElidedPushButton:
    """Create one compact icon+text action button for ``RomCalibrationTreeDock``."""
    btn = _ElidedPushButton(label, parent)
    btn.setIconSize(QSize(13, 13))
    btn.setFixedHeight(26)
    btn.setToolTip(tooltip)
    btn.clicked.connect(on_click)
    return btn


def format_rom_save_button_state(session: RomSession | None) -> tuple[str, str]:
    """Return ``(label, tooltip)`` for the ROM Tree Save button."""
    if session is None:
        return (
            "Save",
            "Save active ROM (.bin) (note: Ctrl+S saves Workspace Session, not ROM edits)",
        )
    label = "Save*" if session.is_dirty else "Save"
    if session.source_path is not None:
        tip = (
            f"Save active ROM to {session.source_path.name} "
            "(Ctrl+Shift+S for Save As; Ctrl+S saves Workspace Session)"
        )
    else:
        tip = "Save in-memory ROM to a .bin file (Ctrl+Shift+S; Ctrl+S saves Workspace Session)"
    return label, tip
