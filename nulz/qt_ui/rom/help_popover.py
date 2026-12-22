"""Unified click-to-open help popover anchored pixel-accurately to ROM (?) buttons."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QVBoxLayout, QWidget

from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px

if TYPE_CHECKING:
    from PySide6.QtGui import QCloseEvent


@dataclass
class _PopoverState:
    popover: HelpPopover | None = None
    anchor_id: int | None = None


_STATE = _PopoverState()


class HelpPopover(QFrame):
    """Frameless click-to-open help popup placed directly next to its (?) button."""

    def __init__(
        self,
        text: str,
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Popup
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint,
        )
        self.setObjectName("RomHelpPopover")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        layout = QVBoxLayout(self)
        pad_x = scaled_px(10)
        pad_y = scaled_px(7)
        layout.setContentsMargins(pad_x, pad_y, pad_x, pad_y)
        layout.setSpacing(0)

        self.label = QLabel(text, self)
        self.label.setWordWrap(True)
        self.label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.label.setMaximumWidth(scaled_px(340))
        layout.addWidget(self.label)

        bg = theme.dialog_bg if theme.is_dark else theme.surface
        self.setStyleSheet(
            f"QFrame#RomHelpPopover {{ background-color: {bg}; color: {theme.text}; "
            f"border: 1px solid {theme.line}; border-radius: {scaled_px(5)}px; }}"
            f"QFrame#RomHelpPopover QLabel {{ background: transparent; border: none; "
            f"color: {theme.text}; font-size: {scaled_px(11)}px; }}"
        )
        self.adjustSize()

    def closeEvent(self, event: QCloseEvent) -> None:
        if _STATE.popover is self:
            _STATE.popover = None
            _STATE.anchor_id = None
        super().closeEvent(event)


def hide_help_popover() -> None:
    """Close any currently open ROM help popover."""
    pop = _STATE.popover
    _STATE.popover = None
    _STATE.anchor_id = None
    if pop is not None:
        with contextlib.suppress(RuntimeError):
            pop.close()


def show_help_popover(
    anchor: QWidget,
    text: str,
    *,
    theme: ThemeTokens = DARK_THEME,
) -> HelpPopover | None:
    """Toggle/show a click-anchored help popover directly adjacent to ``anchor``."""
    clean = (text or "").strip()
    if not clean:
        hide_help_popover()
        return None
    anchor_id = id(anchor)
    if _STATE.popover is not None and anchor_id == _STATE.anchor_id:
        with contextlib.suppress(RuntimeError):
            if _STATE.popover.isVisible():
                hide_help_popover()
                return None
    hide_help_popover()

    pop = HelpPopover(clean, theme=theme, parent=anchor.window())
    pop.ensurePolished()
    pop.adjustSize()
    pop_w = pop.sizeHint().width()
    pop_h = pop.sizeHint().height()

    below = anchor.mapToGlobal(QPoint(0, anchor.height() + 4))
    above = anchor.mapToGlobal(QPoint(0, -pop_h - 4))
    x = below.x()
    y = below.y()

    screens = QApplication.screens()
    screen = anchor.screen() or (screens[0] if screens else None)
    if screen is not None:
        avail = screen.availableGeometry()
        if x + pop_w > avail.right() - 6:
            x = max(avail.left() + 6, avail.right() - pop_w - 6)
        x = max(x, avail.left() + 6)
        if y + pop_h > avail.bottom() - 6:
            if above.y() >= avail.top() + 6:
                y = above.y()
            else:
                y = max(avail.top() + 6, avail.bottom() - pop_h - 6)

    pop.move(x, y)
    _STATE.popover = pop
    _STATE.anchor_id = anchor_id
    pop.show()
    return pop
