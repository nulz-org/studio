"""Shared internal typing and Qt helpers for telemetry widget cards."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, cast

from PySide6.QtWidgets import QApplication

if TYPE_CHECKING:
    from PySide6.QtCore import QMimeData
    from PySide6.QtGui import QClipboard, QImage
    from PySide6.QtWidgets import QScrollBar

    from nulz.controller import DashboardController


def as_controller(controller: object) -> DashboardController:
    """Narrow an untyped ``WidgetRenderContext.controller`` to ``DashboardController``."""
    return cast("DashboardController", controller)


def controller_monotonic(controller: object) -> float:
    """Return ``controller.clock.monotonic()`` when available, else ``time.monotonic()``."""
    clock = getattr(controller, "clock", None)
    mono_fn = getattr(clock, "monotonic", None)
    if callable(mono_fn):
        return float(mono_fn())
    return time.monotonic()


def _opt_clipboard(clipboard: QClipboard | None) -> QClipboard | None:
    return clipboard


def _opt_mime(mime: QMimeData | None) -> QMimeData | None:
    return mime


def opt_scrollbar(scrollbar: QScrollBar | None) -> QScrollBar | None:
    """Preserve runtime ``None`` checks for ``QScrollBar`` accessors under strict stubs."""
    return scrollbar


def clipboard_image() -> QImage | None:
    """Return a non-null ``QImage`` from the system clipboard, or ``None``."""
    clipboard = _opt_clipboard(QApplication.clipboard())
    if clipboard is None:
        return None
    mime = _opt_mime(clipboard.mimeData())
    if mime is None or not mime.hasImage():
        return None
    img = clipboard.image()
    return None if img.isNull() else img
