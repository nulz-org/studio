"""Shared internal Qt typing helpers for agent UI widgets and dialogs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QApplication

if TYPE_CHECKING:
    from PySide6.QtCore import QMimeData
    from PySide6.QtGui import QClipboard, QImage
    from PySide6.QtWidgets import QScrollBar


def opt_clipboard(clipboard: QClipboard | None = None) -> QClipboard | None:
    """Return the system clipboard as optional to keep runtime ``None`` guards valid."""
    return QApplication.clipboard() if clipboard is None else clipboard


def opt_mime(mime: QMimeData | None) -> QMimeData | None:
    """Preserve runtime ``None`` checks for clipboard ``QMimeData`` under strict stubs."""
    return mime


def opt_scrollbar(scrollbar: QScrollBar | None) -> QScrollBar | None:
    """Preserve runtime ``None`` checks for ``QScrollBar`` accessors under strict stubs."""
    return scrollbar


def clipboard_image() -> QImage | None:
    """Return a non-null ``QImage`` from the system clipboard, or ``None``."""
    cb = opt_clipboard()
    if cb is None:
        return None
    mime = opt_mime(cb.mimeData())
    if mime is None or not mime.hasImage():
        return None
    img = cb.image()
    return None if img.isNull() else img
