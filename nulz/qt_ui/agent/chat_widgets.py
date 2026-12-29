"""Low-level Qt widget primitives for AgentChatDock."""

from __future__ import annotations

import math
import re

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt, QTimer, Signal
from PySide6.QtGui import (
    QImageWriter,
    QKeyEvent,
    QResizeEvent,
    QShowEvent,
    QTextOption,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QFrame,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QToolButton,
    QWidget,
)

from nulz.qt_ui.agent._helpers import clipboard_image

NEAR_BOTTOM_PX = 48


def _format_duration_ms(ms: int) -> str:
    if ms <= 0:
        return ""
    if ms < 1000:
        return f"{ms} ms"
    return f"{ms / 1000.0:.1f}s"


def plain_notification_preview(text: str, max_len: int = 160) -> str:
    """Strip Markdown syntax and clip text cleanly for desktop notifications."""
    raw = (text or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(r"```[\s\S]*?```", " [code] ", raw)
    cleaned = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"^\s{0,3}#{1,6}\s+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*[-*+]\s+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"[`*_~]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) <= max_len:
        return cleaned
    clipped = cleaned[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    if len(clipped) < max_len // 2:
        clipped = cleaned[: max_len - 1].rstrip()
    return f"{clipped}\u2026"


class _PromptInput(QPlainTextEdit):
    """Multi-line prompt editor: Enter sends, Shift+Enter inserts newline, Ctrl+V pastes images."""

    submit_requested = Signal()
    image_pasted = Signal(bytes)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
            event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            self.submit_requested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_V and (
            event.modifiers()
            & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        ):
            img = clipboard_image()
            if img is not None:
                ba = QByteArray()
                buf = QBuffer(ba)
                buf.open(QIODevice.OpenModeFlag.WriteOnly)
                ok = QImageWriter(buf, QByteArray(b"PNG")).write(img)
                buf.close()
                if ok and not ba.isEmpty():
                    self.image_pasted.emit(bytes(ba.data()))
                    event.accept()
                    return
        super().keyPressEvent(event)


class _ElidedChipButton(QPushButton):
    """PushButton that elides overflow text to fit narrow chat dock width without expanding."""

    def __init__(self, full_text: str, parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self._full_text = full_text
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(40)
        self.setToolTip(full_text)
        self._apply_elide()

    def set_full_text(self, full_text: str) -> None:
        self._full_text = full_text
        self.setToolTip(full_text)
        self._apply_elide()

    def _apply_elide(self) -> None:
        avail = max(32, self.width() - 16)
        super().setText(
            self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._apply_elide()


class _FitWidthScrollArea(QScrollArea):
    """QScrollArea that strictly locks its inner feed widget width to the viewport."""

    viewport_resized = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def _sync_widget_width(self) -> None:
        w = self.widget()
        if w is not None:
            vw = max(120, self.viewport().width())
            if w.minimumWidth() != vw or w.maximumWidth() != vw:
                w.setFixedWidth(vw)

    def setWidget(self, widget: QWidget) -> None:
        super().setWidget(widget)
        self._sync_widget_width()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_widget_width()
        self.viewport_resized.emit()


class _AutoHeightBrowser(QTextBrowser):
    """Frameless QTextBrowser that fits its rendered document height cleanly."""

    def __init__(self, parent: QWidget | None = None, *, max_height: int | None = None) -> None:
        super().__init__(parent)
        self._max_height = max_height
        self._fitting = False
        self._last_width: int = -1
        self._fit_scheduled = False
        self._overflow_pad: int = 0
        self._overflow_scheduled = False
        self._fit_scheduled = False
        self.setObjectName("AgentMarkdownView")
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
            if max_height is not None
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.setLineWrapMode(QTextBrowser.LineWrapMode.WidgetWidth)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(36)
        self.document().setDocumentMargin(0.0)
        self.document().setIndentWidth(16.0)
        opt = self.document().defaultTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDefaultTextOption(opt)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._max_height is None:
            event.ignore()
            return
        super().wheelEvent(event)

    def _schedule_fit_height(self) -> None:
        if not self._fit_scheduled:
            self._fit_scheduled = True
            QTimer.singleShot(0, self, self._run_scheduled_fit)

    def _run_scheduled_fit(self) -> None:
        self._fit_scheduled = False
        self._fit_height()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._schedule_fit_height()

    def setHtml(self, text: str) -> None:
        self._overflow_pad = 0
        super().setHtml(text)
        self._fit_height()
        self._schedule_fit_height()

    def _vertical_chrome(self) -> int:
        margins = self.contentsMargins()
        extra = self.frameWidth() * 2 + margins.top() + margins.bottom()
        if (
            self.isVisible()
            and self.viewport().height() > 0
            and self.height() >= self.viewport().height()
        ):
            delta = self.height() - self.viewport().height()
            if 0 <= delta <= 32:
                extra = max(extra, delta)
        return extra

    def _apply_fixed_height(self, target: int) -> bool:
        if self.minimumHeight() != target or self.maximumHeight() != target:
            self.setFixedHeight(target)
            return True
        return False

    def _fit_height(self) -> None:
        if self._fitting:
            return
        self._fitting = True
        try:
            vw = self.viewport().width()
            if vw > 20:
                if vw != self._last_width:
                    self._last_width = vw
                    self._overflow_pad = 0
                if abs(self.document().textWidth() - float(vw)) > 0.5:
                    self.document().setTextWidth(float(vw))
            extra = self._vertical_chrome()
            base_target = max(14, math.ceil(self.document().size().height()) + extra)
            if self._max_height is not None:
                if self._apply_fixed_height(min(base_target, self._max_height)):
                    self.updateGeometry()
                return

            changed = self._apply_fixed_height(base_target + self._overflow_pad)
            vbar = self.verticalScrollBar()
            if vbar.value() != 0:
                vbar.setValue(0)
            if changed:
                self.updateGeometry()
            if self.isVisible() and not self._overflow_scheduled:
                self._overflow_scheduled = True
                QTimer.singleShot(0, self, self._absorb_residual_overflow)
        finally:
            self._fitting = False

    def _absorb_residual_overflow(self) -> None:
        self._overflow_scheduled = False
        if self._fitting or self._max_height is not None or not self.isVisible():
            return
        vw = self.viewport().width()
        if vw <= 20 or (self._last_width > 0 and vw != self._last_width):
            return
        extra = self._vertical_chrome()
        doc_h = math.ceil(self.document().size().height())
        base_target = max(14, doc_h + extra)
        expected_vp = base_target + self._overflow_pad - extra
        if self.viewport().height() < expected_vp - 4:
            return
        vbar = self.verticalScrollBar()
        overflow = vbar.maximum()
        if 0 < overflow <= 28 and self._overflow_pad + overflow <= 32:
            self._fitting = True
            try:
                self._overflow_pad = min(32, self._overflow_pad + overflow)
                target = base_target + self._overflow_pad
                self.setFixedHeight(target)
                if vbar.value() != 0:
                    vbar.setValue(0)
                self.updateGeometry()
            finally:
                self._fitting = False
        elif vbar.value() != 0:
            vbar.setValue(0)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        vw = max(40, self.viewport().width())
        if vw != self._last_width:
            self._last_width = vw
            self._overflow_pad = 0
            self.document().setTextWidth(float(vw))
            self._fit_height()


class _HorizontalTableBrowser(QTextBrowser):
    """Wide GFM table viewer with horizontal scrolling and no vertical scroll lock."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._fitting = False
        self._last_width: int = -1
        self._fit_scheduled = False
        self.setObjectName("AgentMarkdownView")
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setLineWrapMode(QTextBrowser.LineWrapMode.NoWrap)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(40)
        self.document().setDocumentMargin(0.0)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)

    def wheelEvent(self, event: QWheelEvent) -> None:
        hbar = self.horizontalScrollBar()
        if hbar.maximum() > 0:
            px = event.pixelDelta()
            ang = event.angleDelta()
            dx = px.x() if not px.isNull() else ang.x()
            dy = px.y() if not px.isNull() else ang.y()
            shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            if shift and dy != 0:
                step = -dy if not px.isNull() else -int(dy / 2)
                hbar.setValue(max(0, min(hbar.maximum(), hbar.value() + step)))
                event.accept()
                return
            if abs(dx) > abs(dy) and dx != 0:
                super().wheelEvent(event)
                return
        event.ignore()

    def _schedule_fit_height(self) -> None:
        if not self._fit_scheduled:
            self._fit_scheduled = True
            QTimer.singleShot(0, self, self._run_scheduled_fit)

    def _run_scheduled_fit(self) -> None:
        self._fit_scheduled = False
        self._fit_height()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._schedule_fit_height()

    def setHtml(self, text: str) -> None:
        super().setHtml(text)
        self._fit_height()
        self._schedule_fit_height()

    def _fit_height(self) -> None:
        if self._fitting:
            return
        self._fitting = True
        try:
            self.document().setTextWidth(-1.0)
            ideal_w = self.document().idealWidth()
            vw = max(40, self.viewport().width())
            needs_hbar = ideal_w > float(vw) + 1.0
            doc_h = math.ceil(self.document().size().height())
            margins = self.contentsMargins()
            extra = self.frameWidth() * 2 + margins.top() + margins.bottom()
            hbar_h = (
                (max(12, self.horizontalScrollBar().sizeHint().height()) + 2) if needs_hbar else 0
            )
            target = max(24, doc_h + extra + hbar_h + 2)
            if self.minimumHeight() != target or self.maximumHeight() != target:
                self.setFixedHeight(target)
                self.updateGeometry()
            vbar = self.verticalScrollBar()
            if vbar.value() != 0:
                vbar.setValue(0)
        finally:
            self._fitting = False

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        vw = max(40, self.viewport().width())
        if vw != self._last_width:
            self._last_width = vw
            self._fit_height()


class _ElidedToolButton(QToolButton):
    """QToolButton that elides its label cleanly on the right to fit narrow containers."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(36)

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(text)
        self._apply_elide()

    def _apply_elide(self) -> None:
        avail = max(40, self.width() - self.iconSize().width() - 22)
        super().setText(
            self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._apply_elide()
