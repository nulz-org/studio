"""Workspace tab and widget CRUD operations and view toggle commands."""

from __future__ import annotations

import copy
import uuid
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QInputDialog, QMessageBox

from nulz import analytics as dashboard_analytics
from nulz.workspace import (
    TabSpec,
    WidgetSpec,
    Workspace,
    compute_resize_layout,
    find_free_rect,
    neutral_default_workspace,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtCore import QPoint

    from nulz.qt_ui.shell import DashboardMainWindow


class _ShellWorkspaceMixin:
    """Tab management, widget placement/editing/collapse, and view preference toggles."""

    def add_widget_spec(
        self: DashboardMainWindow,
        spec: WidgetSpec,
        *,
        notice: str | None = None,
    ) -> WidgetSpec:
        """Add ``spec`` to the active tab (creating one if empty) and return the placed spec."""
        active = self._workspace.active_tab
        if active is None:
            tid = f"tab-{uuid.uuid4().hex[:8]}"
            created_tab = TabSpec(id=tid, name="Tuning", widgets=())
            ws = Workspace(
                version=self._workspace.version,
                tabs=(created_tab,),
                active_tab_id=tid,
                virtuals=self._workspace.virtuals,
                colors=dict(self._workspace.colors),
                color_mode=self._workspace.color_mode,
            )
            self.commit_workspace(ws)
            active = self._workspace.active_tab
            if active is None:
                return spec
        placed = spec
        if any(w.rect.overlaps(spec.rect) for w in active.widgets):
            rect = find_free_rect(active.widgets, spec.w, spec.h)
            if rect is not None:
                placed = spec.with_rect(rect)
        self._replace_active_tab_widgets((*active.widgets, placed))
        dashboard_analytics.track("widget_added", {"widget_type": placed.type})
        if notice is not None and notice != "":
            self.toasts.push(notice)
        return placed

    def focus_widget(self: DashboardMainWindow, widget_id: str) -> bool:
        """Switch to the tab containing ``widget_id`` and select it on the grid."""
        for tab in self._workspace.tabs:
            if any(w.id == widget_id for w in tab.widgets):
                if self._workspace.active_tab_id != tab.id:
                    self.select_tab(tab.id)
                self.workspace_area.canvas.select_widget(widget_id, scroll_into_view=True)
                scroll_timer = getattr(self, "_scroll_refresh_timer", None)
                if scroll_timer is not None and scroll_timer.isActive():
                    self._paint_active_widgets_now()
                return True
        return False

    def select_tab(self: DashboardMainWindow, tab_id: str) -> None:
        if tab_id == self._workspace.active_tab_id:
            return
        if any(tab.id == tab_id for tab in self._workspace.tabs):
            ws = Workspace(
                version=self._workspace.version,
                tabs=self._workspace.tabs,
                active_tab_id=tab_id,
                virtuals=self._workspace.virtuals,
                colors=dict(self._workspace.colors),
                color_mode=self._workspace.color_mode,
            )
            self.commit_workspace(ws)

    def new_tab(self: DashboardMainWindow) -> None:
        name, ok = QInputDialog.getText(
            self, "New Tab", "Tab name:", text=f"Tab {len(self._workspace.tabs) + 1}"
        )
        if not ok or not name.strip():
            return
        tid = f"tab-{uuid.uuid4().hex[:8]}"
        new_t = TabSpec(id=tid, name=name.strip(), widgets=())
        ws = Workspace(
            version=self._workspace.version,
            tabs=(*self._workspace.tabs, new_t),
            active_tab_id=tid,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws, notice=f"Created tab · {new_t.name}")
        dashboard_analytics.track("tab_created", {"tab_count": len(ws.tabs)})

    def rename_tab(self: DashboardMainWindow, tab_id: str) -> None:
        target = next((t for t in self._workspace.tabs if t.id == tab_id), None)
        if target is None:
            return
        name, ok = QInputDialog.getText(self, "Rename Tab", "Tab name:", text=target.name)
        if not ok or not name.strip():
            return
        tabs = tuple(
            TabSpec(id=t.id, name=name.strip(), widgets=t.widgets) if t.id == tab_id else t
            for t in self._workspace.tabs
        )
        ws = Workspace(
            version=self._workspace.version,
            tabs=tabs,
            active_tab_id=self._workspace.active_tab_id,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws)

    def duplicate_tab(self: DashboardMainWindow, tab_id: str) -> None:
        target = next((t for t in self._workspace.tabs if t.id == tab_id), None)
        if target is None:
            return
        new_tid = f"tab-{uuid.uuid4().hex[:8]}"
        cloned_widgets = tuple(
            WidgetSpec(
                id=f"w-{uuid.uuid4().hex[:8]}",
                type=w.type,
                title=w.title,
                ids=w.ids,
                x=w.x,
                y=w.y,
                w=w.w,
                h=w.h,
                options=copy.deepcopy(w.options),
            )
            for w in target.widgets
        )
        cloned = TabSpec(id=new_tid, name=f"{target.name} Copy", widgets=cloned_widgets)
        ws = Workspace(
            version=self._workspace.version,
            tabs=(*self._workspace.tabs, cloned),
            active_tab_id=new_tid,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws, notice=f"Duplicated tab · {cloned.name}")

    def delete_tab(self: DashboardMainWindow, tab_id: str, *, confirm: bool = False) -> None:
        target = next((t for t in self._workspace.tabs if t.id == tab_id), None)
        if target is None:
            return
        if confirm and target.widgets:
            ans = QMessageBox.question(
                self,
                "Delete Tab",
                f'Delete tab "{target.name}" and its {len(target.widgets)} widget(s)?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        remaining = tuple(t for t in self._workspace.tabs if t.id != tab_id)
        next_active = (
            remaining[0].id
            if remaining and self._workspace.active_tab_id == tab_id
            else (self._workspace.active_tab_id if remaining else None)
        )
        ws = Workspace(
            version=self._workspace.version,
            tabs=remaining,
            active_tab_id=next_active,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws)

    def reorder_tab(self: DashboardMainWindow, tab_id: str, target_index: int) -> None:
        tabs = list(self._workspace.tabs)
        cur_idx = next((i for i, t in enumerate(tabs) if t.id == tab_id), -1)
        if cur_idx < 0:
            return
        tab = tabs.pop(cur_idx)
        target_index = max(0, min(len(tabs), target_index))
        tabs.insert(target_index, tab)
        ws = Workspace(
            version=self._workspace.version,
            tabs=tuple(tabs),
            active_tab_id=self._workspace.active_tab_id,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws)

    def _replace_active_tab_widgets(
        self: DashboardMainWindow, widgets: tuple[WidgetSpec, ...]
    ) -> None:
        active = self._workspace.active_tab
        if active is None:
            return
        tabs = tuple(
            TabSpec(id=t.id, name=t.name, widgets=widgets) if t.id == active.id else t
            for t in self._workspace.tabs
        )
        ws = Workspace(
            version=self._workspace.version,
            tabs=tabs,
            active_tab_id=self._workspace.active_tab_id,
            virtuals=self._workspace.virtuals,
            colors=dict(self._workspace.colors),
            color_mode=self._workspace.color_mode,
        )
        self.commit_workspace(ws)

    def _on_grid_layout_committed(
        self: DashboardMainWindow, widgets: tuple[WidgetSpec, ...]
    ) -> None:
        self._replace_active_tab_widgets(tuple(widgets))

    def toggle_widget_collapsed(self: DashboardMainWindow, widget_id: str) -> None:
        """Toggle a widget between collapsed header-only (h=1) and its restored height."""
        active = self._workspace.active_tab
        if active is None:
            return
        target = next((w for w in active.widgets if w.id == widget_id), None)
        if target is None:
            return
        currently_collapsed = bool(target.options.get("collapsed", False))
        opts = copy.deepcopy(target.options)
        if not currently_collapsed:
            opts["expanded_h"] = max(2, int(target.h))
            opts["collapsed"] = True
            target_h = 1
        else:
            target_h = max(2, int(opts.get("expanded_h", 6)))
            opts["collapsed"] = False

        probe = WidgetSpec(
            id=target.id,
            type=target.type,
            title=target.title,
            ids=target.ids,
            x=target.x,
            y=target.y,
            w=target.w,
            h=target.h,
            options=opts,
        )
        initial_rects = {w.id: w.rect for w in active.widgets}
        widgets_with_probe = tuple(probe if w.id == widget_id else w for w in active.widgets)
        new_rects = compute_resize_layout(
            probe,
            target.w,
            target_h,
            initial_rects,
            widgets_with_probe,
        )
        if new_rects is None:
            return
        updated = tuple(
            WidgetSpec(
                id=w.id,
                type=w.type,
                title=w.title,
                ids=w.ids,
                x=new_rects[w.id].x,
                y=new_rects[w.id].y,
                w=new_rects[w.id].w,
                h=new_rects[w.id].h,
                options=copy.deepcopy(opts if w.id == widget_id else w.options),
            )
            for w in active.widgets
        )
        self._replace_active_tab_widgets(updated)

    def _on_widget_options_updated(
        self: DashboardMainWindow, widget_id: str, options: dict[str, object]
    ) -> None:
        active = self._workspace.active_tab
        if active is None:
            return
        updated = tuple(
            WidgetSpec(
                id=w.id,
                type=w.type,
                title=w.title,
                ids=w.ids,
                x=w.x,
                y=w.y,
                w=w.w,
                h=w.h,
                options=copy.deepcopy(options),
            )
            if w.id == widget_id
            else w
            for w in active.widgets
        )
        self._replace_active_tab_widgets(updated)

    def _on_widget_type_change_requested(
        self: DashboardMainWindow, widget_id: str, new_type: str
    ) -> None:
        active = self._workspace.active_tab
        if active is None or not self.widget_registry.has(new_type):
            return
        updated: list[WidgetSpec] = []
        for w in active.widgets:
            if w.id != widget_id:
                updated.append(w)
                continue
            opts = copy.deepcopy(w.options)
            if new_type == "scale":
                opts["face"] = "scale"
            elif new_type == "instrument":
                opts["face"] = "history"
            updated.append(
                WidgetSpec(
                    id=w.id,
                    type=new_type,
                    title=w.title,
                    ids=w.ids,
                    x=w.x,
                    y=w.y,
                    w=w.w,
                    h=w.h,
                    options=opts,
                )
            )
        self._replace_active_tab_widgets(tuple(updated))

    def add_channel_widget(
        self: DashboardMainWindow,
        channel_key: str,
        *,
        col: int | None = None,
        row: int | None = None,
    ) -> None:
        active = self._workspace.active_tab
        if active is None:
            tid = f"tab-{uuid.uuid4().hex[:8]}"
            active = TabSpec(id=tid, name="Tab 1", widgets=())
            self._workspace = Workspace(
                version=self._workspace.version,
                tabs=(active,),
                active_tab_id=tid,
                virtuals=self._workspace.virtuals,
                colors=dict(self._workspace.colors),
                color_mode=self._workspace.color_mode,
            )
        cat = self.controller.catalog
        spec = cat.get(channel_key) if cat is not None else None
        title = spec.label if spec is not None else channel_key
        w_spec = self.widget_registry.get("instrument")
        dw = w_spec.default_w if w_spec is not None else 12
        dh = w_spec.default_h if w_spec is not None else 5
        cols = self.workspace_area.canvas.cols
        if col is not None and row is not None:
            x = max(0, min(cols - dw, col))
            y = max(0, row)
        else:
            rect = find_free_rect(active.widgets, dw, dh, max_cols=cols)
            x, y = (rect.x, rect.y) if rect is not None else (0, 0)
        widget = WidgetSpec(
            id=f"w-{uuid.uuid4().hex[:8]}",
            type="instrument",
            title=title,
            ids=(channel_key,),
            x=x,
            y=y,
            w=dw,
            h=dh,
            options={"sparkline": True},
        )
        self._replace_active_tab_widgets((*active.widgets, widget))
        dashboard_analytics.track("widget_added", {"widget_type": widget.type})

    def _on_channel_dropped_on_canvas(
        self: DashboardMainWindow, channel_key: str, col: int, row: int
    ) -> None:
        self.add_channel_widget(channel_key, col=col, row=row)

    def _on_channel_dropped_on_widget(
        self: DashboardMainWindow,
        widget_id: str,
        channel_key: str,
        local_pos: QPoint,
    ) -> None:
        active = self._workspace.active_tab
        if active is None:
            return
        cat = self.controller.catalog
        updated: list[WidgetSpec] = []
        for w in active.widgets:
            if w.id != widget_id:
                updated.append(w)
                continue
            w_type = self.widget_registry.get(w.type)
            if w_type is not None and (not w_type.requires_channels or w_type.max_channels == 0):
                return
            if w_type is not None and w_type.max_channels == 1:
                new_ids = (channel_key,)
                spec = cat.get(channel_key) if cat is not None else None
                new_title = spec.label if spec is not None else channel_key
                updated.append(
                    WidgetSpec(
                        id=w.id,
                        type=w.type,
                        title=new_title,
                        ids=new_ids,
                        x=w.x,
                        y=w.y,
                        w=w.w,
                        h=w.h,
                        options=copy.deepcopy(w.options),
                    )
                )
            else:
                new_ids = w.ids if channel_key in w.ids else (*w.ids, channel_key)
                opts = copy.deepcopy(w.options)
                card = self.workspace_area.canvas.card(widget_id)
                drop_fn = getattr(card, "handle_channel_drop_options", None)
                if callable(drop_fn):
                    res_opts = drop_fn(opts, channel_key, local_pos)
                    if isinstance(res_opts, dict):
                        opts = res_opts
                updated.append(
                    WidgetSpec(
                        id=w.id,
                        type=w.type,
                        title=w.title,
                        ids=new_ids,
                        x=w.x,
                        y=w.y,
                        w=w.w,
                        h=w.h,
                        options=opts,
                    )
                )
        self._replace_active_tab_widgets(tuple(updated))

    def duplicate_widget(self: DashboardMainWindow, widget_id: str) -> None:
        active = self._workspace.active_tab
        if active is None:
            return
        source = next((w for w in active.widgets if w.id == widget_id), None)
        if source is None:
            return
        rect = find_free_rect(
            active.widgets, source.w, source.h, max_cols=self.workspace_area.canvas.cols
        )
        if rect is None:
            return
        cloned = WidgetSpec(
            id=f"w-{uuid.uuid4().hex[:8]}",
            type=source.type,
            title=source.title,
            ids=source.ids,
            x=rect.x,
            y=rect.y,
            w=source.w,
            h=source.h,
            options=copy.deepcopy(source.options),
        )
        self._replace_active_tab_widgets((*active.widgets, cloned))

    def remove_widget(self: DashboardMainWindow, widget_id: str, *, confirm: bool = False) -> None:
        active = self._workspace.active_tab
        if active is None:
            return
        target = next((w for w in active.widgets if w.id == widget_id), None)
        if target is None:
            return
        if confirm:
            ans = QMessageBox.question(
                self,
                "Remove Widget",
                f'Remove widget "{target.title}" from tab "{active.name}"?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        self._replace_active_tab_widgets(tuple(w for w in active.widgets if w.id != widget_id))

    def register_default_workspace_hook(
        self: DashboardMainWindow, hook: Callable[[Workspace], Workspace]
    ) -> None:
        self._default_workspace_hooks.append(hook)

    def build_default_workspace(self: DashboardMainWindow) -> Workspace:
        default_preset = self.plugin_host.presets.default_preset()
        ws = default_preset.workspace if default_preset is not None else neutral_default_workspace()
        for hook in self._default_workspace_hooks:
            ws = hook(ws)
        return ws

    def restore_default_workspace(self: DashboardMainWindow, *, confirm: bool = False) -> None:
        default_preset = self.plugin_host.presets.default_preset()
        default_id = default_preset.id if default_preset is not None else ""
        default_name = default_preset.name if default_preset is not None else "Default"
        if confirm:
            if self.is_workspace_dirty():
                if not self.confirm_unsaved_workspace_changes("restore the default session"):
                    return
            else:
                ans = QMessageBox.question(
                    self,
                    "Restore Default Session",
                    "Replace the current workspace tabs, widgets, colors, and virtual "
                    f"parameters with the default {default_name} session?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return
        default_ws = self.build_default_workspace()
        self.commit_workspace(default_ws, notice=f"Restored {default_name} session")
        self._set_active_session_baseline(default_id, default_name, default_ws)

    def toggle_channel_catalog(self: DashboardMainWindow) -> None:
        self.dock_host.toggle_dock("channels")
        self._refresh_top_icons()
        self._sync_menu_states()

    def _on_dock_width_changed(self: DashboardMainWindow, _dock_id: str, _width: int) -> None:
        self.controller.store_settings(dock_widths=self.dock_host.dock_widths())

    def set_unit_system(self: DashboardMainWindow, unit_system: str) -> None:
        """Switch global display unit system ('metric' | 'imperial') across catalog and widgets."""
        self.controller.set_unit_system(unit_system)
        self._sync_workspace_ui()
        self._sync_menu_states(force=True)
        label = "Imperial" if self.controller.settings.unit_system == "imperial" else "Metric"
        self.toasts.push(f"Display units \u00b7 {label}")

    def toggle_theme(self: DashboardMainWindow) -> None:
        name, _ = self.controller.toggle_theme()
        self.apply_theme_name(name)

    def toggle_health_footer(self: DashboardMainWindow) -> None:
        self.footer.set_expanded(not self.footer.expanded)
        self._sync_menu_states()

    def toggle_fps_overlay(self: DashboardMainWindow) -> None:
        enabled = not bool(self.controller.settings.show_fps_overlay)
        self.controller.store_settings(show_fps_overlay=enabled)
        self.fps_overlay.setVisible(enabled)
        if enabled:
            self.fps_overlay.reposition()
        self._sync_menu_states(force=True)
