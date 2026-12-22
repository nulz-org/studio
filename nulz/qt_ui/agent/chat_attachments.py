"""Draft attachment chips tray and UI focus helpers for AgentChatDock."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nulz.agent.types import UiAttachment, new_agent_id
from nulz.qt_ui.agent.chat_widgets import _ElidedChipButton
from nulz.qt_ui.agent.element_picker import (
    build_channel_attachment,
    build_replay_attachment,
    build_rom_attachment,
)
from nulz.qt_ui.agent.markdown_view import decode_deeplink_target
from nulz.qt_ui.docks import CHANNEL_MIME_TYPE
from nulz.qt_ui.icons import render_icon

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtCore import QMimeData, QUrl

    from nulz.agent.chat_agent import ChatAgent
    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.qt_ui.theme import ThemeTokens

ROM_TABLE_MIME_TYPE = "application/x-nulz-rom-table-id"


def open_chat_deeplink(window: DashboardMainWindow, agent: ChatAgent, url: QUrl) -> None:
    """Open ``rom://`` or ``replay://`` deeplinks clicked in chat message bubbles."""
    scheme, target = decode_deeplink_target(url.toString())
    if scheme == "rom" and target:
        try:
            agent.bridge.open_rom_table_widget(target)
        except Exception as error:  # noqa: BLE001
            window.toasts.push(f"Cannot open ROM table {target}: {error}")
    elif scheme == "replay" and target:
        try:
            sec = float(target)
        except ValueError:
            return
        if window.controller.player is not None:
            window.controller.replay_seek(sec, keep_recording=True)
            window.toasts.push(f"Seeked replay to {sec:.2f}s")


def can_accept_attachment_mime(md: QMimeData) -> bool:
    """Return True if drag/drop MIME data contains an attachable channel, ROM table, or file."""
    return md.hasFormat(CHANNEL_MIME_TYPE) or md.hasFormat(ROM_TABLE_MIME_TYPE) or md.hasUrls()


def handle_attachment_mime_drop(
    md: QMimeData,
    window: DashboardMainWindow,
    agent: ChatAgent,
    add_attachment: Callable[[UiAttachment], bool],
) -> bool:
    """Process dropped channel, ROM table, or local file URLs into chat draft attachments."""
    if md.hasFormat(CHANNEL_MIME_TYPE):
        key = bytes(md.data(CHANNEL_MIME_TYPE).data()).decode("utf-8", "ignore").strip()
        if key:
            add_attachment(build_channel_attachment(window, key))
            return True
    if md.hasFormat(ROM_TABLE_MIME_TYPE):
        tid = bytes(md.data(ROM_TABLE_MIME_TYPE).data()).decode("utf-8", "ignore").strip()
        if tid:
            att = build_rom_attachment(window, tid)
            if att is not None:
                add_attachment(att)
            return True
    if md.hasUrls():
        attached = False
        for url in md.urls():
            if url.isLocalFile():
                att = make_local_file_attachment(agent, Path(url.toLocalFile()))
                if att is not None and add_attachment(att):
                    attached = True
        return attached
    return False


def focus_attachment_in_window(
    window: DashboardMainWindow,
    agent: ChatAgent,
    att: UiAttachment,
) -> None:
    """Jump back from an attachment chip to its source element in the dashboard UI."""
    payload = att.payload or {}
    if att.kind in {"rom_table", "rom_cells"} and payload.get("table_id"):
        cells = [
            (int(c[0]), int(c[1]))
            for c in (payload.get("cells") or ())
            if isinstance(c, (list, tuple)) and len(c) == 2
        ]
        agent.bridge.open_rom_table_widget(str(payload["table_id"]), select_cells=cells)
    elif att.kind == "widget" and payload.get("widget_id"):
        agent.bridge.focus_widget(str(payload["widget_id"]))
    elif att.kind == "replay_range" and payload.get("position_s") is not None:
        if window.controller.player is not None:
            window.controller.replay_seek(float(payload["position_s"]), keep_recording=True)
    elif att.kind == "channel" and payload.get("channel_key"):
        window.dock_host.set_dock_visible("channels", visible=True)


def attach_current_replay(
    window: DashboardMainWindow, add_fn: Callable[[UiAttachment], bool]
) -> bool:
    att = build_replay_attachment(window)
    if att is None:
        window.toasts.push("No replay is currently loaded")
        return False
    return add_fn(att)


def attach_current_rom(
    window: DashboardMainWindow,
    agent: ChatAgent,
    add_fn: Callable[[UiAttachment], bool],
) -> bool:
    focus = agent.bridge.ui_focus()
    tid = focus.active_rom_table_id
    if tid is None or tid == "":
        window.toasts.push("No active ROM table is focused")
        return False
    att = build_rom_attachment(
        window,
        tid,
        cells=list(focus.selected_rom_cells) if focus.selected_rom_cells else None,
    )
    return False if att is None else add_fn(att)


def attach_canvas_screenshot(
    window: DashboardMainWindow,
    agent: ChatAgent,
    add_fn: Callable[[UiAttachment], bool],
) -> bool:
    try:
        png_bytes, w, h = agent.bridge.capture_image("canvas", max_edge=1600)
    except Exception as error:  # noqa: BLE001
        window.toasts.push(f"Screenshot failed: {error}")
        return False
    return add_fn(make_pasted_png_attachment(agent, png_bytes, label=f"Screenshot ({w}x{h})"))


