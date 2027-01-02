"""Plugin UI contribution mounting, toolbars, extension listener registries, and live reload."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, TypeVar

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QMessageBox, QToolBar, QToolButton, QWidget

from nulz import analytics as dashboard_analytics
from nulz import logfile as dashboard_log
from nulz import settings as dashboard_settings
from nulz.extensions import MenuContribution
from nulz.plugins.catalog import (
    PluginInstallResult,
    VerifiedPluginPackage,
    apply_verified_plugin,
    validate_apply_preconditions,
)
from nulz.qt_ui._shell_modeless import is_update_mutation_active
from nulz.qt_ui._shell_plugins_reload import (
    evaluate_plugin_safety_blockers,
    reset_stale_transport_on_plugin_reload,
)
from nulz.qt_ui._shell_rom_builder import sync_rom_builder_ui_on_plugins_reloaded
from nulz.qt_ui.theme import scaled_px
from nulz.qt_ui.ui_ids import set_ui_id

if TYPE_CHECKING:
    from collections.abc import Sequence

    from PySide6.QtGui import QAction

    from nulz.controller import ViewSnapshot
    from nulz.plugins.catalog import CatalogEntry, PluginApplyTransaction
    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.qt_ui.theme import ThemeTokens
    from nulz.workspace import SessionPreset

    _ThemeCb = Callable[[ThemeTokens], None]
    _ChromeCb = Callable[[ViewSnapshot, ThemeTokens], None]
    _StatusCb = Callable[[ViewSnapshot, ThemeTokens], list[tuple[str, str]]]
    _ProtoInfoCb = Callable[[], tuple[list[tuple[str, str]], str]]

LOG = dashboard_log.logger()

_Cb = TypeVar("_Cb")
_TogglePlan = tuple[bool, bool, tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]


def _add_listener(listeners: list[_Cb], callback: _Cb) -> None:
    if callback not in listeners:
        listeners.append(callback)


def _remove_listener(listeners: list[_Cb], callback: _Cb) -> None:
    if callback in listeners:
        listeners.remove(callback)


def _norm_plugin_ids(items: Sequence[object], exclude: Sequence[str] = ()) -> tuple[str, ...]:
    blocked = {str(x).strip().lower() for x in exclude}
    return tuple(
        dict.fromkeys(s for x in items if (s := str(x).strip().lower()) and s not in blocked)
    )


class _ShellPluginsMixin:
    """Plugin toolbars, UI contribution mounting, listener hooks, and live plugin reload."""

    def add_toolbar_action_button(
        self: DashboardMainWindow, toolbar: QToolBar, action: QAction
    ) -> QToolButton | None:
        """Mount ``action`` inside ``toolbar`` as a native raised QToolButton."""
        if action not in toolbar.actions():
            toolbar.addAction(action)
        btn = toolbar.widgetForAction(action)
        if isinstance(btn, QToolButton):
            btn.setAutoRaise(False)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            return btn
        return None

    def ensure_plugin_toolbar(self: DashboardMainWindow, toolbar_id: str, title: str) -> QToolBar:
        """Create or return a movable plugin-owned QToolBar on the same top row."""
        existing = self._plugin_toolbars.get(toolbar_id)
        if existing is not None:
            return existing
        tb = QToolBar(title, self)
        tb.setObjectName(f"PluginToolBar_{toolbar_id}")
        set_ui_id(tb, f"shell.toolbar.plugin.{toolbar_id}")
        tb.setProperty("plugin_toolbar", "true")
        tb.setMovable(True)
        tb.setFloatable(True)
        ico_s = scaled_px(14)
        tb.setIconSize(QSize(ico_s, ico_s))
        tb.setContentsMargins(0, 0, 0, 0)
        tb.setToolButtonStyle(self.top_bar.toolButtonStyle())
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, tb)
        self._plugin_toolbars[toolbar_id] = tb
        return tb

    def remove_plugin_toolbar(self: DashboardMainWindow, toolbar_id: str) -> None:
        """Remove and delete a plugin-owned QToolBar cleanly."""
        tb = self._plugin_toolbars.pop(toolbar_id, None)
        if tb is None:
            return
        for widget, owner in list(self._topbar_widget_owners.items()):
            if owner is tb:
                self._unmount_topbar_widget(widget)
        self.removeToolBar(tb)
        tb.hide()
        tb.setParent(None)
        tb.deleteLater()

    def _sync_ext_toolbar_visibility(self: DashboardMainWindow) -> None:
        """Hide ExtensionsToolBar when all of its widgets are hidden, show when any is visible."""
        if not hasattr(self, "ext_bar"):
            return
        has_visible = any(
            act.isVisible()
            for widget, act in self._topbar_widget_actions.items()
            if self._topbar_widget_owners.get(widget) is self.ext_bar
        )
        if self.ext_bar.isVisible() != has_visible:
            self.ext_bar.setVisible(has_visible)

    def _register_topbar_widget(
        self: DashboardMainWindow,
        widget: QWidget,
        *,
        toolbar: QToolBar | None = None,
        before: QAction | None = None,
        visible: bool | None = None,
    ) -> QAction:
        bar = self.top_bar if toolbar is None else toolbar
        explicitly_hidden = widget.isHidden() and widget.testAttribute(
            Qt.WidgetAttribute.WA_WState_ExplicitShowHide
        )
        want_visible = (not explicitly_hidden) if visible is None else bool(visible)
        act = bar.insertWidget(before, widget) if before is not None else bar.addWidget(widget)
        if isinstance(widget, QToolButton):
            widget.setAutoRaise(False)
            widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._topbar_widget_actions[widget] = act
        self._topbar_widget_owners[widget] = bar
        act.setVisible(want_visible)
        if bar is getattr(self, "ext_bar", None):
            self._sync_ext_toolbar_visibility()
        return act

    def set_topbar_widget_visible(
        self: DashboardMainWindow,
        widget: QWidget,
        visible: bool,  # noqa: FBT001
    ) -> None:
        """Explicitly show or hide a toolbar-mounted widget via its owning QAction."""
        want = bool(visible)
        act = self._topbar_widget_actions.get(widget)
        if act is not None:
            changed = act.isVisible() != want
            act.setVisible(want)
            widget.setVisible(want)
            if changed:
                owner = self._topbar_widget_owners.get(widget)
                if owner is getattr(self, "ext_bar", None):
                    self._sync_ext_toolbar_visibility()
                if owner is not None:
                    owner.updateGeometry()
        else:
            widget.setVisible(want)

    def add_topbar_extension_widget(
        self: DashboardMainWindow,
        widget: QWidget,
        *,
        toolbar_id: str | None = None,
    ) -> None:
        """Insert an extension status widget into its plugin QToolBar or the Extensions toolbar."""
        if toolbar_id is not None and toolbar_id in self._plugin_toolbars:
            self._register_topbar_widget(widget, toolbar=self._plugin_toolbars[toolbar_id])
            return
        self._register_topbar_widget(
            widget, toolbar=self.ext_bar, before=self._topbar_ext_anchor_action
        )

    def _unmount_topbar_widget(self: DashboardMainWindow, widget: QWidget) -> None:
        act = self._topbar_widget_actions.pop(widget, None)
        owner = self._topbar_widget_owners.pop(widget, self.top_bar)
        if act is not None:
            owner.removeAction(act)
        widget.hide()
        widget.setParent(None)
        widget.deleteLater()
        if owner is self.ext_bar:
            self._sync_ext_toolbar_visibility()

    def _all_top_toolbars(self: DashboardMainWindow) -> tuple[QToolBar, ...]:
        return (self.top_bar, *self._plugin_toolbars.values(), self.ext_bar)

    def _apply_toolbar_button_style(self: DashboardMainWindow, style_name: str) -> None:
        norm = dashboard_settings.normalize_toolbar_button_style(style_name)
        qt_style = (
            Qt.ToolButtonStyle.ToolButtonIconOnly
            if norm == "icon_only"
            else Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        for tb in self._all_top_toolbars():
            tb.setToolButtonStyle(qt_style)

    def set_toolbar_button_style(self: DashboardMainWindow, style_name: str) -> None:
        """Switch main QToolBar button display mode and persist it."""
        norm = dashboard_settings.normalize_toolbar_button_style(style_name)
        self._apply_toolbar_button_style(norm)
        self.controller.store_settings(toolbar_button_style=norm)
        self._sync_menu_states(force=True)

    def _sync_plugin_pills(self: DashboardMainWindow) -> None:
        active = {pill.pill_id: pill for pill in self.status_pill_registry.all()}
        for sid in list(self._mounted_plugin_pills):
            cur = active.get(sid)
            if cur is None or cur.factory is not self._mounted_plugin_pill_factories.get(sid):
                widget = self._mounted_plugin_pills.pop(sid)
                self._mounted_plugin_pill_factories.pop(sid, None)
                self._unmount_topbar_widget(widget)
        for pill in self.status_pill_registry.all():
            if pill.pill_id in self._mounted_plugin_pills or not callable(pill.factory):
                continue
            try:
                widget = pill.factory(self)
            except Exception:
                LOG.debug("plugin status pill %s failed to build", pill.pill_id, exc_info=True)
                continue
            if isinstance(widget, QWidget):
                prefix = pill.pill_id.split(".", 1)[0] if "." in pill.pill_id else ""
                tb_id = prefix if prefix in self._plugin_toolbars else None
                self.add_topbar_extension_widget(widget, toolbar_id=tb_id)
                self._mounted_plugin_pills[pill.pill_id] = widget
                self._mounted_plugin_pill_factories[pill.pill_id] = pill.factory

    def _sync_plugin_toolbar_items(self: DashboardMainWindow) -> None:
        active = {item.item_id: item for item in self.toolbar_registry.all()}
        for sid in list(self._mounted_plugin_toolbar_items):
            cur = active.get(sid)
            cur_key = (cur.factory, cur.location, cur.prepend) if cur is not None else None
            if cur is None or cur_key != self._mounted_plugin_toolbar_keys.get(sid):
                widget = self._mounted_plugin_toolbar_items.pop(sid)
                self._mounted_plugin_toolbar_keys.pop(sid, None)
                if widget in self._topbar_widget_actions:
                    self._unmount_topbar_widget(widget)
                else:
                    self.tab_bar.remove_tool_button(widget)
        for item in self.toolbar_registry.all():
            if item.item_id in self._mounted_plugin_toolbar_items or not callable(item.factory):
                continue
            try:
                widget = item.factory(self)
            except Exception:
                LOG.debug("plugin toolbar item %s failed to build", item.item_id, exc_info=True)
                continue
            if isinstance(widget, QWidget):
                if item.location == "topbar":
                    self.add_topbar_extension_widget(widget)
                else:
                    self.add_tabbar_tool_button(widget, prepend=item.prepend)
                self._mounted_plugin_toolbar_items[item.item_id] = widget
                key = (item.factory, item.location, item.prepend)
                self._mounted_plugin_toolbar_keys[item.item_id] = key

    def _sync_plugin_widget_factories(self: DashboardMainWindow) -> None:
        active = {wspec.type_id: wspec for wspec in self.widget_registry.all()}
        for tid in list(self._mounted_plugin_widget_factories):
            cur = active.get(tid)
            if cur is None or cur.factory is not self._mounted_plugin_widget_factory_refs.get(tid):
                self._mounted_plugin_widget_factories.discard(tid)
                self._mounted_plugin_widget_factory_refs.pop(tid, None)
                self.factory_registry.unregister(tid)
        for wspec in self.widget_registry.all():
            if callable(wspec.factory) and not self.factory_registry.has(wspec.type_id):
                self.factory_registry.register(wspec.type_id, wspec.factory)
                self._mounted_plugin_widget_factories.add(wspec.type_id)
                self._mounted_plugin_widget_factory_refs[wspec.type_id] = wspec.factory

    def _sync_plugin_docks(self: DashboardMainWindow) -> None:
        active = {dspec.dock_id: dspec for dspec in self.dock_registry.all()}
        for did in list(self._mounted_plugin_docks):
            cur = active.get(did)
            if cur is None or cur.factory is not self._mounted_plugin_dock_factories.get(did):
                self._mounted_plugin_docks.pop(did, None)
                self._mounted_plugin_dock_factories.pop(did, None)
                self.dock_host.unregister_dock_widget(did)
        for dspec in self.dock_registry.all():
            if not callable(dspec.factory) or self.dock_host.dock_widget(dspec.dock_id) is not None:
                continue
            try:
                dock_widget = dspec.factory(self)
            except Exception:
                LOG.debug("plugin dock %s failed to build", dspec.dock_id, exc_info=True)
                continue
            if isinstance(dock_widget, QWidget):
                self.dock_host.register_dock_widget(dspec.dock_id, dock_widget, visible=False)
                self._mounted_plugin_docks[dspec.dock_id] = dock_widget
                self._mounted_plugin_dock_factories[dspec.dock_id] = dspec.factory

    def _sync_plugin_menus(self: DashboardMainWindow) -> None:
        menu_changed = False
        if self.menu_registry is not self.plugin_host.menus:
            for contrib in self.plugin_host.menus.menus():
                existing = {m.item_id for m in self.menu_registry.items_for(contrib.menu_id)}
                fresh_items = tuple(i for i in contrib.items if i.item_id not in existing)
                if fresh_items:
                    self.menu_registry.register(
                        MenuContribution(
                            menu_id=contrib.menu_id,
                            title=contrib.title,
                            items=fresh_items,
                            order=contrib.order,
                            parent_menu=contrib.parent_menu,
                        )
                    )
                    menu_changed = True
        menu_sig = self._current_menu_sig()
        if menu_changed or menu_sig != self._last_plugin_menu_sig:
            self._build_menubar()

    def mount_plugin_ui_contributions(self: DashboardMainWindow) -> None:
        """Sync status pills, toolbar items, widgets, docks, and menus from ``self.plugin_host``."""
        self._sync_plugin_pills()
        self._sync_plugin_toolbar_items()
        self._sync_plugin_widget_factories()
        self._sync_plugin_docks()
        self._sync_plugin_menus()

    def register_theme_listener(self: DashboardMainWindow, callback: _ThemeCb) -> None:
        _add_listener(self._theme_listeners, callback)
        callback(self._theme)

    def unregister_theme_listener(self: DashboardMainWindow, callback: _ThemeCb) -> None:
        _remove_listener(self._theme_listeners, callback)

    def register_chrome_sync_listener(self: DashboardMainWindow, callback: _ChromeCb) -> None:
        _add_listener(self._chrome_sync_listeners, callback)

    def unregister_chrome_sync_listener(self: DashboardMainWindow, callback: _ChromeCb) -> None:
        _remove_listener(self._chrome_sync_listeners, callback)

    def register_status_bar_contributor(self: DashboardMainWindow, callback: _StatusCb) -> None:
        _add_listener(self._status_bar_contributors, callback)

    def unregister_status_bar_contributor(self: DashboardMainWindow, callback: _StatusCb) -> None:
        _remove_listener(self._status_bar_contributors, callback)

    def register_protocol_info_contributor(
        self: DashboardMainWindow, callback: _ProtoInfoCb
    ) -> None:
        _add_listener(self._protocol_info_contributors, callback)

    def unregister_protocol_info_contributor(
        self: DashboardMainWindow, callback: _ProtoInfoCb
    ) -> None:
        _remove_listener(self._protocol_info_contributors, callback)

    def _get_plugin_settings(self: DashboardMainWindow, plugin_id: str) -> dict[str, Any]:
        store = getattr(self.controller.settings, "plugin_settings", None)
        if isinstance(store, Mapping):
            raw = store.get(plugin_id)
            if isinstance(raw, Mapping):
                return dict(raw)
        fallback = self._plugin_settings_fallback.get(plugin_id)
        return dict(fallback) if isinstance(fallback, Mapping) else {}

    def _set_plugin_settings(
        self: DashboardMainWindow, plugin_id: str, data: Mapping[str, Any]
    ) -> None:
        copied = dict(data)
        self._plugin_settings_fallback[str(plugin_id)] = copied
        if hasattr(self.controller.settings, "plugin_settings"):
            cur_store = getattr(self.controller.settings, "plugin_settings", None)
            updated = (
                {str(k): dict(v) for k, v in cur_store.items() if isinstance(v, Mapping)}
                if isinstance(cur_store, Mapping)
                else {}
            )
            updated[str(plugin_id)] = copied
            self.controller.store_settings(plugin_settings=updated)

    def register_shutdown_listener(self: DashboardMainWindow, callback: Callable[[], None]) -> None:
        _add_listener(self._shutdown_listeners, callback)

    def unregister_shutdown_listener(
        self: DashboardMainWindow, callback: Callable[[], None]
    ) -> None:
        _remove_listener(self._shutdown_listeners, callback)

    def register_close_guard(self: DashboardMainWindow, guard: Callable[[], bool]) -> None:
        """Register a callback invoked on window close; return False to cancel close."""
        _add_listener(self._close_guards, guard)

    def play_cue(self: DashboardMainWindow, cue: str) -> None:
        """Play a short non-blocking UI audio cue if sound effects are enabled."""
        self.audio.play(cue)

    def notify_desktop(  # noqa: PLR0913
        self: DashboardMainWindow,
        title: str,
        body: str,
        *,
        enabled: bool = True,
        only_when_inactive: bool = True,
        is_surface_visible: bool = True,
        on_click: Callable[[], None] | None = None,
    ) -> bool:
        """Deliver a desktop notification when the window is unfocused or the surface is hidden."""
        return self.notifier.notify(
            title,
            body,
            enabled=enabled,
            only_when_inactive=only_when_inactive,
            is_surface_visible=is_surface_visible,
            on_click=on_click,
        )

    def rebuild_menubar(self: DashboardMainWindow) -> None:
        """Rebuild the menu bar after an extension registers menu contributions."""
        self._build_menubar()

    def _store_plugin_toggle_state(
        self: DashboardMainWindow,
        disabled_ids: tuple[str, ...],
        enabled_ids: tuple[str, ...] | None = None,
    ) -> None:
        norm_disabled = _norm_plugin_ids(disabled_ids)
        changes: dict[str, object] = {"disabled_plugins": norm_disabled}
        if enabled_ids is not None:
            norm_enabled = _norm_plugin_ids(enabled_ids, exclude=norm_disabled)
            self._enabled_plugins_cache = norm_enabled
            if hasattr(self.controller.settings, "enabled_plugins"):
                changes["enabled_plugins"] = norm_enabled
        self.controller.store_settings(**changes)

    def _plugin_update_safety_check(
        self: DashboardMainWindow,
        *,
        plugin_id: str | None = None,
        action: str = "",
    ) -> list[str]:
        return evaluate_plugin_safety_blockers(self, plugin_id=plugin_id, action=action)

    def _compute_apply_toggle_plan(
        self: DashboardMainWindow,
        pid: str,
        *,
        enable_on_fresh: bool,
        allow_existing_disabled: bool,
    ) -> _TogglePlan:
        prev_rec = self.plugin_host.status(pid)
        was_loaded = self.plugin_host.get_plugin(pid) is not None
        prev_dis = tuple(self.controller.settings.disabled_plugins)
        prev_en = tuple(str(x) for x in self.controller.settings.enabled_plugins)
        cli_dis = set(_norm_plugin_ids(getattr(self.plan, "disabled_plugins", ())))
        if pid in cli_dis:
            active = False
        elif prev_rec is not None and not enable_on_fresh and allow_existing_disabled:
            active = was_loaded or (
                prev_rec.state != "disabled" and pid not in {x.strip().lower() for x in prev_dis}
            )
        else:
            active = True
        if active and enable_on_fresh:
            next_dis = tuple(x for x in prev_dis if x.strip().lower() != pid)
            next_en = tuple(dict.fromkeys((*prev_en, pid)))
        else:
            next_dis, next_en = prev_dis, prev_en
        return was_loaded, active, prev_dis, prev_en, next_dis, next_en

    def _safe_reload_plugins_live(
        self: DashboardMainWindow,
        disabled_ids: tuple[str, ...],
        enabled_ids: tuple[str, ...],
        *,
        context: str,
    ) -> None:
        try:
            self._reload_plugins_live(disabled_ids, enabled_ids)
        except Exception:
            LOG.warning("%s", context, exc_info=True)

    def _rollback_live_plugin_swap(
        self: DashboardMainWindow,
        pid: str,
        tx: PluginApplyTransaction,
        prev_dis: tuple[str, ...],
        prev_en: tuple[str, ...],
    ) -> None:
        with contextlib.suppress(Exception):
            self.plugin_host.unload_plugin(pid)
        with contextlib.suppress(Exception):
            self.plugin_host.forget_plugin(pid)
        tx.rollback()
        ctx = f"failed to reload plugins after rollback of {pid}"
        self._safe_reload_plugins_live(prev_dis, prev_en, context=ctx)

    def _execute_live_plugin_swap(
        self: DashboardMainWindow,
        verified: VerifiedPluginPackage,
        pid: str,
        *,
        overwrite: bool,
        plan: _TogglePlan,
    ) -> tuple[bool, PluginInstallResult | None, str]:
        was_loaded, active, prev_dis, prev_en, next_dis, next_en = plan
        try:
            validate_apply_preconditions(verified, self._plugins_dir, overwrite=overwrite)
        except Exception as exc:  # noqa: BLE001
            return False, None, str(exc)

        if was_loaded:
            self.plugin_host.unload_plugin(pid)
        try:
            tx = apply_verified_plugin(verified, self._plugins_dir, overwrite=overwrite)
        except Exception as exc:  # noqa: BLE001
            if was_loaded:
                ctx = f"failed to restore plugin {pid} after swap error"
                self._safe_reload_plugins_live(prev_dis, prev_en, context=ctx)
            return False, None, str(exc)

        if not active:
            result = tx.commit()
            ctx = f"post-commit reload failed for inactive plugin {pid}"
            self._safe_reload_plugins_live(prev_dis, prev_en, context=ctx)
            self._mark_plugin_updated_in_cache(result)
            return True, result, ""

        try:
            self._reload_plugins_live(next_dis, next_en)
        except Exception as exc:
            LOG.warning("live plugin reload failed for %s; rolling back", pid, exc_info=True)
            self._rollback_live_plugin_swap(pid, tx, prev_dis, prev_en)
            return False, None, str(exc)

        rec = self.plugin_host.status(pid)
        if rec is not None and rec.state == "loaded" and not rec.ui_error:
            result = tx.commit()
            if next_dis != prev_dis or next_en != prev_en:
                self._store_plugin_toggle_state(next_dis, next_en)
            self._mark_plugin_updated_in_cache(result)
            return True, result, ""

        err = (
            (rec.ui_error or rec.error or f"state={rec.state}")
            if rec is not None
            else "plugin failed to load after installation"
        )
        self._rollback_live_plugin_swap(pid, tx, prev_dis, prev_en)
        return False, None, err

    def apply_verified_plugin_live(
        self: DashboardMainWindow,
        verified: VerifiedPluginPackage,
        *,
        overwrite: bool = True,
        enable_on_fresh: bool = True,
        allow_existing_disabled: bool = True,
    ) -> tuple[bool, PluginInstallResult | None, str]:
        """Phase B (GUI thread): gate safety, swap verified package, reload, commit or rollback."""
        if self._plugin_apply_in_flight:
            return False, None, "Another plugin apply operation is already in progress."

        pid = verified.plugin_id.strip().lower()
        was_installed = self.plugin_host.status(pid) is not None
        action = "update" if (overwrite and was_installed) else "install"
        source = "catalog" if verified.source_kind == "catalog" else "local"

        blockers = self._plugin_update_safety_check(
            plugin_id=verified.plugin_id,
            action=action,
        )
        if blockers:
            return False, None, "; ".join(blockers)

        if pid == "core.workbench" or self.plugin_host.is_builtin_plugin(pid):
            return False, None, f"plugin ID {pid!r} is reserved by a built-in plugin"

        self._invalidate_background_update_check()
        plan = self._compute_apply_toggle_plan(
            pid,
            enable_on_fresh=enable_on_fresh,
            allow_existing_disabled=allow_existing_disabled,
        )
        self._plugin_apply_in_flight = True
        try:
            ok, res, detail = self._execute_live_plugin_swap(
                verified, pid, overwrite=overwrite, plan=plan
            )
            dashboard_analytics.track(
                "plugin_action",
                {
                    "action": action,
                    "source": source,
                    "plugin_id": dashboard_analytics.sanitize_plugin_id(pid),
                    "outcome": "ok" if ok else "failed",
                },
            )
            return ok, res, detail
        finally:
            self._plugin_apply_in_flight = False

    def _reload_plugins_live(
        self: DashboardMainWindow,
        disabled_ids: tuple[str, ...],
        enabled_ids: tuple[str, ...] | None = None,
    ) -> None:
        cli_disabled = _norm_plugin_ids(getattr(self.plan, "disabled_plugins", ()))
        effective_disabled = _norm_plugin_ids((*disabled_ids, *cli_disabled))
        base_enabled = (
            enabled_ids
            if enabled_ids is not None
            else getattr(self.controller.settings, "enabled_plugins", self._enabled_plugins_cache)
        )
        effective_enabled = _norm_plugin_ids(base_enabled, exclude=effective_disabled)
        if hasattr(self.controller, "watch_manager"):
            self.controller.watch_manager.on_plugins_reloaded()
        self.plugin_host.load_core(
            include_entry_points=True,
            plugin_dirs=self._plugin_dirs,
            disabled_ids=effective_disabled,
            enabled_ids=effective_enabled,
        )
        reset_stale_transport_on_plugin_reload(self)
        self.plugin_host.load_ui(self)
        self.mount_plugin_ui_contributions()
        refresh_defs = getattr(self.rom_plugin, "refresh_plugin_definitions", None)
        if callable(refresh_defs):
            refresh_defs()
        if hasattr(self.controller, "on_plugins_reloaded"):
            self.controller.on_plugins_reloaded()
        else:
            self.controller.sync_workspace_runtime()
        if (
            self._demo
            and self.controller.demo_source
            and self.controller.player is None
            and hasattr(self.controller, "resolve_demo_source")
        ):
            next_prov, next_id, _next_name = self.controller.resolve_demo_source(self._demo_source)
            if (
                next_prov is not self.controller.active_demo_provider
                or next_id != self.controller.active_demo_source_id
            ):
                self._start_demo_checked()
        on_reloaded = getattr(self.rom_plugin, "on_plugins_reloaded", None)
        if callable(on_reloaded):
            on_reloaded()
        on_agent_reloaded = getattr(self.agent_plugin, "on_plugins_reloaded", None)
        if callable(on_agent_reloaded):
            on_agent_reloaded()
        self._sync_workspace_ui()
        self._sync_menu_states(force=True)
        sync_rom_builder_ui_on_plugins_reloaded(self)
        if any(
            not ((rec.manifest is not None and rec.manifest.builtin) or rec.source == "builtin")
            for rec in self.plugin_host.statuses()
        ):
            self.toasts.dismiss("plugin_catalog_onboarding")
        self._enabled_plugins_cache = effective_enabled

    def _prompt_load_plugin_preset(
        self: DashboardMainWindow, plugin_name: str, preset: SessionPreset
    ) -> bool:
        ans = QMessageBox.question(
            self,
            "Load Plugin Session Preset",
            f'Plugin "{plugin_name}" provides the "{preset.name}" session preset.\n\n'
            "Load it now? You can switch sessions later from File -> Manage Sessions.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        return ans == QMessageBox.StandardButton.Yes

    def _plugin_default_presets(
        self: DashboardMainWindow, preset_provider_ids: set[str]
    ) -> list[SessionPreset]:
        out: list[SessionPreset] = []
        seen: set[str] = set()
        for provider in self.plugin_host.presets.providers():
            if provider.provider_id.strip().lower() not in preset_provider_ids:
                continue
            default_id = str(getattr(provider, "default_preset_id", "") or "").strip()
            if not default_id:
                continue
            preset = next(
                (p for p in provider.presets() if p.id == default_id), None
            ) or self.plugin_host.presets.get_preset(default_id)
            if preset is not None and preset.id not in seen:
                seen.add(preset.id)
                out.append(preset)
        return out

    def _offer_newly_activated_plugin_presets(
        self: DashboardMainWindow, newly_loaded: Sequence[str]
    ) -> None:
        for pid in newly_loaded:
            record = self.plugin_host.status(pid)
            if record is None:
                continue
            preset_ids = set(_norm_plugin_ids(record.owned_capabilities.get("preset", ())))
            if not preset_ids:
                continue
            plugin_name = record.manifest.name if record.manifest and record.manifest.name else pid
            for preset in self._plugin_default_presets(preset_ids):
                if preset.id == self._active_preset_id:
                    continue
                if not self._prompt_load_plugin_preset(plugin_name, preset):
                    continue
                if not self.confirm_unsaved_workspace_changes(f'load "{preset.name}"'):
                    continue
                self._apply_loaded_session_preset(preset)
                return

    def open_plugins_dialog(
        self: DashboardMainWindow,
        *,
        catalog_entries: Sequence[CatalogEntry] | None = None,
        urlopen_fn: Callable[..., Any] | None = None,
        initial_tab: str | None = None,
    ) -> None:
        if self.bus_exclusive_active:
            return
        if is_update_mutation_active(self):
            self.toasts.push("Cannot open Plugin Manager while an update is being applied.")
            return
        self._invalidate_background_update_check()
        from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog  # noqa: PLC0415

        settings = self.controller.settings
        pm_channel = dashboard_settings.normalize_update_channel(
            getattr(settings, "update_channel", None)
        )
        pm_include_pre = pm_channel == "prerelease"
        eff_catalog: Sequence[CatalogEntry] = (
            self._load_catalog_entries_local_safe(include_prereleases=pm_include_pre)
            if catalog_entries is None
            else catalog_entries
        )
        eff_urlopen = self.services.plugin_catalog.urlopen_fn if urlopen_fn is None else urlopen_fn
        can_refresh = catalog_entries is None and callable(
            getattr(self.services.plugin_catalog, "refresh_remote_entries", None)
        )
        dlg = PluginManagerDialog(
            self.plugin_host,
            plugins_dir=self._plugins_dir,
            plugin_dirs=self._plugin_dirs,
            disabled_plugins=settings.disabled_plugins,
            enabled_plugins=getattr(settings, "enabled_plugins", self._enabled_plugins_cache),
            cli_disabled_plugins=getattr(self.plan, "disabled_plugins", ()),
            on_disabled_changed=self._store_plugin_toggle_state,
            on_toggle_state_changed=self._store_plugin_toggle_state,
            on_reload_plugins=self._reload_plugins_live,
            on_apply_verified_plugin=self.apply_verified_plugin_live,
            on_open_software_updates=lambda: self.open_update_dialog(auto_check=None),
            on_update_info_changed=lambda u, ch=pm_channel: self._sync_plugin_updates_from_dialog(
                u, ch
            ),
            on_refresh_catalog=(
                (
                    lambda ev, pre=pm_include_pre: self._refresh_catalog_entries_worker(
                        ev, include_prereleases=pre
                    )
                )
                if can_refresh
                else None
            ),
            initial_update_info=self._available_plugin_updates,
            etag_cache=self._release_etag_cache,
            safety_check=self._plugin_update_safety_check,
            catalog_entries=eff_catalog,
            urlopen_fn=eff_urlopen,
            include_prereleases=pm_include_pre,
            get_dir=self.dialog_dir,
            remember_dir=self.remember_dialog_dir,
            dialogs=self.services.dialogs,
            initial_tab=initial_tab,
            parent=self,
        )
        before_loaded = frozenset(self.plugin_host.loaded_plugin_ids())
        self._active_plugins_dialog = dlg
        try:
            dlg.exec()
        finally:
            self._active_plugins_dialog = None
            dlg.deleteLater()
        newly_loaded = tuple(
            pid for pid in self.plugin_host.loaded_plugin_ids() if pid not in before_loaded
        )
        if newly_loaded and not self.closed:
            self._offer_newly_activated_plugin_presets(newly_loaded)
