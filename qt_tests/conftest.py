"""Destroy leaked top-level Qt widgets and flush DeferredDelete between offscreen tests.

Qt's QApplication.processEvents() alone does not dispatch QEvent.DeferredDelete
posted at the same event-loop nesting level, and unparented dialogs or helper
top-level widgets created during a test remain registered with QApplication
until closed and deleted. Without per-test teardown, thousands of stale widgets
accumulate across qt_tests and make subsequent global stylesheet re-polishes
O(N^2) slower.
"""

from __future__ import annotations

import contextlib
import gc
import os
import sys
from pathlib import Path

import pytest


def pytest_configure() -> None:
    """Make system fonts available before offscreen tests create QApplication."""
    if sys.platform != "win32" or "QT_QPA_FONTDIR" in os.environ:
        return
    fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    if fonts.is_dir():
        os.environ["QT_QPA_FONTDIR"] = str(fonts)


@pytest.fixture(autouse=True)
def _cleanup_qt_top_level_widgets():
    yield
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return
    for _ in range(3):
        for widget in list(app.topLevelWidgets()):
            shutdown = getattr(widget, "shutdown", None)
            if callable(shutdown):
                with contextlib.suppress(Exception):
                    shutdown()
            with contextlib.suppress(Exception):
                widget.close()
            with contextlib.suppress(Exception):
                widget.deleteLater()
        gc.collect()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        if not app.topLevelWidgets():
            break
