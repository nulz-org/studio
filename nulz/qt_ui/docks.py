"""Channel catalog dock and two-side workbench DockHost."""

from __future__ import annotations

import contextlib

from PySide6.QtCore import QEvent, QObject, QPoint, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QAction, QIcon, QMouseEvent
from PySide6.QtWidgets import QApplication, QHBoxLayout, QMenu, QSplitter, QVBoxLayout, QWidget

from nulz.extensions import DockRegistry, default_dock_registry
from nulz.qt_ui._docks_catalog import CHANNEL_MIME_TYPE, ChannelCatalogDock
from nulz.qt_ui._docks_chrome import (
    DOCK_MIME_TYPE,
    DockEntry,
    DockSideRail,
    DropZoneOverlay,
    SidePane,
    SidePanelFrame,
    dock_palette,
)
from nulz.qt_ui._docks_state import (
    apply_dock_layout_state,
    decode_dock_layout_state,
    encode_dock_layout_state,
    reset_dock_entries,
)
from nulz.qt_ui.e2e import set_e2e_id, set_e2e_ids
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px

__all__ = ["CHANNEL_MIME_TYPE", "DOCK_MIME_TYPE", "ChannelCatalogDock", "DockHost"]


class DockHost(QWidget):
    """Two-side IDE workbench host with independent left/right rails, pinning, and drag-drop."""

    dock_width_changed = Signal(str, int)
    dock_visibility_changed = Signal(str, bool)

    def __init__(
        self,
        center: QWidget,
        *,
        registry: DockRegistry | None = None,
        initial_widths: dict[str, int] | None = None,
        hover_open: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.registry = registry or default_dock_registry()
        self._theme: ThemeTokens = DARK_THEME
        self._hover_open: bool = bool(hover_open)
        self._widths: dict[str, int] = dict(initial_widths or {})
        self._docks: dict[str, DockEntry] = {}
        self._last_visible: dict[str, bool] = {}
        self._center = center
        self._center.setMinimumWidth(240)
        self._dragging_dock_id: str | None = None

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        left_rail = DockSideRail(
            "left",
            on_drag_start=self._begin_dock_drag,
            on_drag_end=self._end_dock_drag,
            parent=self,
        )
        root.addWidget(left_rail)

        self._body = QWidget(self)
        self._body.setObjectName("DockHostBody")
        self._body.installEventFilter(self)
        body_layout = QVBoxLayout(self._body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        self._splitter = QSplitter(Qt.Orientation.Horizontal, self._body)
        self._splitter.setObjectName("DockHostSplitter")
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setHandleWidth(2)
        self._splitter.splitterMoved.connect(self._on_splitter_moved)
        body_layout.addWidget(self._splitter, 1)
        root.addWidget(self._body, 1)

        right_rail = DockSideRail(
            "right",
            on_drag_start=self._begin_dock_drag,
            on_drag_end=self._end_dock_drag,
            parent=self,
        )
        root.addWidget(right_rail)

        self._panes: dict[str, SidePane] = {}
        self._init_side_panes(left_rail, right_rail)
        set_e2e_ids(
            (
                (self, "dock.host"),
                (self._body, "dock.body"),
                (self._splitter, "dock.splitter"),
            )
        )

        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
        self.set_theme(DARK_THEME)

    def _init_side_panes(self, left_rail: DockSideRail, right_rail: DockSideRail) -> None:
        left_slot, left_slot_layout = self._make_dock_slot("left")
        right_slot, right_slot_layout = self._make_dock_slot("right")
        self._splitter.addWidget(left_slot)
        self._splitter.addWidget(self._center)
        self._splitter.addWidget(right_slot)
        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setStretchFactor(2, 0)

        for side, rail, slot, slot_layout in (
            ("left", left_rail, left_slot, left_slot_layout),
            ("right", right_rail, right_slot, right_slot_layout),
        ):
            panel = SidePanelFrame(
                side,
                get_active_dock_id=lambda s=side: self._panes[s].active_dock_id,
                on_drag_start=self._begin_dock_drag,
                on_drag_end=self._end_dock_drag,
                parent=self._body,
            )
            panel.hide()
            panel.header.pin_clicked.connect(
                lambda s=side: self.set_side_pinned(s, not self._panes[s].pinned)
            )
            panel.header.close_clicked.connect(lambda s=side: self._collapse_side(s))
            panel.resize_handle.resize_delta.connect(
                lambda delta, s=side: self._on_overlay_resize_delta(s, delta)
            )

            drop_zone = DropZoneOverlay(side, self._body)
            drop_zone.dock_dropped.connect(self.set_dock_side)

            rail.tab_clicked.connect(self._on_rail_tab_clicked)
            rail.tab_hovered.connect(self._on_rail_tab_hovered)
            rail.tab_context_menu.connect(self._on_rail_tab_context_menu)
            rail.dock_dropped.connect(self._on_rail_dock_dropped)

            self._panes[side] = SidePane(
                side=side,
                rail=rail,
                dock_slot=slot,
                dock_slot_layout=slot_layout,
                panel=panel,
                drop_zone=drop_zone,
            )

    def _make_dock_slot(self, side: str) -> tuple[QWidget, QVBoxLayout]:
        slot = QWidget(self._splitter)
        slot.setObjectName(f"DockSlot_{side}")
        set_e2e_id(slot, f"dock.slot.{side}")
        layout = QVBoxLayout(slot)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        slot.hide()
        return slot, layout

    def rail_for_side(self, side: str) -> DockSideRail:
        """Return the persistent vertical tab rail for ``left`` or ``right``."""
        return self._panes["right" if side == "right" else "left"].rail

    def panel_for_side(self, side: str) -> SidePanelFrame:
        """Return the panel frame hosting active content on ``left`` or ``right``."""
        return self._panes["right" if side == "right" else "left"].panel

    def set_hover_open(self, enabled: bool) -> None:  # noqa: FBT001
        """Toggle open-on-hover for unpinned Auto-Hide sidebar tabs."""
        self._hover_open = bool(enabled)

    def set_theme(self, theme: ThemeTokens) -> None:
        """Apply monochrome dock chrome to rails, panels, splitter, and drop zones."""
        self._theme = theme
        pal = dock_palette(theme)
        self._splitter.setStyleSheet(
            f"QSplitter#DockHostSplitter::handle {{ background: {pal['splitter_bg']}; }}"
        )
        for pane in self._panes.values():
            pane.rail.set_theme(theme)
            pane.panel.set_theme(theme)
            pane.drop_zone.set_theme(theme)
        self._refresh_rails()

    def _begin_dock_drag(self, dock_id: str) -> None:
        self._dragging_dock_id = dock_id
        self._position_drop_zones()
        entry = self._docks.get(dock_id)
        source_side = entry.side if entry is not None else None
        for side, pane in self._panes.items():
            if side != source_side:
                pane.drop_zone.show()
                pane.drop_zone.raise_()
            else:
                pane.drop_zone.hide()

    def _end_dock_drag(self) -> None:
        self._dragging_dock_id = None
        for pane in self._panes.values():
            pane.drop_zone.hide()

    def _position_drop_zones(self) -> None:
        bw = max(0, self._body.width())
        bh = max(0, self._body.height())
        zw = min(scaled_px(48), max(24, bw // 4))
        self._panes["left"].drop_zone.setGeometry(0, 0, zw, bh)
        self._panes["right"].drop_zone.setGeometry(max(0, bw - zw), 0, zw, bh)

    def _clamp_side_width(self, dock_id: str, width: int) -> int:
        clamped = self.registry.clamp_width(dock_id, int(width))
        max_avail = max(180, self._body.width() - 240) if self._body.width() > 420 else clamped
        return min(clamped, max_avail)

    def _position_overlay(self, side: str) -> None:
        pane = self._panes[side]
        bw = max(0, self._body.width())
        bh = max(0, self._body.height())
        active_id = pane.active_dock_id
        if active_id is None:
            return
        w = self._clamp_side_width(active_id, pane.width_px)
        if bw >= 300:
            w = min(w, bw)
        x = 0 if side == "left" else max(0, bw - w)
        pane.panel.setGeometry(x, 0, w, bh)

    def _apply_splitter_sizes(self) -> None:
        left = self._panes["left"]
        right = self._panes["right"]
        total = max(self._splitter.width(), self._body.width(), 640)
        lw = left.width_px if (left.pinned and left.active_dock_id is not None) else 0
        rw = right.width_px if (right.pinned and right.active_dock_id is not None) else 0
        if lw + rw > total - 240:
            avail = max(180, total - 240)
            if lw > 0 and rw > 0:
                lw = min(lw, avail // 2)
                rw = min(rw, avail - lw)
            elif lw > 0:
                lw = min(lw, avail)
            else:
                rw = min(rw, avail)
        cw = max(240, total - lw - rw)
        self._splitter.setSizes([lw, cw, rw])

    def _record_side_width(self, side: str, width: int) -> None:
        """Apply a user-chosen side width across every dock on ``side`` to prevent tab jumps."""
        pane = self._panes[side]
        pane.width_px = int(width)
        for entry in self._docks.values():
            if entry.side == side:
                self._widths[entry.dock_id] = self.registry.clamp_width(entry.dock_id, width)

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        sizes = self._splitter.sizes()
        if len(sizes) != 3:
            return
        for idx, side in ((0, "left"), (2, "right")):
            pane = self._panes[side]
            if pane.pinned and pane.active_dock_id is not None and sizes[idx] > 0:
                did = pane.active_dock_id
                clamped = self.registry.clamp_width(did, sizes[idx])
                self._record_side_width(side, clamped)
                self.dock_width_changed.emit(did, clamped)

    def _on_overlay_resize_delta(self, side: str, delta: int) -> None:
        pane = self._panes[side]
        did = pane.active_dock_id
        if pane.pinned or did is None:
            return
        new_w = self._clamp_side_width(did, pane.width_px + int(delta))
        if new_w != pane.width_px:
            self._record_side_width(side, new_w)
            self._position_overlay(side)
            self.dock_width_changed.emit(did, new_w)

    def _sync_pane(self, side: str) -> None:
        """Reconcile a side's panel, splitter slot, and overlay geometry from state."""
        pane = self._panes[side]
        active_id = pane.active_dock_id
        if active_id is not None:
            entry = self._docks.get(active_id)
            if entry is None or entry.side != side:
                active_id = None
                pane.active_dock_id = None

        if active_id is None:
            pane.panel.hide()
            pane.dock_slot.hide()
            self._apply_splitter_sizes()
            return

        entry = self._docks[active_id]
        pane.panel.set_header(entry.title, pinned=pane.pinned)
        if pane.panel.stack.indexOf(entry.widget) < 0:
            pane.panel.stack.addWidget(entry.widget)
        pane.panel.stack.setCurrentWidget(entry.widget)

        desired_w = self._widths.get(active_id, pane.width_px)
        pane.width_px = self.registry.clamp_width(active_id, desired_w)

        if pane.pinned:
            pane.panel.set_overlay_mode(overlay=False)
            if pane.panel.parentWidget() is not pane.dock_slot:
                pane.panel.setParent(pane.dock_slot)
                pane.dock_slot_layout.addWidget(pane.panel)
            pane.panel.show()
            pane.dock_slot.show()
            self._apply_splitter_sizes()
        else:
            pane.dock_slot.hide()
            if pane.panel.parentWidget() is not self._body:
                pane.dock_slot_layout.removeWidget(pane.panel)
                pane.panel.setParent(self._body)
            pane.panel.set_overlay_mode(overlay=True)
            self._position_overlay(side)
            pane.panel.show()
            pane.panel.raise_()
            self._apply_splitter_sizes()

    def _ordered_entries_for_side(self, side: str) -> list[DockEntry]:
        entries = [e for e in self._docks.values() if e.side == side]
        entries.sort(key=lambda e: (e.order, e.dock_id))
        return entries

    def _refresh_rails(self) -> None:
        for side, pane in self._panes.items():
            rows = [
                (
                    entry.dock_id,
                    entry.title,
                    entry.icon,
                    pane.active_dock_id == entry.dock_id,
                )
                for entry in self._ordered_entries_for_side(side)
            ]
            pane.rail.sync_tabs(rows)

    def _emit_visibility_deltas(self) -> None:
        for did, entry in list(self._docks.items()):
            vis = self.is_dock_visible(did)
            if entry.action.isChecked() != vis:
                with QSignalBlocker(entry.action):
                    entry.action.setChecked(vis)
            prev = self._last_visible.get(did)
            if prev is None or prev != vis:
                self._last_visible[did] = vis
                self.dock_visibility_changed.emit(did, vis)

    def _collapse_side(self, side: str) -> None:
        pane = self._panes[side]
        if pane.active_dock_id is None:
            return
        pane.active_dock_id = None
        self._sync_pane(side)
        self._refresh_rails()
        self._emit_visibility_deltas()

    def _on_rail_tab_clicked(self, dock_id: str) -> None:
        if dock_id not in self._docks:
            return
        self.toggle_dock(dock_id)

    def _on_rail_tab_hovered(self, dock_id: str) -> None:
        if not self._hover_open:
            return
        entry = self._docks.get(dock_id)
        if entry is None or self._panes[entry.side].pinned:
            return
        if not self.is_dock_visible(dock_id):
            self.set_dock_visible(dock_id, visible=True)

    def _on_rail_dock_dropped(self, dock_id: str, side: str, insert_index: int) -> None:
        self.set_dock_side(dock_id, side, insert_index=insert_index)

    def _on_rail_tab_context_menu(self, dock_id: str, global_pos: QPoint) -> None:
        entry = self._docks.get(dock_id)
        if entry is None:
            return
        side = entry.side
        side_label = "Right" if side == "right" else "Left"
        other_side = "right" if side == "left" else "left"
        other_label = "Right" if other_side == "right" else "Left"

        menu = QMenu(self)
        if self._panes[side].pinned:
            menu.addAction(
                f"Unpin {side_label} Sidebar (Auto-Hide)",
                lambda s=side, did=dock_id: self.set_side_pinned(
                    s, pinned=False, active_dock_id=did
                ),
            )
        else:
            menu.addAction(
                f"Pin {side_label} Sidebar",
                lambda s=side, did=dock_id: self.set_side_pinned(
                    s, pinned=True, active_dock_id=did
                ),
            )
        menu.addAction(
            f"Move to {other_label} Sidebar",
            lambda did=dock_id, s=other_side: self.set_dock_side(did, s),
        )
        if self.is_dock_visible(dock_id):
            menu.addSeparator()
            menu.addAction(
                "Hide Panel",
                lambda did=dock_id: self.set_dock_visible(did, visible=False),
            )
        menu.exec(global_pos)

    def _dismiss_overlays_outside(self, target: QWidget) -> None:
        open_overlays = [
            side
            for side, pane in self._panes.items()
            if not pane.pinned and pane.active_dock_id is not None
        ]
        if not open_overlays:
            return
        # Ignore clicks inside popups/menus/dialogs so dropdowns inside an overlay keep it open.
        if target.window() is not self.window() or isinstance(target, QMenu):
            return
        for side in open_overlays:
            pane = self._panes[side]
            inside_panel = target is pane.panel or pane.panel.isAncestorOf(target)
            inside_rail = target is pane.rail or pane.rail.isAncestorOf(target)
            if not inside_panel and not inside_rail:
                self._collapse_side(side)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._body and event.type() == QEvent.Type.Resize:
            for side, pane in self._panes.items():
                if not pane.pinned and pane.active_dock_id is not None:
                    self._position_overlay(side)
            if self._dragging_dock_id is not None:
                self._position_drop_zones()
            return False

        if (
            event.type() == QEvent.Type.MouseButtonPress
            and isinstance(event, QMouseEvent)
            and self.isVisible()
            and isinstance(watched, QWidget)
        ):
            self._dismiss_overlays_outside(watched)
        return False

    def register_dock_widget(
        self,
        dock_id: str,
        widget: QWidget,
        *,
        visible: bool = False,
        icon: QIcon | None = None,
    ) -> None:
        spec = self.registry.get(dock_id)
        if spec is None:
            raise KeyError(f"dock {dock_id!r} is not registered in DockRegistry")
        if dock_id in self._docks:
            self.unregister_dock_widget(dock_id)

        widget.setMinimumWidth(spec.min_width)
        width = self.registry.clamp_width(
            dock_id,
            self._widths.get(dock_id, spec.default_width),
        )
        self._widths[dock_id] = width
        side = spec.side if spec.side in ("left", "right") else "left"

        action = QAction(spec.title, self)
        action.setCheckable(True)
        action.setChecked(bool(visible))
        action.triggered.connect(lambda _chk=False, did=dock_id: self.toggle_dock(did))

        entry = DockEntry(
            dock_id=dock_id,
            widget=widget,
            title=spec.title,
            icon=QIcon(icon) if icon is not None else QIcon(),
            side=side,
            order=int(spec.order),
            action=action,
        )
        self._docks[dock_id] = entry

        pane = self._panes[side]
        pane.panel.stack.addWidget(widget)
        if visible:
            pane.active_dock_id = dock_id
            pane.width_px = width
        self._sync_pane(side)
        self._refresh_rails()
        self._last_visible[dock_id] = self.is_dock_visible(dock_id)

    def unregister_dock_widget(self, dock_id: str) -> bool:
        entry = self._docks.pop(dock_id, None)
        self._last_visible.pop(dock_id, None)
        self._widths.pop(dock_id, None)
        if entry is None:
            return False
        pane = self._panes[entry.side]
        pane.panel.stack.removeWidget(entry.widget)
        was_visible = pane.active_dock_id == dock_id
        if was_visible:
            pane.active_dock_id = None
        entry.action.deleteLater()
        entry.widget.hide()
        entry.widget.setParent(None)
        entry.widget.deleteLater()
        self._sync_pane(entry.side)
        self._refresh_rails()
        if was_visible:
            is_vis = False
            self.dock_visibility_changed.emit(dock_id, is_vis)
        return True

    def dock_widget(self, dock_id: str) -> QWidget | None:
        entry = self._docks.get(dock_id)
        return entry.widget if entry is not None else None

    def all_dock_ids(self) -> tuple[str, ...]:
        return tuple(self._docks.keys())

    def toggle_view_action(self, dock_id: str) -> QAction | None:
        entry = self._docks.get(dock_id)
        return entry.action if entry is not None else None

    def set_dock_title(self, dock_id: str, title: str) -> None:
        entry = self._docks.get(dock_id)
        if entry is None or entry.title == title:
            return
        entry.title = title
        entry.action.setText(title)
        pane = self._panes[entry.side]
        if pane.active_dock_id == dock_id:
            pane.panel.set_header(title, pinned=pane.pinned)
        self._refresh_rails()

    def dock_title(self, dock_id: str) -> str:
        entry = self._docks.get(dock_id)
        return entry.title if entry is not None else ""

    def set_dock_icon(self, dock_id: str, icon: QIcon) -> None:
        entry = self._docks.get(dock_id)
        if entry is None:
            return
        entry.icon = QIcon(icon)
        self._refresh_rails()

    def dock_side(self, dock_id: str) -> str:
        entry = self._docks.get(dock_id)
        return entry.side if entry is not None else "left"

    def is_side_pinned(self, side: str) -> bool:
        return side in self._panes and self._panes[side].pinned

    def is_dock_pinned(self, dock_id: str) -> bool:
        entry = self._docks.get(dock_id)
        return entry is not None and self._panes[entry.side].pinned

    def set_side_pinned(
        self,
        side: str,
        pinned: bool,  # noqa: FBT001
        *,
        active_dock_id: str | None = None,
    ) -> bool:
        """Pin or unpin an entire sidebar (``left`` or ``right``) independently."""
        if side not in self._panes:
            return False
        pane = self._panes[side]
        pane.pinned = bool(pinned)
        if active_dock_id is not None:
            entry = self._docks.get(active_dock_id)
            if entry is not None and entry.side == side:
                pane.active_dock_id = active_dock_id
        self._sync_pane(side)
        self._refresh_rails()
        self._emit_visibility_deltas()
        return True

    def set_dock_pinned(self, dock_id: str, pinned: bool) -> bool:  # noqa: FBT001
        """Pin or unpin the entire sidebar containing ``dock_id``."""
        entry = self._docks.get(dock_id)
        if entry is None:
            return False
        return self.set_side_pinned(entry.side, pinned, active_dock_id=dock_id)

    def _reorder_within_side(self, entry: DockEntry, side: str, insert_index: int) -> None:
        ordered = self._ordered_entries_for_side(side)
        old_idx = next(
            (i for i, e in enumerate(ordered) if e.dock_id == entry.dock_id),
            None,
        )
        target_idx = int(insert_index)
        if old_idx is not None and target_idx > old_idx:
            target_idx -= 1
        siblings = [e for e in ordered if e.dock_id != entry.dock_id]
        idx = max(0, min(len(siblings), target_idx))
        siblings.insert(idx, entry)
        for pos, item in enumerate(siblings):
            item.order = pos * 10
        self._refresh_rails()

    def set_dock_side(
        self,
        dock_id: str,
        side: str,
        *,
        insert_index: int | None = None,
    ) -> bool:
        """Move ``dock_id`` to ``left`` or ``right`` (or reorder within its current side)."""
        if side not in self._panes:
            return False
        entry = self._docks.get(dock_id)
        if entry is None:
            return False

        old_side = entry.side
        if old_side == side:
            if insert_index is not None:
                self._reorder_within_side(entry, side, insert_index)
            return True

        old_pane = self._panes[old_side]
        new_pane = self._panes[side]
        was_visible = old_pane.active_dock_id == dock_id

        old_pane.panel.stack.removeWidget(entry.widget)
        if was_visible:
            old_pane.active_dock_id = None

        entry.side = side
        siblings = [e for e in self._ordered_entries_for_side(side) if e.dock_id != dock_id]
        if insert_index is not None:
            idx = max(0, min(len(siblings), int(insert_index)))
            siblings.insert(idx, entry)
        else:
            siblings.append(entry)
        for pos, item in enumerate(siblings):
            item.order = pos * 10

        new_pane.panel.stack.addWidget(entry.widget)
        if was_visible:
            new_pane.active_dock_id = dock_id
            new_pane.width_px = self._widths.get(dock_id, new_pane.width_px)

        self._sync_pane(old_side)
        self._sync_pane(side)
        self._refresh_rails()
        self._emit_visibility_deltas()
        return True

    def is_dock_visible(self, dock_id: str) -> bool:
        entry = self._docks.get(dock_id)
        if entry is None:
            return False
        return self._panes[entry.side].active_dock_id == dock_id

    def set_dock_visible(self, dock_id: str, visible: bool) -> bool:  # noqa: FBT001
        entry = self._docks.get(dock_id)
        if entry is None:
            return False
        pane = self._panes[entry.side]
        if visible:
            was_open = pane.active_dock_id is not None
            pane.active_dock_id = dock_id
            if not was_open:
                pane.width_px = self._widths.get(dock_id, pane.width_px)
            else:
                pane.width_px = self.registry.clamp_width(dock_id, pane.width_px)
                self._widths[dock_id] = pane.width_px
        elif pane.active_dock_id == dock_id:
            pane.active_dock_id = None
        self._sync_pane(entry.side)
        self._refresh_rails()
        self._emit_visibility_deltas()
        return True

    def toggle_dock(self, dock_id: str) -> bool:
        now_visible = not self.is_dock_visible(dock_id)
        self.set_dock_visible(dock_id, now_visible)
        return self.is_dock_visible(dock_id)

    def set_dock_width(self, dock_id: str, width: int) -> bool:
        entry = self._docks.get(dock_id)
        if entry is None:
            return False
        clamped = self.registry.clamp_width(dock_id, int(width))
        self._widths[dock_id] = clamped
        pane = self._panes[entry.side]
        if pane.active_dock_id == dock_id:
            pane.width_px = clamped
            if pane.pinned:
                self._apply_splitter_sizes()
            else:
                self._position_overlay(entry.side)
        return True

    def dock_widths(self) -> dict[str, int]:
        if self.isVisible() and self._body.width() >= 300:
            for pane in self._panes.values():
                did = pane.active_dock_id
                if did is None or did not in self._docks or not pane.panel.isVisible():
                    continue
                actual = pane.panel.width()
                if actual > 0:
                    clamped = self.registry.clamp_width(did, actual)
                    pane.width_px = clamped
                    self._widths[did] = clamped
        return dict(self._widths)

    def nudge_visible_dock_width(self, delta_px: int) -> None:
        for side in ("left", "right"):
            did = self._panes[side].active_dock_id
            if did is not None and did in self._docks:
                spec = self.registry.get(did)
                cur = self._widths.get(did, spec.default_width if spec else 244)
                clamped = self.registry.clamp_width(did, cur + int(delta_px))
                if clamped != cur:
                    self.set_dock_width(did, clamped)
                    self.dock_width_changed.emit(did, clamped)
                return

    def reset_visible_dock_width(self) -> None:
        for side in ("left", "right"):
            did = self._panes[side].active_dock_id
            if did is not None and did in self._docks:
                spec = self.registry.get(did)
                if spec is not None:
                    self.set_dock_width(did, spec.default_width)
                    self.dock_width_changed.emit(did, spec.default_width)
                return

    def save_layout_state(self) -> str:
        """Return base64-encoded workbench layout state (sides, tab order, pin, active, widths)."""
        widths = self.dock_widths()
        return encode_dock_layout_state(
            pinned_sides=sorted(s for s, p in self._panes.items() if p.pinned),
            sides={did: e.side for did, e in sorted(self._docks.items())},
            order={did: e.order for did, e in sorted(self._docks.items())},
            widths={did: int(w) for did, w in sorted(widths.items())},
            active={
                s: p.active_dock_id
                for s, p in self._panes.items()
                if p.pinned and p.active_dock_id is not None
            },
        )

    def restore_layout_state(self, state_b64: str) -> bool:
        """Restore a saved v3 (or v2 JSON) dock layout state."""
        state = decode_dock_layout_state(state_b64)
        if state is None:
            return False
        apply_dock_layout_state(
            state,
            panes=self._panes,
            docks=self._docks,
            widths=self._widths,
            registry=self.registry,
        )
        for side in self._panes:
            self._sync_pane(side)
        self._refresh_rails()
        self._emit_visibility_deltas()
        return True

    def reset_layout(self) -> None:
        """Return every registered dock to its default side, order, and collapsed state."""
        reset_dock_entries(
            panes=self._panes,
            docks=self._docks,
            widths=self._widths,
            registry=self.registry,
        )
        for side in self._panes:
            self._sync_pane(side)
        self._refresh_rails()
        self._emit_visibility_deltas()

    def shutdown(self) -> None:
        """Remove global event filter and release registered dock entries cleanly."""
        app = QApplication.instance()
        if app is not None:
            with contextlib.suppress(RuntimeError):
                app.removeEventFilter(self)
        self._docks.clear()
        self._last_visible.clear()
        for pane in self._panes.values():
            pane.active_dock_id = None
            pane.pinned = False
