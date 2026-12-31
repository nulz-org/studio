"""Shared adaptive button layouts and bounded scroll helpers for inline agent cards."""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QRect, QSize, Qt, Signal
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QLayout,
    QLayoutItem,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QWidgetItem,
)

if TYPE_CHECKING:
    from PySide6.QtGui import QPaintEvent, QResizeEvent, QWheelEvent

_SOFT_BREAK_DELIMS = frozenset("/\\_-.?:&=,;")
_SOFT_BREAK_TOKEN_THRESHOLD = 14
_SOFT_BREAK_UNBROKEN_THRESHOLD = 15
_SOFT_BREAK_MAX_CHUNK = 12


def _split_long_token(token: str) -> str:
    """Split one long non-whitespace token with zero-width break opportunities."""
    pieces: list[str] = []
    start = 0
    last = len(token) - 1
    for idx, ch in enumerate(token):
        if ch in _SOFT_BREAK_DELIMS and idx < last:
            pieces.append(token[start : idx + 1])
            start = idx + 1
    if start < len(token):
        pieces.append(token[start:])

    final_pieces: list[str] = []
    for piece in pieces:
        if len(piece) > _SOFT_BREAK_UNBROKEN_THRESHOLD:
            final_pieces.extend(
                piece[pos : pos + _SOFT_BREAK_MAX_CHUNK]
                for pos in range(0, len(piece), _SOFT_BREAK_MAX_CHUNK)
            )
        else:
            final_pieces.append(piece)
    return "\u200b".join(final_pieces) if len(final_pieces) > 1 else token


def soft_break_long_tokens(text: str) -> str:
    """Insert zero-width break hints inside long unbroken tokens so QLabel wraps cleanly."""
    if not text:
        return text
    parts = re.split(r"(\s+)", text)
    out = [
        _split_long_token(part)
        if part and not part.isspace() and len(part) > _SOFT_BREAK_TOKEN_THRESHOLD
        else part
        for part in parts
    ]
    joined = "".join(out)
    return joined if joined != text else text


def configure_wrapped_label(label: QLabel) -> QLabel:
    """Configure ``QLabel`` for top-left wrapped text while preserving height-for-width."""
    policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    policy.setHeightForWidth(True)
    label.setSizePolicy(policy)
    label.setWordWrap(True)
    label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    return label


def invalidate_layout_tree(widget: QWidget) -> None:
    """Polish ``widget`` and recursively invalidate nested layouts to refresh height-for-width."""
    widget.ensurePolished()
    lay = widget.layout()
    if lay is not None:
        for idx in range(lay.count()):
            item = lay.itemAt(idx)
            if item is None:
                continue
            child = item.widget()
            if child is not None:
                invalidate_layout_tree(child)
            else:
                sub = item.layout()
                if sub is not None:
                    sub.invalidate()
        lay.invalidate()
    widget.updateGeometry()


def body_height_for_width(body: QWidget, width: int) -> int:
    """Return accurate wrapped height for ``body`` at ``width``."""
    lay = body.layout()
    if lay is not None and lay.hasHeightForWidth():
        height = lay.totalHeightForWidth(width)
        if height > 0:
            return height
    if body.hasHeightForWidth():
        height = body.heightForWidth(width)
        if height > 0:
            return height
    return body.sizeHint().height()


