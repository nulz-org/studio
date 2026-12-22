"""Native desktop notification helper using PySide6-Essentials QSystemTrayIcon.

Avoids macOS ``osascript`` (which attributes notifications to Script Editor and
launches Script Editor on click) and uses the unified dashboard app icon
for both the tray icon and notification banners across macOS, Windows, and Linux.
"""

from __future__ import annotations

import contextlib
import os
from typing import TYPE_CHECKING

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

from nulz import PRODUCT_NAME
from nulz import logfile as dashboard_log
from nulz.qt_ui.icons import render_app_icon, render_tray_icon

if TYPE_CHECKING:
    from collections.abc import Callable

LOG = dashboard_log.logger()


def _is_headless() -> bool:
    qpa = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
    return qpa in {"offscreen", "minimal", "vnc"}


class DesktopNotifier:
    """Delivers OS notifications when the window is unfocused or the chat dock is hidden."""

    def __init__(self, window: QWidget) -> None:
        self._window = window
        self._tray: QSystemTrayIcon | None = None
        self._tray_menu: QMenu | None = None
        self._pending_on_click: Callable[[], None] | None = None

    def _app_icon(self) -> QIcon:
        icon = self._window.windowIcon()
        if icon.isNull():
            app = QApplication.instance()
            if isinstance(app, QApplication):
                icon = app.windowIcon()
        if icon.isNull():
            try:
                icon = render_app_icon()
            except Exception:
                LOG.debug("failed to render fallback app icon for notification", exc_info=True)
                icon = QIcon()
        return icon

    def _ensure_tray(self) -> QSystemTrayIcon | None:
        if _is_headless():
            return None
        if self._tray is not None:
            return self._tray
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        if not QSystemTrayIcon.supportsMessages():
            return None
        icon = render_tray_icon()
        if icon.isNull():
            icon = self._app_icon()
        tray = QSystemTrayIcon(QIcon(icon), self._window)
        tray.setToolTip(PRODUCT_NAME)
        menu = QMenu(self._window)
        menu.addAction(f"Show {PRODUCT_NAME}", self._activate_window)
        menu.addSeparator()
        menu.addAction("Quit", self._window.close)
        tray.setContextMenu(menu)
        tray.messageClicked.connect(self._on_message_clicked)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray
        self._tray_menu = menu
        return tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._activate_window()

    def _on_message_clicked(self) -> None:
        self._activate_window()
        cb = self._pending_on_click
        self._pending_on_click = None
        if callable(cb):
            try:
                cb()
            except Exception:
                LOG.debug("notification click callback raised", exc_info=True)

    def _activate_window(self) -> None:
        with contextlib.suppress(RuntimeError):
            if self._window.isMinimized():
                self._window.showNormal()
            else:
                self._window.show()
            self._window.raise_()
            self._window.activateWindow()

    def should_notify(
        self,
        *,
        only_when_inactive: bool = True,
        is_surface_visible: bool = True,
    ) -> bool:
        """Return True when a desktop notification should be shown.

        Suppresses notifications only when the dashboard window is active
        (focused) AND the target surface (e.g. AI Chat dock) is already visible.
        """
        if not only_when_inactive:
            return True
        window_active = bool(self._window.isActiveWindow())
        return (not window_active) or (not is_surface_visible)

    def notify(  # noqa: PLR0913
        self,
        title: str,
        body: str,
        *,
        enabled: bool = True,
        only_when_inactive: bool = True,
        is_surface_visible: bool = True,
        on_click: Callable[[], None] | None = None,
    ) -> bool:
        """Show a desktop notification with the unified app icon. Returns True if dispatched."""
        if not enabled or _is_headless():
            return False
        if not self.should_notify(
            only_when_inactive=only_when_inactive,
            is_surface_visible=is_surface_visible,
        ):
            return False

        clean_title = (title or PRODUCT_NAME).strip()[:100]
        clean_body = " ".join((body or "").split())[:220]
        if not clean_body:
            clean_body = clean_title

        self._pending_on_click = on_click

        if not self._window.isActiveWindow():
            with contextlib.suppress(RuntimeError):
                QApplication.alert(self._window, 0)

        tray = self._ensure_tray()
        if tray is not None:
            icon = self._app_icon()
            try:
                if not icon.isNull():
                    tray.showMessage(clean_title, clean_body, icon, 5000)
                else:
                    tray.showMessage(
                        clean_title,
                        clean_body,
                        QSystemTrayIcon.MessageIcon.Information,
                        5000,
                    )
            except RuntimeError:
                return False
            else:
                return True
        return False

    def shutdown(self) -> None:
        self._pending_on_click = None
        if self._tray is not None:
            with contextlib.suppress(RuntimeError):
                self._tray.hide()
                self._tray.deleteLater()
            self._tray = None
        if self._tray_menu is not None:
            with contextlib.suppress(RuntimeError):
                self._tray_menu.deleteLater()
            self._tray_menu = None
