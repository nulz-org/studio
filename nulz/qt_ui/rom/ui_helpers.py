"""Shared window, toast, chat attachment, and live-tuning lookup helpers for ROM widgets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from nulz.rom.live_tuning import (
    LiveTuningManagerProtocol,
    LiveTuningStatus,
    is_live_tuning_active,
    is_live_tuning_status_active,
    safe_live_status,
    safe_table_live_state,
)

if TYPE_CHECKING:
    from PySide6.QtGui import QPaintEvent, QResizeEvent, QShowEvent

    from nulz.rom.engine import RomSession


@runtime_checkable
class _ToastStackProtocol(Protocol):
    def push(self, _message: str, /) -> object: ...


@runtime_checkable
class _AgentPluginProtocol(Protocol):
    def attach_to_chat(self, _attachment: object, /) -> object: ...


def push_window_toast(widget: QWidget, message: str) -> None:
    """Push a toast notification on the owning main window when available."""
    win = widget.window()
    toasts = getattr(win, "toasts", None)
    if isinstance(toasts, _ToastStackProtocol):
        toasts.push(message)


def window_dialog_dir(widget: QWidget, key: str) -> str:
    """Return the remembered file dialog directory from the owning main window."""
    win = widget.window()
    fn = getattr(win, "dialog_dir", None)
    if callable(fn):
        res = fn(key)
        return str(res) if res is not None else ""
    return ""


def remember_window_dialog_dir(widget: QWidget, key: str, path: str) -> None:
    """Persist the chosen file dialog directory on the owning main window."""
    win = widget.window()
    fn = getattr(win, "remember_dialog_dir", None)
    if callable(fn):
        fn(key, path)


def has_agent_plugin(widget: QWidget) -> bool:
    """Return True when the owning main window hosts an AI agent plugin."""
    win = widget.window()
    return getattr(win, "agent_plugin", None) is not None


def attach_rom_table_to_chat(
    widget: QWidget,
    table_id: str,
    *,
    cells: list[tuple[int, int]] | None = None,
) -> None:
    """Attach a ROM table (and optional cell selection) to the AI chat dock."""
    win = widget.window()
    agent_plugin = getattr(win, "agent_plugin", None)
    if not isinstance(agent_plugin, _AgentPluginProtocol):
        return
    # Circular import: element_picker imports table_canvas and tree_dock.
    from nulz.qt_ui.agent.element_picker import build_rom_attachment  # noqa: PLC0415

    att = build_rom_attachment(win, table_id, cells=cells)
    if att is not None:
        agent_plugin.attach_to_chat(att)


@dataclass(frozen=True)
class LiveTuningUiState:
    """Unified UI gating snapshot for Live Tuning menus, topbar pill, and popover."""

    session: RomSession | None
    mgr: LiveTuningManagerProtocol | None
    status: LiveTuningStatus
    available: bool
    active: bool


def safe_live_error_text(mgr: LiveTuningManagerProtocol | None) -> str:
    """Read the last error string from ``mgr`` or its status snapshot safely."""
    if mgr is None:
        return ""
    direct = getattr(mgr, "last_error", "")
    if direct:
        return str(direct)
    try:
        return str(safe_live_status(mgr).last_error or "")
    except Exception:  # noqa: BLE001
        return ""


class ElidedTextLabel(QLabel):
    """Single-line QLabel that elides overflowing text while optionally pinning a right suffix."""

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        h_policy: QSizePolicy.Policy = QSizePolicy.Policy.Ignored,
        min_width: int = 0,
        pinned_suffix: str = "",
    ) -> None:
        super().__init__(text, parent)
        self._min_width = max(0, min_width)
        self._pinned_suffix = pinned_suffix
        self.setWordWrap(False)
        self.setSizePolicy(h_policy, QSizePolicy.Policy.Preferred)

    def set_pinned_suffix(self, suffix: str) -> None:
        if suffix != self._pinned_suffix:
            self._pinned_suffix = suffix
            self.update()

    def minimumSizeHint(self) -> QSize:
        base = super().minimumSizeHint()
        return QSize(min(self._min_width, base.width()), base.height())

    def _elided_display_text(self, avail_w: int) -> str:
        text = self.text()
        if not text:
            return ""
        if avail_w <= 0:
            return ""
        fm = self.fontMetrics()
        if fm.horizontalAdvance(text) <= avail_w:
            return text
        suffix = self._pinned_suffix
        if suffix and text.endswith(suffix):
            suffix_w = fm.horizontalAdvance(suffix)
            prefix_avail = avail_w - suffix_w
            if prefix_avail > fm.horizontalAdvance("\u2026"):
                prefix = text[: -len(suffix)]
                elided_prefix = fm.elidedText(prefix, Qt.TextElideMode.ElideRight, prefix_avail)
                return f"{elided_prefix}{suffix}"
        return fm.elidedText(text, Qt.TextElideMode.ElideRight, avail_w)

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setFont(self.font())
        rect = self.contentsRect()
        drawn = self._elided_display_text(rect.width())
        self.style().drawItemText(
            painter,
            rect,
            int(self.alignment()),
            self.palette(),
            self.isEnabled(),
            drawn,
            self.foregroundRole(),
        )
        painter.end()


class WrappingTextLabel(QLabel):
    """Word-wrapping QLabel whose height tracks its constrained width without vertical clipping."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        sp = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        sp.setHeightForWidth(True)
        self.setSizePolicy(sp)

    def _wrapped_height_for(self, width: int) -> int:
        if width <= 0:
            return super().sizeHint().height()
        h = super().heightForWidth(width)
        return h if h > 0 else super().sizeHint().height()

    def minimumSizeHint(self) -> QSize:
        if not self.text():
            base = super().minimumSizeHint()
            return QSize(0, base.height())
        w = self.width()
        if w > 0:
            return QSize(0, self._wrapped_height_for(w))
        base = super().minimumSizeHint()
        return QSize(0, base.height())

    def sizeHint(self) -> QSize:
        if not self.text():
            base = super().sizeHint()
            return QSize(0, base.height())
        w = self.width()
        if w > 0:
            return QSize(w, self._wrapped_height_for(w))
        return super().sizeHint()

    def setText(self, text: str) -> None:
        super().setText(text)
        self.updateGeometry()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.updateGeometry()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.updateGeometry()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.updateGeometry()


def populate_params_placeholder(
    container: QWidget,
    layout: QVBoxLayout,
    scroll_area: QScrollArea,
    message: str = "Open a ROM (.bin) to inspect parameters",
) -> None:
    """Populate a centered empty/missing-ROM placeholder inside the parameters scroll container."""
    lbl = QLabel(message, container)
    lbl.setProperty("role", "muted")
    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lbl.setWordWrap(True)
    lbl.setStyleSheet("padding: 14px;")
    layout.addWidget(lbl)
    layout.addStretch(1)
    scroll_area.setWidget(container)


__all__ = [
    "ElidedTextLabel",
    "LiveTuningUiState",
    "WrappingTextLabel",
    "attach_rom_table_to_chat",
    "has_agent_plugin",
    "is_live_tuning_active",
    "is_live_tuning_status_active",
    "populate_params_placeholder",
    "push_window_toast",
    "remember_window_dialog_dir",
    "safe_live_error_text",
    "safe_live_status",
    "safe_table_live_state",
    "window_dialog_dir",
]
