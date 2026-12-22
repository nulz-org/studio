"""DevTools-style Pick Element mode (Alt+Shift+P) for pointing UI elements into AgentChatDock."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, Signal
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QFrame, QToolTip, QTreeWidget, QWidget

from nulz.agent.types import UiAttachment, new_agent_id
from nulz.qt_ui.card_base import WidgetCardBase
from nulz.qt_ui.docks import ChannelCatalogDock
from nulz.qt_ui.replay_bar import ReplayScrubber, ReplayTransportBar

if TYPE_CHECKING:
    from nulz.qt_ui.shell import DashboardMainWindow


def _loaded_class(module_name: str, class_name: str) -> type | None:
    mod = sys.modules.get(module_name)
    cls = getattr(mod, class_name, None) if mod is not None else None
    return cls if isinstance(cls, type) else None


def build_rom_attachment(
    window: object,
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
    if cells is not None and len(cells) > 0:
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


def build_channel_attachment(window: object, channel_key: str) -> UiAttachment:
    ctrl = getattr(window, "controller", None)
    cat = getattr(ctrl, "catalog", None)
    spec = cat.get(channel_key) if cat is not None else None
    label = f"CH: {spec.label}" if spec is not None else f"CH: {channel_key}"
    is_virtual = bool(spec.is_virtual) if spec is not None else channel_key.startswith("fx:")
    return UiAttachment(
        id=new_agent_id("att"),
        kind="channel",
        label=label,
        dedupe_key=f"channel:{channel_key}",
        payload={
            "channel_key": channel_key,
            "label": spec.label if spec is not None else channel_key,
            "unit": spec.unit if spec is not None else "",
            "is_virtual": is_virtual,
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


def build_replay_attachment(window: object) -> UiAttachment | None:
    ctrl = getattr(window, "controller", None)
    player = getattr(ctrl, "player", None)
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


def _tree_item_key_at(tree: QTreeWidget, global_pos: QPoint | None) -> str | None:
    if global_pos is None:
        return None
    local = tree.viewport().mapFromGlobal(global_pos)
    item = tree.itemAt(local)
    if item is None:
        return None
    key = item.data(0, Qt.ItemDataRole.UserRole)
    return key if isinstance(key, str) and key else None


def _rom_attachment_for_widget(
    cur: QWidget,
    window: DashboardMainWindow,
    global_pos: QPoint | None,
) -> UiAttachment | None:
    rom_canvas_cls = _loaded_class("nulz.qt_ui.rom.table_canvas", "_RomTableCanvas")
    if rom_canvas_cls is not None and isinstance(cur, rom_canvas_cls):
        tid = getattr(cur, "_table_id", "")
        if isinstance(tid, str) and tid:
            sel = getattr(cur, "selected_cells", None)
            return build_rom_attachment(window, tid, cells=sel or None)
    rom_tree_cls = _loaded_class("nulz.qt_ui.rom.tree_dock", "RomCalibrationTreeDock")
    if rom_tree_cls is not None and isinstance(cur, rom_tree_cls):
        tree = getattr(cur, "tree", None)
        if isinstance(tree, QTreeWidget):
            tid = _tree_item_key_at(tree, global_pos)
            return build_rom_attachment(window, tid) if tid is not None else None
    return None


def _attachment_for_widget(
    cur: QWidget,
    window: DashboardMainWindow,
    global_pos: QPoint | None,
) -> UiAttachment | None:
    att = _rom_attachment_for_widget(cur, window, global_pos)
    if att is not None:
        return att
    if isinstance(cur, WidgetCardBase):
        opts = cur.spec.options or {}
        tid = opts.get("table_id")
        if isinstance(tid, str) and tid:
            rom_att = build_rom_attachment(window, tid)
            if rom_att is not None:
                return rom_att
        return build_widget_attachment(cur)
    if isinstance(cur, (ReplayScrubber, ReplayTransportBar)):
        return build_replay_attachment(window)
    if isinstance(cur, ChannelCatalogDock):
        key = _tree_item_key_at(cur.tree, global_pos)
        if key is not None:
            return build_channel_attachment(window, key)
    return None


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
        att = _attachment_for_widget(cur, window, global_pos)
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
        self._highlight.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, on=True)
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
        if not isinstance(app, QApplication):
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
        if isinstance(app, QApplication):
            app.removeEventFilter(self)
            app.restoreOverrideCursor()
        QToolTip.hideText()
        if emit_cancel:
            self.cancelled.emit()

    def eventFilter(self, _watched: QObject, event: QEvent) -> bool:
        if not self._active:
            return False
        etype = event.type()
        if (
            etype == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.key() == Qt.Key.Key_Escape
        ):
            self.stop(emit_cancel=True)
            return True
        if etype in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress) and isinstance(
            event, QMouseEvent
        ):
            gpos = event.globalPosition().toPoint()
            target_w = QApplication.widgetAt(gpos)
            resolved_w, att = resolve_widget_to_attachment(target_w, self.window, global_pos=gpos)
            if etype == QEvent.Type.MouseMove:
                if resolved_w is not None and att is not None:
                    tl = resolved_w.mapTo(self.window, QPoint(0, 0))
                    self._highlight.setGeometry(
                        tl.x(), tl.y(), resolved_w.width(), resolved_w.height()
                    )
                    self._highlight.show()
                    self._highlight.raise_()
                    QToolTip.showText(
                        gpos, f"Click to attach: {att.label} (Esc to cancel)", self.window
                    )
                else:
                    self._highlight.hide()
                return False
            btn = event.button()
            if btn == Qt.MouseButton.RightButton:
                self.stop(emit_cancel=True)
                return True
            if btn == Qt.MouseButton.LeftButton:
                self.stop(emit_cancel=False)
                if att is not None:
                    self.attachment_picked.emit(att)
                return True
        return False