def make_pasted_png_attachment(
    agent: ChatAgent,
    png_bytes: bytes,
    *,
    label: str = "Pasted Screenshot",
) -> UiAttachment:
    aid, _path, mime, size = agent.store.store_asset_bytes(
        agent.active_session_id,
        png_bytes,
        filename="screenshot.png",
        mime_type="image/png",
    )
    return UiAttachment(
        id=new_agent_id("att"),
        kind="screenshot",
        label=label,
        dedupe_key=f"asset:{aid}",
        asset_id=aid,
        mime_type=mime,
        size_bytes=size,
    )


def make_local_file_attachment(agent: ChatAgent, path: Path) -> UiAttachment | None:
    if not path.is_file():
        return None
    aid, _dst, mime, size = agent.store.store_asset_file(agent.active_session_id, path)
    kind: Literal["screenshot", "file"] = "screenshot" if mime.startswith("image/") else "file"
    return UiAttachment(
        id=new_agent_id("att"),
        kind=kind,
        label=path.name,
        dedupe_key=f"file:{path.resolve()}",
        payload={"path": str(path)},
        asset_id=aid,
        mime_type=mime,
        size_bytes=size,
    )


class _AttachmentTray:
    """Draft UiAttachment list and removable chip rows above the chat composer."""

    def __init__(
        self,
        parent: QWidget,
        theme: ThemeTokens,
        *,
        on_changed: Callable[[], None],
        on_focus: Callable[[UiAttachment], None],
    ) -> None:
        self._parent = parent
        self._theme = theme
        self._on_changed = on_changed
        self._on_focus = on_focus
        self._items: list[UiAttachment] = []

        self.frame = QFrame(parent)
        self._layout = QVBoxLayout(self.frame)
        self._layout.setContentsMargins(8, 2, 8, 2)
        self._layout.setSpacing(3)
        self.frame.hide()

    @property
    def items(self) -> tuple[UiAttachment, ...]:
        return tuple(self._items)

    def has_items(self) -> bool:
        return bool(self._items)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        if self._items:
            self._rebuild_ui()

    def add(self, attachment: UiAttachment) -> bool:
        for existing in self._items:
            if existing.dedupe_key and existing.dedupe_key == attachment.dedupe_key:
                return False
        self._items.append(attachment)
        self._rebuild_ui()
        self._on_changed()
        return True

    def set_comment(self, attachment_id: str, comment: str) -> bool:
        for idx, att in enumerate(self._items):
            if att.id == attachment_id:
                self._items[idx] = replace(att, comment=comment.strip())
                self._rebuild_ui()
                return True
        return False

    def remove(self, attachment_id: str) -> bool:
        before = len(self._items)
        self._items = [a for a in self._items if a.id != attachment_id]
        if len(self._items) != before:
            self._rebuild_ui()
            self._on_changed()
            return True
        return False

    def clear(self) -> None:
        self._items.clear()
        self._rebuild_ui()
        self._on_changed()

    def _rebuild_ui(self) -> None:
        while self._layout.count():
            item = self._layout.takeAt(0)
            if item is None:
                break
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        if not self._items:
            self.frame.hide()
            return
        self.frame.show()
        for att in self._items:
            row_frame = QFrame(self.frame)
            row_frame.setStyleSheet(
                f"background: {self._theme.raised}; border: 1px solid {self._theme.line}; "
                "border-radius: 5px;"
            )
            row = QHBoxLayout(row_frame)
            row.setContentsMargins(6, 2, 4, 2)
            row.setSpacing(4)

            text = f"{att.label}  -  {att.comment}" if att.comment else att.label
            lbl_btn = _ElidedChipButton(text, row_frame)
            lbl_btn.setFlat(True)
            lbl_btn.setStyleSheet(
                "text-align: left; font-size: 11px; border: none; padding: 0 2px;"
            )
            lbl_btn.setToolTip(f"{text}\n(Click to focus this element in the dashboard)")
            lbl_btn.clicked.connect(lambda _c=False, a=att: self._on_focus(a))
            row.addWidget(lbl_btn, 1)

            note_btn = QToolButton(row_frame)
            note_btn.setObjectName("AgentMiniBtn")
            note_btn.setText("Note*" if att.comment else "Note")
            note_btn.setToolTip("Add or edit optional short comment for this attachment")
            note_btn.clicked.connect(lambda _c=False, a=att: self._edit_comment(a))
            row.addWidget(note_btn)

            rm_btn = QToolButton(row_frame)
            rm_btn.setObjectName("DockCloseBtn")
            rm_btn.setFixedSize(20, 20)
            rm_btn.setIcon(render_icon("close", self._theme.muted, 10))
            rm_btn.setToolTip("Remove attachment")
            rm_btn.clicked.connect(lambda _c=False, aid=att.id: self.remove(aid))
            row.addWidget(rm_btn)

            self._layout.addWidget(row_frame)

    def _edit_comment(self, att: UiAttachment) -> None:
        text, ok = QInputDialog.getText(
            self._parent,
            "Attachment Comment",
            f"Optional note for {att.label}:",
            text=att.comment,
        )
        if ok:
            self.set_comment(att.id, text)
