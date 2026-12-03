"""DevTools-style Pick Element mode (Alt+Shift+P) for pointing UI elements into AgentChatDock."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, Signal
from PySide6.QtWidgets import QApplication, QFrame, QToolTip, QTreeWidget, QWidget

from tools.can_dashboard.agent.types import UiAttachment, new_agent_id
from tools.can_dashboard.qt_ui.card_base import WidgetCardBase
from tools.can_dashboard.qt_ui.docks import ChannelCatalogDock
from tools.can_dashboard.qt_ui.replay_bar import ReplayScrubber, ReplayTransportBar
from tools.can_dashboard.qt_ui.rom.table_canvas import _RomTableCanvas
from tools.can_dashboard.qt_ui.rom.tree_dock import RomCalibrationTreeDock

if TYPE_CHECKING:
    from tools.can_dashboard.qt_ui.shell import DashboardMainWindow


def build_rom_attachment(
    window: DashboardMainWindow,
    table_id: str,
    *,
    cells: list[tuple[int, int]] | None = None,
) -> UiAttachment | None:
    rom_plugin = getattr(window, "rom_plugin", None)
    session = getattr(rom_plugin, "session", None)
    if session is None:
        return None
    try:
        tbl = session.table(table_id)
    except KeyError:
        return None
    if cells:
        norm_cells = sorted({(int(r), int(c)) for r, c in cells})
        suffix = (
            f" [{norm_cells[0][0]},{norm_cells[0][1]}]"
            if len(norm_cells) == 1
            else f" ({len(norm_cells)} cells)"
        )
        return UiAttachment(
            id=new_agent_id("att"),
            kind="rom_cells",
            label=f"ROM: {tbl.name}{suffix}",
            dedupe_key=f"rom_cells:{table_id}:{norm_cells[:16]}",
            payload={
                "table_id": table_id,
                "table_name": tbl.name,
                "table_type": tbl.type,
                "cells": [list(c) for c in norm_cells[:64]],
                "rom_revision": session.revision,
            },
        )
    return UiAttachment(
        id=new_agent_id("att"),
        kind="rom_table",
        label=f"ROM: {tbl.name}",
        dedupe_key=f"rom_table:{table_id}",
        payload={
            "table_id": table_id,
            "table_name": tbl.name,
            "table_type": tbl.type,
            "rom_revision": session.revision,
        },
    )


def build_channel_attachment(
    window: DashboardMainWindow, channel_key: str
) -> UiAttachment:
    cat = window.controller.catalog
    spec = cat.get(channel_key) if cat is not None else None
    label = f"CH: {spec.label}" if spec is not None else f"CH: {channel_key}"
    return UiAttachment(
        id=new_agent_id("att"),
        kind="channel",
        label=label,
        dedupe_key=f"channel:{channel_key}",
        payload={
            "channel_key": channel_key,
            "label": spec.label if spec is not None else channel_key,
            "unit": spec.unit if spec is not None else "",
            "is_virtual": bool(spec.is_virtual) if spec is not None else channel_key.startswith("fx:"),
        },
    )


def build_widget_attachment(card: WidgetCardBase) -> UiAttachment:
    spec = card.spec
    opts = dict(spec.options)
    if spec.type == "note" and isinstance(opts.get("images"), list):
        opts["images"] = [
            {
                "id": str(img.get("id", "")),
                "name": str(img.get("name", "")),
                "mime": str(img.get("mime", "image/png")),
            }
            for img in opts["images"]
            if isinstance(img, dict)
        ]
    return UiAttachment(
        id=new_agent_id("att"),
        kind="widget",
        label=f"Widget: {spec.title or spec.type}",
        dedupe_key=f"widget:{spec.id}",
        payload={
            "widget_id": spec.id,
            "type": spec.type,
            "title": spec.title,
            "ids": list(spec.ids),
            "options": opts,
        },
    )


def build_replay_attachment(window: DashboardMainWindow) -> UiAttachment | None:
    player = window.controller.player
    if player is None:
        return None
    if player.loop_in is not None or player.loop_out is not None:
        lo = 0.0 if player.loop_in is None else float(player.loop_in)
        hi = float(player.duration) if player.loop_out is None else float(player.loop_out)
        if lo > hi:
            lo, hi = hi, lo
        label = f"Replay {lo:.2f}s..{hi:.2f}s"
        dedupe = f"replay:{lo:.2f}:{hi:.2f}"
    else:
        pos = float(player.position)
        lo = max(0.0, pos - 2.5)
        hi = min(float(player.duration), pos + 2.5)
        label = f"Replay @{pos:.2f}s"
        dedupe = f"replay:@{pos:.2f}"
    return UiAttachment(
        id=new_agent_id("att"),
        kind="replay_range",
        label=label,
        dedupe_key=dedupe,
        payload={
            "file": player.timeline.path.name,
            "position_s": round(float(player.position), 3),
            "t_start": round(lo, 3),
            "t_end": round(hi, 3),
            "loop": bool(player.loop),
            "loop_in": player.loop_in,
            "loop_out": player.loop_out,
        },
    )


def resolve_widget_to_attachment(
    widget: QWidget | None,
    window: DashboardMainWindow,
    *,
    global_pos: QPoint | None = None,
) -> tuple[QWidget | None, UiAttachment | None]:
    """Walk up from ``widget`` to find the nearest attachable dashboard UI element."""
    cur = widget
    while cur is not None:
        if cur.objectName() == "AgentChatDock":
            return None, None
        if isinstance(cur, _RomTableCanvas):
            tid = getattr(cur, "_table_id", "")
            if tid:
                sel = cur.selected_cells
                return cur, build_rom_attachment(window, tid, cells=sel if sel else None)
        if isinstance(cur, WidgetCardBase):
            # If it's a ROM card, prefer rom_cells / rom_table when table_id is bound.
            opts = cur.spec.options or {}
            tid = opts.get("table_id")
            if isinstance(tid, str) and tid:
                att = build_rom_attachment(window, tid)
                if att is not None:
                    return cur, att
            return cur, build_widget_attachment(cur)
        if isinstance(cur, (ReplayScrubber, ReplayTransportBar)):
            att = build_replay_attachment(window)
            if att is not None:
                return cur, att
        if isinstance(cur, ChannelCatalogDock):
            tree: QTreeWidget = cur.tree
            if global_pos is not None:
                local = tree.viewport().mapFromGlobal(global_pos)
                item = tree.itemAt(local)
                if item is not None:
                    key = item.data(0, Qt.ItemDataRole.UserRole)
                    if isinstance(key, str) and key:
                        return cur, build_channel_attachment(window, key)
        if isinstance(cur, RomCalibrationTreeDock):
            tree = cur.tree
            if global_pos is not None:
                local = tree.viewport().mapFromGlobal(global_pos)
                item = tree.itemAt(local)
                if item is not None:
                    tid = item.data(0, Qt.ItemDataRole.UserRole)
                    if isinstance(tid, str) and tid:
                        att = build_rom_attachment(window, tid)
                        if att is not None:
                            return cur, att
        cur = cur.parentWidget()
    return None, None


class ElementPickerController(QObject):
    """Interactive DevTools-style picker highlighting dashboard elements under the cursor."""

    attachment_picked = Signal(object)
    cancelled = Signal()

    def __init__(self, window: DashboardMainWindow) -> None:
        super().__init__(window)
        self.window = window
        self._active = False
        self._highlight = QFrame(window)
        self._highlight.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._highlight.setStyleSheet(
            "background: rgba(56, 189, 248, 35); border: 2px solid #38bdf8; border-radius: 3px;"
        )
        self._highlight.hide()

    @property
    def active(self) -> bool:
        return self._active

    def start(self) -> None:
        if self._active:
            return
        app = QApplication.instance()
        if app is None:
            return
        self._active = True
        app.installEventFilter(self)
        app.setOverrideCursor(Qt.CursorShape.CrossCursor)

    def stop(self, *, emit_cancel: bool = False) -> None:
        if not self._active:
            return
        self._active = False
        self._highlight.hide()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
            app.restoreOverrideCursor()
        QToolTip.hideText()
        if emit_cancel:
            self.cancelled.emit()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if not self._active:
            return False
        etype = event.type()
        if etype == QEvent.Type.KeyPress:
            if getattr(event, "key", lambda: None)() == Qt.Key.Key_Escape:
                self.stop(emit_cancel=True)
                return True
        if etype in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress):
            gpos = event.globalPosition().toPoint()  # type: ignore[attr-defined]
            target_w = QApplication.widgetAt(gpos)
            resolved_w, att = resolve_widget_to_attachment(
                target_w, self.window, global_pos=gpos
            )
            if etype == QEvent.Type.MouseMove:
                if resolved_w is not None and att is not None:
                    tl = resolved_w.mapTo(self.window, QPoint(0, 0))
                    self._highlight.setGeometry(tl.x(), tl.y(), resolved_w.width(), resolved_w.height())
                    self._highlight.show()
                    self._highlight.raise_()
                    QToolTip.showText(gpos, f"Click to attach: {att.label} (Esc to cancel)", self.window)
                else:
                    self._highlight.hide()
                return False
            # MouseButtonPress
            btn = getattr(event, "button", lambda: None)()
            if btn == Qt.MouseButton.RightButton:
                self.stop(emit_cancel=True)
                return True
            if btn == Qt.MouseButton.LeftButton:
                self.stop(emit_cancel=False)
                if att is not None:
                    self.attachment_picked.emit(att)
                return True
        return False