class WrappedTextBlock(QTextEdit):
    """Selectable read-only text block that wraps anywhere without clipping long identifiers."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pad_h = 0
        self._pad_v = 0
        self._border_px = 0
        self.setReadOnly(True)
        self.setTabChangesFocus(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.document().setDocumentMargin(0.0)
        opt = self.document().defaultTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDefaultTextOption(opt)
        policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setPlainText(text)

    def set_box_metrics(self, *, pad_h: int = 0, pad_v: int = 0, border_px: int = 0) -> None:
        self._pad_h = max(0, pad_h)
        self._pad_v = max(0, pad_v)
        self._border_px = max(0, border_px)
        self.updateGeometry()

    def text(self) -> str:
        return self.toPlainText()

    def wheelEvent(self, e: QWheelEvent) -> None:
        e.ignore()

    def _chrome_w(self) -> int:
        if (
            self.isVisible()
            and self.viewport().width() > 0
            and self.width() >= self.viewport().width()
        ):
            delta = self.width() - self.viewport().width()
            if 0 <= delta <= 64:
                return delta
        return (self._pad_h + self._border_px) * 2

    def _chrome_h(self) -> int:
        if (
            self.isVisible()
            and self.viewport().height() > 0
            and self.height() >= self.viewport().height()
        ):
            delta = self.height() - self.viewport().height()
            if 0 <= delta <= 64:
                return delta
        return (self._pad_v + self._border_px) * 2

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, arg__1: int) -> int:
        self.ensurePolished()
        doc = self.document()
        doc.setDefaultFont(self.font())
        avail = max(20, arg__1 - self._chrome_w())
        prev_w = doc.textWidth()
        doc.setTextWidth(float(avail))
        doc_h = math.ceil(doc.size().height())
        if prev_w > 0:
            doc.setTextWidth(prev_w)
        return max(1, doc_h + self._chrome_h() + 2)

    def sizeHint(self) -> QSize:
        w = self.width() if self.width() >= 40 else 240
        return QSize(w, self.heightForWidth(w))

    def minimumSizeHint(self) -> QSize:
        self.ensurePolished()
        return QSize(0, self.fontMetrics().height() + self._chrome_h())

    def resizeEvent(self, e: QResizeEvent) -> None:
        super().resizeEvent(e)
        vp_w = self.viewport().width()
        if vp_w > 0:
            self.document().setTextWidth(float(vp_w))
        vbar = self.verticalScrollBar()
        if vbar.value() != 0:
            vbar.setValue(0)


class ElidedPushButton(QPushButton):
    """Native Fusion QPushButton that elides overflow labels with '...' instead of hard-clipping."""

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        compact: bool = False,
    ) -> None:
        self._compact = compact
        self._base_tooltip = ""
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def setText(self, text: str) -> None:
        super().setText(text)
        self._sync_elide_tooltip()
        self.update()

    def setToolTip(self, arg__1: str) -> None:
        self._base_tooltip = arg__1
        self._sync_elide_tooltip()

    def _content_text_width(self) -> int:
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        cr = self.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, opt, self)
        w = cr.width()
        if not self.icon().isNull():
            w -= self.iconSize().width() + 4
        return max(0, w - 2)

    def displayed_text(self) -> str:
        full = self.text()
        if not full:
            return ""
        avail = self._content_text_width()
        fm = self.fontMetrics()
        if avail <= 0 or fm.horizontalAdvance(full) <= avail:
            return full
        return fm.elidedText(full, Qt.TextElideMode.ElideRight, avail)

    def is_elided(self) -> bool:
        return self.width() > 0 and self.displayed_text() != self.text()

    def _sync_elide_tooltip(self) -> None:
        full = self.text()
        if self.is_elided() and full:
            if self._base_tooltip and full not in self._base_tooltip:
                super().setToolTip(f"{full}: {self._base_tooltip}")
            else:
                super().setToolTip(self._base_tooltip or full)
        else:
            super().setToolTip(self._base_tooltip)

    def sizeHint(self) -> QSize:
        sh = super().sizeHint()
        if not self._compact:
            return sh
        fm = self.fontMetrics()
        icon_w = (self.iconSize().width() + 4) if not self.icon().isNull() else 0
        content_w = fm.horizontalAdvance(self.text()) + icon_w + 14
        return QSize(min(sh.width(), content_w), sh.height())

    def minimumSizeHint(self) -> QSize:
        sh = self.sizeHint()
        icon_w = (self.iconSize().width() + 4) if not self.icon().isNull() else 0
        ellipsis_w = self.fontMetrics().horizontalAdvance("\u2026")
        pad = 12 if self._compact else 18
        min_w = min(sh.width(), icon_w + ellipsis_w + pad)
        return QSize(max(24, min_w), sh.height())

    def resizeEvent(self, e: QResizeEvent) -> None:
        super().resizeEvent(e)
        self._sync_elide_tooltip()

    def changeEvent(self, e: QEvent) -> None:
        super().changeEvent(e)
        if e.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._sync_elide_tooltip()

    def paintEvent(self, arg__1: QPaintEvent) -> None:
        del arg__1
        painter = QStylePainter(self)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        opt.text = self.displayed_text()
        painter.drawControl(QStyle.ControlElement.CE_PushButton, opt)


class AdaptiveActionLayout(QLayout):
    """Unified full-width paired button grid that reflows cleanly without clipping labels."""

    def __init__(
        self,
        *,
        spacing: int = 6,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._spacing = spacing
        self._items: list[QLayoutItem] = []
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, arg__1: QLayoutItem) -> None:
        self._items.append(arg__1)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, arg__1: int) -> int:
        return self._arrange(QRect(0, 0, max(1, arg__1), 0), apply=False)

    def setGeometry(self, arg__1: QRect) -> None:
        super().setGeometry(arg__1)
        self._arrange(arg__1, apply=True)

    def _visible_items(self) -> list[QLayoutItem]:
        visible: list[QLayoutItem] = []
        for item in self._items:
            w = item.widget()
            if w is None or not w.isHidden():
                visible.append(item)
        return visible

    def _item_hint(self, item: QLayoutItem) -> QSize:
        w = item.widget()
        if w is not None:
            w.ensurePolished()
        hint = item.sizeHint()
        min_sz = item.minimumSize()
        return QSize(max(hint.width(), min_sz.width()), max(hint.height(), min_sz.height()))

    def sizeHint(self) -> QSize:
        items = self._visible_items()
        margins = self.contentsMargins()
        mh = margins.left() + margins.right()
        mv = margins.top() + margins.bottom()
        if not items:
            return QSize(mh, mv)
        hints = [self._item_hint(item) for item in items]
        sp = self._spacing
        row_w = 0
        total_h = 0
        rows = 0
        for idx in range(0, len(hints), 2):
            pair = hints[idx : idx + 2]
            if len(pair) == 2:
                row_w = max(row_w, pair[0].width() + sp + pair[1].width())
                total_h += max(pair[0].height(), pair[1].height())
            else:
                row_w = max(row_w, pair[0].width())
                total_h += pair[0].height()
            rows += 1
        if rows > 1:
            total_h += sp * (rows - 1)
        return QSize(row_w + mh, total_h + mv)

    def minimumSize(self) -> QSize:
        items = self._visible_items()
        margins = self.contentsMargins()
        mv = margins.top() + margins.bottom()
        if not items:
            return QSize(0, mv)
        hints = [self._item_hint(item) for item in items]
        return QSize(0, max(sz.height() for sz in hints) + mv)

    def _arrange(self, rect: QRect, *, apply: bool) -> int:
        margins = self.contentsMargins()
        eff = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        if eff.width() < 1:
            eff.setWidth(1)
        items = self._visible_items()
        if not items:
            return margins.top() + margins.bottom()
        hints = [self._item_hint(item) for item in items]
        sp = self._spacing
        x0, y0, avail_w = eff.x(), eff.y(), eff.width()
        y = y0
        for idx in range(0, len(items), 2):
            if idx > 0:
                y += sp
            y += self._place_pair(
                items[idx : idx + 2],
                hints[idx : idx + 2],
                QRect(x0, y, avail_w, 0),
                apply=apply,
            )
        return margins.top() + (y - y0) + margins.bottom()

    def _stack_full_width(
        self,
        items: list[QLayoutItem],
        hints: list[QSize],
        eff: QRect,
        *,
        apply: bool,
    ) -> int:
        sp = self._spacing
        x0, y0, avail_w = eff.x(), eff.y(), eff.width()
        y = y0
        for idx, (item, sz) in enumerate(zip(items, hints, strict=True)):
            if idx > 0:
                y += sp
            if apply:
                item.setGeometry(QRect(x0, y, avail_w, sz.height()))
            y += sz.height()
        return y - y0

    def _place_pair(
        self,
        pair_items: list[QLayoutItem],
        pair_hints: list[QSize],
        row_rect: QRect,
        *,
        apply: bool,
    ) -> int:
        sp = self._spacing
        x0, y0, avail_w = row_rect.x(), row_rect.y(), row_rect.width()
        if len(pair_items) == 1:
            h = pair_hints[0].height()
            if apply:
                pair_items[0].setGeometry(QRect(x0, y0, avail_w, h))
            return h
        wl, hl = pair_hints[0].width(), pair_hints[0].height()
        wr, hr = pair_hints[1].width(), pair_hints[1].height()
        if wl + sp + wr <= avail_w:
            row_h = max(hl, hr)
            half_l = (avail_w - sp) // 2
            half_r = avail_w - sp - half_l
            if half_l >= wl and half_r >= wr:
                pw_l, pw_r = half_l, half_r
            else:
                slack = avail_w - sp - wl - wr
                pw_l = wl + slack // 2
                pw_r = avail_w - sp - pw_l
            if apply:
                pair_items[0].setGeometry(QRect(x0, y0, pw_l, row_h))
                pair_items[1].setGeometry(QRect(x0 + pw_l + sp, y0, pw_r, row_h))
            return row_h
        return self._stack_full_width(pair_items, pair_hints, row_rect, apply=apply)


class BoundedFitScrollArea(QScrollArea):
    """Scroll area that keeps its inner widget width locked to viewport and height bounded."""

    viewport_resized = Signal()

    def __init__(
        self,
        *,
        max_body_height: int,
        min_target_height: int = 24,
        min_readable_height: int = 48,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._max_body_height = max_body_height
        self._min_target_height = min_target_height
        self._min_readable_height = min_readable_height
        self._last_viewport_size = (-1, -1)
        self._target_height = min_target_height
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setMinimumHeight(0)
        self.setMaximumHeight(max_body_height)
        self.viewport().setObjectName("AgentCardScrollViewport")
        self.viewport().setStyleSheet(
            "QWidget#AgentCardScrollViewport { background: transparent; }"
        )

    @property
    def max_body_height(self) -> int:
        return self._max_body_height

    @property
    def min_target_height(self) -> int:
        return self._min_target_height

    @property
    def target_height(self) -> int:
        return self._target_height

    @property
    def min_readable_height(self) -> int:
        return min(self._target_height, self._min_readable_height)

    def target_height_for_width(self, width: int) -> int:
        w = self.widget()
        if w is None:
            return self._min_target_height
        m = self.contentsMargins()
        inner_w = max(120, width - m.left() - m.right())
        body_h = body_height_for_width(w, inner_w)
        return max(self._min_target_height, min(self._max_body_height, body_h + 4))

    def min_readable_height_for_width(self, width: int) -> int:
        return min(self.target_height_for_width(width), self._min_readable_height)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, arg__1: int) -> int:
        return self.target_height_for_width(arg__1)

    def set_target_height(self, height: int) -> None:
        target = max(self._min_target_height, min(self._max_body_height, height))
        if target == self._target_height:
            return
        self._target_height = target
        self.updateGeometry()

    def sizeHint(self) -> QSize:
        w = self.contentsRect().width()
        if w >= 120:
            return QSize(w, self.target_height_for_width(w))
        hint = super().sizeHint()
        return QSize(hint.width(), self._target_height)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, 0)

    def _sync_inner_width(self) -> None:
        w = self.widget()
        if w is not None:
            vw = max(120, self.viewport().width())
            if w.minimumWidth() != vw or w.maximumWidth() != vw:
                w.setFixedWidth(vw)

    def setWidget(self, widget: QWidget) -> None:
        super().setWidget(widget)
        self._sync_inner_width()

    def resizeEvent(self, arg__1: QResizeEvent) -> None:
        super().resizeEvent(arg__1)
        self._sync_inner_width()

    def viewportEvent(self, arg__1: QEvent) -> bool:
        handled = super().viewportEvent(arg__1)
        if arg__1.type() == QEvent.Type.Resize:
            size = (self.viewport().width(), self.viewport().height())
            self._sync_inner_width()
            if size != self._last_viewport_size:
                self._last_viewport_size = size
                self.viewport_resized.emit()
        return handled


def fit_scroll_body(
    scroll: BoundedFitScrollArea,
    body: QWidget,
    body_layout: QVBoxLayout,
) -> None:
    """Recompute wrapped body dimensions and sync ``scroll`` target and scrollbar width."""
    invalidate_layout_tree(body)
    contents_w = scroll.contentsRect().width()
    if contents_w < 120:
        parent = scroll.parentWidget()
        parent_w = parent.contentsRect().width() - 20 if parent is not None else 0
        contents_w = parent_w if parent_w >= 120 else 260
    full_w = max(120, contents_w)
    vp_w = scroll.viewport().width()
    vp_w = full_w if vp_w < 120 else vp_w

    h_full = body_height_for_width(body, full_w)
    target = max(scroll.min_target_height, min(scroll.max_body_height, h_full + 4))
    scroll.set_target_height(target)

    vp_h = scroll.viewport().height()
    avail_h = vp_h if (scroll.isVisible() and vp_h > 0) else target
    constrained_h = min(target, avail_h)
    needs_scroll = h_full + 4 > scroll.max_body_height or h_full > avail_h
    if needs_scroll:
        body_w = vp_w
        body_h = body_height_for_width(body, body_w)
    else:
        body_w = full_w
        body_h = h_full

    if body.minimumWidth() != body_w or body.maximumWidth() != body_w:
        body.setFixedWidth(body_w)
    if body.minimumHeight() != body_h:
        body.setMinimumHeight(body_h)
    body_layout.activate()
    body.resize(body_w, max(constrained_h, body_h))

    new_vp_w = scroll.viewport().width()
    if needs_scroll and new_vp_w >= 120 and new_vp_w != body_w:
        body_w = new_vp_w
        body.setFixedWidth(body_w)
        invalidate_layout_tree(body)
        body_h = body_height_for_width(body, body_w)
        if body.minimumHeight() != body_h:
            body.setMinimumHeight(body_h)
        body_layout.activate()
        body.resize(body_w, max(constrained_h, body_h))


class CardRootLayout(QLayout):
    """Card root layout keeping headers and action bars unclipped while shrinking scroll."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._entries: list[tuple[QLayoutItem, int]] = []
        self._spacing = 6

    def setSpacing(self, arg__1: int) -> None:
        self._spacing = max(0, arg__1)
        self.invalidate()

    def spacing(self) -> int:
        return self._spacing

    def addItem(self, arg__1: QLayoutItem) -> None:
        self._entries.append((arg__1, 0))

    def add_widget(self, widget: QWidget, stretch: int = 0) -> None:
        self.addChildWidget(widget)
        self._entries.append((QWidgetItem(widget), stretch))

    def add_layout(self, layout: QLayout, stretch: int = 0) -> None:
        self.addChildLayout(layout)
        self._entries.append((layout, stretch))

    def count(self) -> int:
        return len(self._entries)

    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._entries):
            return self._entries[index][0]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._entries):
            return self._entries.pop(index)[0]
        return None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def _visible_entries(self) -> list[tuple[QLayoutItem, int]]:
        vis: list[tuple[QLayoutItem, int]] = []
        for item, stretch in self._entries:
            w = item.widget()
            if w is None or not w.isHidden():
                vis.append((item, stretch))
        return vis

    @staticmethod
    def _item_hfw(item: QLayoutItem, width: int) -> int:
        w = item.widget()
        if w is not None:
            w.ensurePolished()
            if w.hasHeightForWidth():
                h = w.heightForWidth(width)
                if h > 0:
                    return h
        if item.hasHeightForWidth():
            h = item.heightForWidth(width)
            if h > 0:
                return h
        return max(item.sizeHint().height(), item.minimumSize().height())

    def _inner_width_and_overhead(self, width: int, visible_count: int) -> tuple[int, int]:
        m = self.contentsMargins()
        parent = self.parentWidget()
        cm = parent.contentsMargins() if parent is not None else m
        cm_lr = (cm.left() + cm.right()) if parent is not None else 0
        cm_tb = (cm.top() + cm.bottom()) if parent is not None else 0
        inner_w = max(1, width - m.left() - m.right() - cm_lr)
        overhead = m.top() + m.bottom() + cm_tb + self._spacing * max(0, visible_count - 1)
        return inner_w, overhead

    def heightForWidth(self, arg__1: int) -> int:
        vis = self._visible_entries()
        if not vis:
            return 0
        inner_w, overhead = self._inner_width_and_overhead(max(1, arg__1), len(vis))
        return overhead + sum(self._item_hfw(item, inner_w) for item, _ in vis)

    def minimum_height_for_width(self, width: int) -> int:
        vis = self._visible_entries()
        if not vis:
            return 0
        inner_w, overhead = self._inner_width_and_overhead(max(1, width), len(vis))
        total = overhead
        for item, stretch in vis:
            w = item.widget()
            if stretch > 0 and isinstance(w, BoundedFitScrollArea):
                total += w.min_readable_height_for_width(inner_w)
            else:
                total += self._item_hfw(item, inner_w)
        return total

    def sizeHint(self) -> QSize:
        parent = self.parentWidget()
        w = parent.width() if parent is not None and parent.width() >= 120 else 300
        return QSize(w, self.heightForWidth(w))

    def minimumSize(self) -> QSize:
        m = self.contentsMargins()
        return QSize(0, m.top() + m.bottom())

    def setGeometry(self, arg__1: QRect) -> None:
        super().setGeometry(arg__1)
        m = self.contentsMargins()
        eff = arg__1.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        if eff.width() < 1:
            return
        vis = self._visible_entries()
        if not vis:
            return
        sp = self._spacing
        inner_w = eff.width()
        prefs = [self._item_hfw(item, inner_w) for item, _ in vis]
        fixed_total = sum(h for (_, stretch), h in zip(vis, prefs, strict=True) if stretch <= 0)
        avail_stretch = max(0, eff.height() - fixed_total - sp * max(0, len(vis) - 1))
        stretch_idxs = [idx for idx, (_, stretch) in enumerate(vis) if stretch > 0]
        heights = list(prefs)
        if stretch_idxs:
            pref_stretch = sum(prefs[idx] for idx in stretch_idxs)
            if avail_stretch < pref_stretch:
                # Shrink only stretchable scroll items, keeping headers and action bars exact.
                rem = avail_stretch
                for pos, idx in enumerate(stretch_idxs):
                    if pos == len(stretch_idxs) - 1:
                        heights[idx] = max(0, rem)
                    else:
                        share = (avail_stretch * prefs[idx]) // max(1, pref_stretch)
                        heights[idx] = max(0, min(prefs[idx], share))
                        rem -= heights[idx]

        y = eff.y()
        for idx, ((item, _), h) in enumerate(zip(vis, heights, strict=True)):
            if idx > 0:
                y += sp
            item.setGeometry(QRect(eff.x(), y, inner_w, max(0, h)))
            y += max(0, h)


def card_minimum_usable_height(card: QWidget, width: int) -> int:
    """Return minimum non-clipping height for an inline card (chrome + readable body floor)."""
    lay = card.layout()
    if isinstance(lay, CardRootLayout):
        return max(48, lay.minimum_height_for_width(width))
    pref = body_height_for_width(card, width)
    scroll = getattr(card, "_scroll", None)
    if isinstance(scroll, BoundedFitScrollArea):
        cm = card.contentsMargins()
        lm_lr = (lay.contentsMargins().left() + lay.contentsMargins().right()) if lay else 0
        scroll_w = max(120, width - cm.left() - cm.right() - lm_lr)
        scroll_pref = scroll.target_height_for_width(scroll_w)
        scroll_min = scroll.min_readable_height_for_width(scroll_w)
        reducible = max(0, scroll_pref - scroll_min)
        return max(48, pref - reducible)
    return max(48, pref)
