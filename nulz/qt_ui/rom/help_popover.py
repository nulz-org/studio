"""Unified click-to-open help popover anchored pixel-accurately to ROM (?) buttons."""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QVBoxLayout, QWidget

from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px

_ACTIVE_POPOVER: HelpPopover | None = None
_ACTIVE_ANCHOR_ID: int | None = None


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
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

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

    def closeEvent(self, event) -> None:  # type: ignore[override]
        global _ACTIVE_POPOVER, _ACTIVE_ANCHOR_ID
        if _ACTIVE_POPOVER is self:
            _ACTIVE_POPOVER = None
            _ACTIVE_ANCHOR_ID = None
        super().closeEvent(event)


def hide_help_popover() -> None:
    """Close any currently open ROM help popover."""
    global _ACTIVE_POPOVER, _ACTIVE_ANCHOR_ID
    pop = _ACTIVE_POPOVER
    _ACTIVE_POPOVER = None
    _ACTIVE_ANCHOR_ID = None
    if pop is not None:
        try:
            pop.close()
        except RuntimeError:
            pass


def show_help_popover(
    anchor: QWidget,
    text: str,
    *,
    theme: ThemeTokens = DARK_THEME,
) -> HelpPopover | None:
    """Toggle/show a click-anchored help popover directly adjacent to ``anchor``."""
    global _ACTIVE_POPOVER, _ACTIVE_ANCHOR_ID
    clean = (text or "").strip()
    if not clean:
        hide_help_popover()
        return None
    anchor_id = id(anchor)
    if _ACTIVE_POPOVER is not None and _ACTIVE_ANCHOR_ID == anchor_id:
        try:
            if _ACTIVE_POPOVER.isVisible():
                hide_help_popover()
                return None
        except RuntimeError:
            pass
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

    screen = anchor.screen() or QApplication.primaryScreen()
    if screen is not None:
        avail = screen.availableGeometry()
        if x + pop_w > avail.right() - 6:
            x = max(avail.left() + 6, avail.right() - pop_w - 6)
        if x < avail.left() + 6:
            x = avail.left() + 6
        if y + pop_h > avail.bottom() - 6:
            if above.y() >= avail.top() + 6:
                y = above.y()
            else:
                y = max(avail.top() + 6, avail.bottom() - pop_h - 6)

    pop.move(x, y)
    _ACTIVE_POPOVER = pop
    _ACTIVE_ANCHOR_ID = anchor_id
    pop.show()
    return pop
