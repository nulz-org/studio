"""Plugin UI contribution mounting, toolbars, extension listener registries, and live reload."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QToolBar, QToolButton, QWidget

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
from nulz.qt_ui.theme import scaled_px
from nulz.qt_ui.ui_ids import set_ui_id
from nulz.updater import check_plugin_install_safety

if TYPE_CHECKING:
    from collections.abc import Sequence

    from PySide6.QtGui import QAction

    from nulz.controller import ViewSnapshot
    from nulz.plugins.catalog import CatalogEntry, PluginApplyTransaction
    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.qt_ui.theme import ThemeTokens

LOG = dashboard_log.logger()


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
        active_pills = {pill.pill_id: pill for pill in self.status_pill_registry.all()}
        for stale_id in list(self._mounted_plugin_pills):
            active_pill = active_pills.get(stale_id)
            if (
                active_pill is None
                or active_pill.factory is not self._mounted_plugin_pill_factories.get(stale_id)
            ):
                widget = self._mounted_plugin_pills.pop(stale_id)
                self._mounted_plugin_pill_factories.pop(stale_id, None)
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
        active_tb = {item.item_id: item for item in self.toolbar_registry.all()}
        for stale_id in list(self._mounted_plugin_toolbar_items):
            active_item = active_tb.get(stale_id)
            cur_key = (
                (active_item.factory, active_item.location, active_item.prepend)
                if active_item is not None
                else None
            )
            if active_item is None or cur_key != self._mounted_plugin_toolbar_keys.get(stale_id):
                widget = self._mounted_plugin_toolbar_items.pop(stale_id)
                self._mounted_plugin_toolbar_keys.pop(stale_id, None)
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
                self._mounted_plugin_toolbar_keys[item.item_id] = (
                    item.factory,
                    item.location,
                    item.prepend,
                )

    def _sync_plugin_widget_factories(self: DashboardMainWindow) -> None:
        active_widgets = {wspec.type_id: wspec for wspec in self.widget_registry.all()}
        for stale_tid in list(self._mounted_plugin_widget_factories):
            active_wspec = active_widgets.get(stale_tid)
            if (
                active_wspec is None
                or active_wspec.factory
                is not self._mounted_plugin_widget_factory_refs.get(stale_tid)
            ):
                self._mounted_plugin_widget_factories.discard(stale_tid)
                self._mounted_plugin_widget_factory_refs.pop(stale_tid, None)
                self.factory_registry.unregister(stale_tid)
        for wspec in self.widget_registry.all():
            if callable(wspec.factory) and not self.factory_registry.has(wspec.type_id):
                self.factory_registry.register(wspec.type_id, wspec.factory)
                self._mounted_plugin_widget_factories.add(wspec.type_id)
                self._mounted_plugin_widget_factory_refs[wspec.type_id] = wspec.factory

    def _sync_plugin_docks(self: DashboardMainWindow) -> None:
        active_docks = {dspec.dock_id: dspec for dspec in self.dock_registry.all()}
        for stale_did in list(self._mounted_plugin_docks):
            active_dspec = active_docks.get(stale_did)
            if (
                active_dspec is None
                or active_dspec.factory is not self._mounted_plugin_dock_factories.get(stale_did)
            ):
                self._mounted_plugin_docks.pop(stale_did, None)
                self._mounted_plugin_dock_factories.pop(stale_did, None)
                self.dock_host.unregister_dock_widget(stale_did)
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

    def register_theme_listener(
        self: DashboardMainWindow, callback: Callable[[ThemeTokens], None]
    ) -> None:
        if callback not in self._theme_listeners:
            self._theme_listeners.append(callback)
        callback(self._theme)

    def unregister_theme_listener(
        self: DashboardMainWindow, callback: Callable[[ThemeTokens], None]
    ) -> None:
        if callback in self._theme_listeners:
            self._theme_listeners.remove(callback)

    def register_chrome_sync_listener(
        self: DashboardMainWindow, callback: Callable[[ViewSnapshot, ThemeTokens], None]
    ) -> None:
        if callback not in self._chrome_sync_listeners:
            self._chrome_sync_listeners.append(callback)

    def unregister_chrome_sync_listener(
        self: DashboardMainWindow, callback: Callable[[ViewSnapshot, ThemeTokens], None]
    ) -> None:
        if callback in self._chrome_sync_listeners:
            self._chrome_sync_listeners.remove(callback)

    def register_status_bar_contributor(
        self: DashboardMainWindow,
        callback: Callable[[ViewSnapshot, ThemeTokens], list[tuple[str, str]]],
    ) -> None:
        if callback not in self._status_bar_contributors:
            self._status_bar_contributors.append(callback)

    def unregister_status_bar_contributor(
        self: DashboardMainWindow,
        callback: Callable[[ViewSnapshot, ThemeTokens], list[tuple[str, str]]],
    ) -> None:
        if callback in self._status_bar_contributors:
            self._status_bar_contributors.remove(callback)

    def register_protocol_info_contributor(
        self: DashboardMainWindow,
        callback: Callable[[], tuple[list[tuple[str, str]], str]],
    ) -> None:
        if callback not in self._protocol_info_contributors:
            self._protocol_info_contributors.append(callback)

    def unregister_protocol_info_contributor(
        self: DashboardMainWindow,
        callback: Callable[[], tuple[list[tuple[str, str]], str]],
    ) -> None:
        if callback in self._protocol_info_contributors:
            self._protocol_info_contributors.remove(callback)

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
        if callback not in self._shutdown_listeners:
            self._shutdown_listeners.append(callback)

    def unregister_shutdown_listener(
        self: DashboardMainWindow, callback: Callable[[], None]
    ) -> None:
        if callback in self._shutdown_listeners:
            self._shutdown_listeners.remove(callback)

    def register_close_guard(self: DashboardMainWindow, guard: Callable[[], bool]) -> None:
        """Register a callback invoked on window close; return False to cancel close."""
        if guard not in self._close_guards:
            self._close_guards.append(guard)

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
        norm_disabled = tuple(
            dict.fromkeys(str(x).strip().lower() for x in disabled_ids if str(x).strip())
        )
        changes: dict[str, object] = {"disabled_plugins": norm_disabled}
        if enabled_ids is not None:
            norm_enabled = tuple(
                dict.fromkeys(
                    str(x).strip().lower()
                    for x in enabled_ids
                    if str(x).strip() and str(x).strip().lower() not in norm_disabled
                )
            )
            self._enabled_plugins_cache = norm_enabled
            if hasattr(self.controller.settings, "enabled_plugins"):
                changes["enabled_plugins"] = norm_enabled
        self.controller.store_settings(**changes)

    def _plugin_update_safety_check(self: DashboardMainWindow) -> list[str]:
        return list(check_plugin_install_safety(self.install_safety_state()))

    def _compute_apply_toggle_plan(
        self: DashboardMainWindow,
        pid: str,
        *,
        enable_on_fresh: bool,
        allow_existing_disabled: bool,
    ) -> tuple[bool, bool, tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        prev_rec = self.plugin_host.status(pid)
        was_installed = prev_rec is not None
        was_loaded = self.plugin_host.get_plugin(pid) is not None
        prev_disabled = tuple(self.controller.settings.disabled_plugins)
        prev_enabled = tuple(str(x) for x in self.controller.settings.enabled_plugins)
        cli_disabled = {
            str(x).strip().lower()
            for x in getattr(self.plan, "disabled_plugins", ())
            if str(x).strip()
        }
        if pid in cli_disabled:
            should_be_active = False
        elif was_installed and not enable_on_fresh and allow_existing_disabled:
            should_be_active = was_loaded or (
                prev_rec is not None
                and prev_rec.state != "disabled"
                and pid not in {x.strip().lower() for x in prev_disabled}
            )
        else:
            should_be_active = True

        if should_be_active and enable_on_fresh:
            next_disabled = tuple(x for x in prev_disabled if x.strip().lower() != pid)
            next_enabled = tuple(dict.fromkeys((*prev_enabled, pid)))
        else:
            next_disabled = prev_disabled
            next_enabled = prev_enabled
        return (
            was_loaded,
            should_be_active,
            prev_disabled,
            prev_enabled,
            next_disabled,
            next_enabled,
        )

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
        prev_disabled: tuple[str, ...],
        prev_enabled: tuple[str, ...],
    ) -> None:
        with contextlib.suppress(Exception):
            self.plugin_host.unload_plugin(pid)
        with contextlib.suppress(Exception):
            self.plugin_host.forget_plugin(pid)
        tx.rollback()
        self._safe_reload_plugins_live(
            prev_disabled,
            prev_enabled,
            context=f"failed to reload plugins after rollback of {pid}",
        )

    def _execute_live_plugin_swap(
        self: DashboardMainWindow,
        verified: VerifiedPluginPackage,
        pid: str,
        *,
        overwrite: bool,
        plan: tuple[bool, bool, tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]],
    ) -> tuple[bool, PluginInstallResult | None, str]:
        was_loaded, should_be_active, prev_disabled, prev_enabled, next_disabled, next_enabled = (
            plan
        )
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
                self._safe_reload_plugins_live(
                    prev_disabled,
                    prev_enabled,
                    context=f"failed to restore plugin {pid} after swap error",
                )
            return False, None, str(exc)

        if not should_be_active:
            result = tx.commit()
            self._safe_reload_plugins_live(
                prev_disabled,
                prev_enabled,
                context=f"post-commit reload failed for inactive plugin {pid}",
            )
            self._mark_plugin_updated_in_cache(result)
            return True, result, ""

        try:
            self._reload_plugins_live(next_disabled, next_enabled)
        except Exception as exc:
            LOG.warning("live plugin reload failed for %s; rolling back", pid, exc_info=True)
            self._rollback_live_plugin_swap(pid, tx, prev_disabled, prev_enabled)
            return False, None, str(exc)

        rec = self.plugin_host.status(pid)
        if rec is not None and rec.state == "loaded" and not rec.ui_error:
            result = tx.commit()
            if next_disabled != prev_disabled or next_enabled != prev_enabled:
                self._store_plugin_toggle_state(next_disabled, next_enabled)
            self._mark_plugin_updated_in_cache(result)
            return True, result, ""

        err_detail = (
            (rec.ui_error or rec.error or f"state={rec.state}")
            if rec is not None
            else "plugin failed to load after installation"
        )
        self._rollback_live_plugin_swap(pid, tx, prev_disabled, prev_enabled)
        return False, None, err_detail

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
        blockers = self._plugin_update_safety_check()
        if blockers:
            return False, None, "; ".join(blockers)

        pid = verified.plugin_id.strip().lower()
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
                    "action": "update" if overwrite else "install",
                    "source": "catalog",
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
        cli_disabled = tuple(
            str(x).strip().lower()
            for x in getattr(self.plan, "disabled_plugins", ())
            if str(x).strip()
        )
        effective_disabled = tuple(dict.fromkeys((*disabled_ids, *cli_disabled)))
        base_enabled = (
            enabled_ids
            if enabled_ids is not None
            else getattr(self.controller.settings, "enabled_plugins", self._enabled_plugins_cache)
        )
        effective_enabled = tuple(
            dict.fromkeys(
                str(x).strip().lower()
                for x in base_enabled
                if str(x).strip() and str(x).strip().lower() not in effective_disabled
            )
        )
        self._enabled_plugins_cache = effective_enabled
        if hasattr(self.controller, "watch_manager"):
            self.controller.watch_manager.on_plugins_reloaded()
        self.plugin_host.load_core(
            include_entry_points=True,
            plugin_dirs=self._plugin_dirs,
            disabled_ids=effective_disabled,
            enabled_ids=effective_enabled,
        )
        if not self._transport_interface:
            self._resolve_default_transport_interface()
            self._sync_controller_adapter_config()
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
        self._sync_workspace_ui()
        self._sync_menu_states(force=True)

    def open_plugins_dialog(
        self: DashboardMainWindow,
        *,
        catalog_entries: Sequence[CatalogEntry] | None = None,
        urlopen_fn: Callable[..., Any] | None = None,
    ) -> None:
        if self.bus_exclusive_active:
            return
        self._invalidate_background_update_check()
        from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog  # noqa: PLC0415

        pm_channel = str(getattr(self.controller.settings, "update_channel", "stable") or "stable")
        pm_include_pre = pm_channel == "prerelease"
        if catalog_entries is None:
            eff_catalog: Sequence[CatalogEntry] = self._load_catalog_entries_local_safe(
                include_prereleases=pm_include_pre
            )
        else:
            eff_catalog = catalog_entries
        eff_urlopen = self.services.plugin_catalog.urlopen_fn if urlopen_fn is None else urlopen_fn
        can_refresh_remote = catalog_entries is None and callable(
            getattr(self.services.plugin_catalog, "refresh_remote_entries", None)
        )
        dlg = PluginManagerDialog(
            self.plugin_host,
            plugins_dir=self._plugins_dir,
            plugin_dirs=self._plugin_dirs,
            disabled_plugins=self.controller.settings.disabled_plugins,
            enabled_plugins=getattr(
                self.controller.settings, "enabled_plugins", self._enabled_plugins_cache
            ),
            cli_disabled_plugins=getattr(self.plan, "disabled_plugins", ()),
            on_disabled_changed=self._store_plugin_toggle_state,
            on_toggle_state_changed=self._store_plugin_toggle_state,
            on_reload_plugins=self._reload_plugins_live,
            on_apply_verified_plugin=self.apply_verified_plugin_live,
            on_open_software_updates=lambda: self.open_update_dialog(auto_check=None),
            on_update_info_changed=lambda updates, ch=pm_channel: (
                self._sync_plugin_updates_from_dialog(updates, ch)
            ),
            on_refresh_catalog=(
                (
                    lambda ev, pre=pm_include_pre: self._refresh_catalog_entries_worker(
                        ev,
                        include_prereleases=pre,
                    )
                )
                if can_refresh_remote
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
            parent=self,
        )
        self._active_plugins_dialog = dlg
        try:
            dlg.exec()
        finally:
            self._active_plugins_dialog = None
            dlg.deleteLater()
