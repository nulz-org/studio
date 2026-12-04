"""Native desktop notification helper using PySide6-Essentials QSystemTrayIcon and OS fallbacks."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QStyle, QSystemTrayIcon, QWidget

from tools.can_dashboard import PRODUCT_NAME


def _is_headless() -> bool:
    qpa = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
    return qpa in {"offscreen", "minimal", "vnc"}


class DesktopNotifier:
    """Delivers unobtrusive OS notifications when the agent finishes or awaits input."""

    def __init__(self, window: QWidget) -> None:
        self._window = window
        self._tray: QSystemTrayIcon | None = None

    def _ensure_tray(self) -> QSystemTrayIcon | None:
        if _is_headless():
            return None
        if self._tray is not None:
            return self._tray
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        if not QSystemTrayIcon.supportsMessages():
            return None
        icon = self._window.windowIcon()
        if icon.isNull():
            app = QApplication.instance()
            if app is not None:
                icon = app.windowIcon()
        if icon.isNull():
            icon = self._window.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
        tray = QSystemTrayIcon(QIcon(icon), self._window)
        tray.setToolTip(PRODUCT_NAME)
        tray.messageClicked.connect(self._activate_window)
        tray.show()
        self._tray = tray
        return tray

    def _activate_window(self) -> None:
        try:
            self._window.showNormal()
            self._window.raise_()
            self._window.activateWindow()
        except Exception:
            pass

    def notify(
        self,
        title: str,
        body: str,
        *,
        enabled: bool = True,
        only_when_inactive: bool = True,
    ) -> bool:
        """Show a desktop notification. Returns True if dispatched."""
        if not enabled or _is_headless():
            return False
        if only_when_inactive and self._window.isActiveWindow():
            return False

        clean_title = (title or PRODUCT_NAME).strip()[:100]
        clean_body = " ".join((body or "").split())[:220]
        if not clean_body:
            clean_body = clean_title

        try:
            QApplication.alert(self._window, 0)
        except Exception:
            pass

        if sys.platform == "darwin":
            osascript = shutil.which("osascript")
            if osascript:
                esc_title = clean_title.replace("\\", "\\\\").replace('"', '\\"')
                esc_body = clean_body.replace("\\", "\\\\").replace('"', '\\"')
                script = f'display notification "{esc_body}" with title "{esc_title}"'
                try:
                    subprocess.Popen(
                        [osascript, "-e", script],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        close_fds=True,
                    )
                    return True
                except OSError:
                    pass

        tray = self._ensure_tray()
        if tray is not None:
            try:
                tray.showMessage(
                    clean_title,
                    clean_body,
                    QSystemTrayIcon.MessageIcon.Information,
                    5000,
                )
                return True
            except Exception:
                return False
        return False

    def shutdown(self) -> None:
        if self._tray is not None:
            try:
                self._tray.hide()
                self._tray.deleteLater()
            except Exception:
                pass
            self._tray = None
