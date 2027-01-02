"""Top-level menubar builder and dynamic state synchronizer for the workbench window."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import QMenu

from nulz import DOCS_URL, GITHUB_URL, PRODUCT_NAME
from nulz.qt_ui._menubar_sync import sync_menu_states
from nulz.qt_ui.ui_ids import set_ui_id

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.extensions import MenuContribution
    from nulz.qt_ui.shell import DashboardMainWindow

_CORE_MENU_IDS = frozenset({"file", "ecu", "view", "tools", "help"})


def _populate_contribution_menu(
    window: DashboardMainWindow,
    menu: QMenu,
    contrib: MenuContribution,
) -> list[QAction]:
    added: list[QAction] = []
    for item in contrib.items:
        if item.separator_before:
            added.append(menu.addSeparator())
        action = QAction(item.label, menu)
        if item.shortcut:
            action.setShortcut(QKeySequence(item.shortcut))
        action.setCheckable(item.checkable)
        act_id = item.action_id or item.item_id
        action.setProperty("action_id", act_id)
        set_ui_id(action, f"menu.{act_id}")
        if item.handler is not None:
            action.triggered.connect(lambda _checked=False, fn=item.handler: fn())
        menu.addAction(action)
        added.append(action)
        window.menu_actions[act_id] = action
    return added


def _clear_menu_tree(menu: QMenu) -> None:
    """Clear actions recursively while attached to QMenuBar so macOS removes native items."""
    for act in list(menu.actions()):
        sub = act.menu()
        if isinstance(sub, QMenu):
            _clear_menu_tree(sub)
        menu.removeAction(act)


def _add_action(  # noqa: PLR0913
    window: DashboardMainWindow,
    menu: QMenu,
    key: str,
    text: str,
    slot: Callable[[], object],
    *,
    shortcut: str | None = None,
    checkable: bool = False,
    menu_role: QAction.MenuRole | None = None,
) -> QAction:
    action = QAction(text, menu)
    if shortcut is not None and shortcut != "":
        action.setShortcut(QKeySequence(shortcut))
    if menu_role is not None:
        action.setMenuRole(menu_role)
    action.setCheckable(checkable)
    set_ui_id(action, f"menu.{key}")
    action.triggered.connect(lambda _checked=False: slot())
    menu.addAction(action)
    window.menu_actions[key] = action
    return action


def _add_shared_action(
    window: DashboardMainWindow, menu: QMenu, key: str, action: QAction
) -> QAction:
    set_ui_id(action, f"menu.{key}")
    menu.addAction(action)
    window.menu_actions[key] = action
    return action


def _reset_menubar_keep_persistent_file(
    window: DashboardMainWindow,
) -> tuple[QMenu | None, dict[str, QAction]]:
    mb = window.menuBar()
    persistent_file = window.persistent_file_menu if sys.platform == "darwin" else None
    persistent_file_actions: dict[str, QAction] = (
        dict(window.persistent_file_actions) if persistent_file is not None else {}
    )
    old_menus: list[QMenu] = []
    for act in list(mb.actions()):
        menu = act.menu()
        if isinstance(menu, QMenu) and menu is persistent_file:
            continue
        if isinstance(menu, QMenu):
            _clear_menu_tree(menu)
            old_menus.append(menu)
        mb.removeAction(act)
    for old_menu in old_menus:
        old_menu.setParent(None)
        old_menu.deleteLater()
    window.menu_actions.clear()
    window.extension_menus.clear()
    return persistent_file, persistent_file_actions


def _build_file_menu(
    window: DashboardMainWindow,
    persistent_file: QMenu | None,
    persistent_file_actions: dict[str, QAction],
) -> QMenu:
    if persistent_file is not None:
        file_menu = persistent_file
        for sub_act in list(window.persistent_file_ext_actions):
            sub_menu = sub_act.menu()
            if isinstance(sub_menu, QMenu):
                _clear_menu_tree(sub_menu)
            file_menu.removeAction(sub_act)
            if isinstance(sub_menu, QMenu):
                sub_menu.setParent(None)
                sub_menu.deleteLater()
            else:
                sub_act.setParent(None)
                sub_act.deleteLater()
        window.persistent_file_ext_actions = []
        window.menu_actions.update(persistent_file_actions)
        return file_menu

    file_menu = window.menuBar().addMenu("&File")
    _add_action(
        window,
        file_menu,
        "file.open",
        "Open Recording...",
        window.open_replay_file_dialog,
        shortcut="Ctrl+O",
    )
    _add_action(
        window,
        file_menu,
        "file.save_recording",
        "Save Recording...",
        window.save_recording_as,
        shortcut="Ctrl+Alt+S",
    )
    _add_action(
        window,
        file_menu,
        "file.export_loop",
        "Export Loop...",
        window.open_export_loop_dialog,
    )
    _add_action(
        window,
        file_menu,
        "file.last_recording",
        "Last Recording",
        window.open_last_recording,
    )
    file_menu.addSeparator()
    save_session_act = _add_action(
        window,
        file_menu,
        "file.save_session",
        "Save Session",
        window.save_current_session,
        shortcut="Ctrl+S",
    )
    save_session_tip = (
        "Save workbench session layout & tabs (Ctrl+S). "
        "Does not save ROM .bin edits (use ROM -> Save ROM)."
    )
    save_session_act.setToolTip(save_session_tip)
    save_session_act.setStatusTip(save_session_tip)
    _add_action(
        window,
        file_menu,
        "file.save_session_as",
        "Save Session As...",
        window.save_session_as,
    )
    _add_action(
        window,
        file_menu,
        "file.presets",
        "Manage Sessions...",
        window.open_presets_dialog,
    )
    _add_action(
        window,
        file_menu,
        "file.export_session",
        "Export Session...",
        window.export_session_json,
    )
    _add_action(
        window,
        file_menu,
        "file.import_session",
        "Import Session...",
        window.import_session_json,
    )
    if sys.platform == "darwin":
        # On macOS, About, Settings (Cmd+,), Check for Updates, and Quit live in the app menu.
        _add_action(
            window,
            file_menu,
            "app.about",
            f"About {PRODUCT_NAME}",
            window.open_about_dialog,
            menu_role=QAction.MenuRole.AboutRole,
        )
        _add_action(
            window,
            file_menu,
            "app.settings",
            "Settings...",
            window.open_settings_dialog,
            shortcut="Ctrl+,",
            menu_role=QAction.MenuRole.PreferencesRole,
        )
        _add_action(
            window,
            file_menu,
            "app.check_updates",
            "Check for Updates...",
            window.open_update_dialog,
            menu_role=QAction.MenuRole.ApplicationSpecificRole,
        )
        _add_action(
            window,
            file_menu,
            "file.quit",
            "Quit",
            window.close,
            shortcut="Ctrl+Q",
            menu_role=QAction.MenuRole.QuitRole,
        )
        window.persistent_file_menu = file_menu
        window.persistent_file_actions = dict(window.menu_actions)
        window.persistent_file_ext_actions = []
    else:
        file_menu.addSeparator()
        _add_action(
            window,
            file_menu,
            "file.settings",
            "Settings...",
            window.open_settings_dialog,
            shortcut="Ctrl+,",
            menu_role=QAction.MenuRole.NoRole,
        )
        file_menu.addSeparator()
        _add_action(window, file_menu, "file.quit", "Quit", window.close, shortcut="Ctrl+Q")
    return file_menu


def _build_ecu_menu(window: DashboardMainWindow) -> QMenu:
    ecu_menu = window.menuBar().addMenu("&ECU")
    _add_shared_action(window, ecu_menu, "conn.connect", window.act_connect)
    diag_poll_menu = ecu_menu.addMenu("Diagnostic Polling")
    window._diag_polling_menu = diag_poll_menu  # noqa: SLF001
    diag_poll_menu.aboutToShow.connect(window._rebuild_diag_polling_menu)  # noqa: SLF001
    window._rebuild_diag_polling_menu()  # noqa: SLF001
    _add_action(
        window,
        ecu_menu,
        "conn.poll_params",
        "Select Poll Parameters...",
        window.open_protocol_parameters_dialog,
    )
    adapter_menu = ecu_menu.addMenu("Adapter && Mode")
    _add_action(
        window,
        adapter_menu,
        "conn.settings",
        "Connection Settings...",
        lambda: window.open_settings_dialog(section="connection"),
    )
    adapter_menu.addSeparator()
    _add_action(
        window,
        adapter_menu,
        "conn.ack",
        "Passive CAN Mode (Listen-Only)",
        window.toggle_ack,
        checkable=True,
    )
    _add_action(
        window,
        adapter_menu,
        "conn.demo",
        "DEMO \u00b7 Synthetic Source",
        window.toggle_demo,
        checkable=True,
    )
    demo_src_menu = adapter_menu.addMenu("Demo Source")
    demo_choices = (
        window.controller.available_demo_sources()
        if hasattr(window.controller, "available_demo_sources")
        else (("auto", "Auto (Universal Semantic Demo)", "snapshots"),)
    )
    for sid, label, _mode in demo_choices:
        _add_action(
            window,
            demo_src_menu,
            f"conn.demo_source.{sid}",
            label,
            lambda s=sid: window.select_demo_source(s),
            checkable=True,
        )
    ecu_menu.addSeparator()
    _add_shared_action(window, ecu_menu, "rec.toggle", window.act_record)
    _add_action(
        window,
        ecu_menu,
        "rec.csv",
        "Record CSV Log...",
        window.start_csv_recording_dialog,
    )
    _add_shared_action(window, ecu_menu, "rec.mark", window.act_mark)
    _add_action(
        window,
        ecu_menu,
        "rec.trc",
        "Pair Raw CAN Trace (TRC)",
        window.toggle_record_trc,
        checkable=True,
    )
    ecu_menu.addSeparator()
    replay_menu = ecu_menu.addMenu("Replay")
    _add_shared_action(window, replay_menu, "rec.replay", window.act_replay)
    _add_action(
        window,
        replay_menu,
        "rec.play",
        "Play Playback (Space)",
        window.controller.toggle_play,
    )
    _add_action(
        window,
        replay_menu,
        "rec.loop",
        "Loop Region",
        window.controller.toggle_loop,
        checkable=True,
    )
    _add_action(
        window,
        replay_menu,
        "rec.in",
        "Set IN Point (I)",
        window.controller.toggle_loop_in,
    )
    _add_action(
        window,
        replay_menu,
        "rec.out",
        "Set OUT Point (O)",
        window.controller.toggle_loop_out,
    )
    _add_action(window, ecu_menu, "rec.events", "Recorded Events...", window.open_events_dialog)
    return ecu_menu


def _build_view_menu(window: DashboardMainWindow) -> QMenu:
    view_menu = window.menuBar().addMenu("&View")
    _add_action(
        window,
        view_menu,
        "view.add_widget",
        "Add Widget...",
        lambda: window.open_widget_editor(None),
        shortcut="Alt+A",
    )
    _add_action(window, view_menu, "view.new_tab", "New Tab...", window.new_tab, shortcut="Ctrl+T")
    view_menu.addSeparator()
    _add_action(
        window,
        view_menu,
        "ch.catalog",
        "Channel Catalog",
        window.toggle_channel_catalog,
        shortcut="Ctrl+K",
        checkable=True,
    )
    panels_menu = view_menu.addMenu("Panels")
    for dock_id in window.dock_host.all_dock_ids():
        act = window.dock_host.toggle_view_action(dock_id)
        if act is not None:
            set_ui_id(act, f"menu.panel.{dock_id}")
            panels_menu.addAction(act)
    panels_menu.addSeparator()
    _add_action(
        window,
        panels_menu,
        "view.dock_hover_open",
        "Auto-Hide Open on Hover",
        window.toggle_dock_hover_open,
        checkable=True,
    )
    _add_action(
        window, panels_menu, "view.reset_docks", "Reset Panel Layout", window.reset_dock_layout
    )
    _add_action(window, view_menu, "ch.colors", "Channel Colors...", window.open_colors_dialog)
    view_menu.addSeparator()
    _add_action(
        window, view_menu, "view.theme", "Toggle Dark / Daylight Theme", window.toggle_theme
    )
    tb_style_menu = view_menu.addMenu("Toolbar Style")
    _add_action(
        window,
        tb_style_menu,
        "view.toolbar.icon_text",
        "Icons && Text",
        lambda: window.set_toolbar_button_style("icon_text"),
        checkable=True,
    )
    _add_action(
        window,
        tb_style_menu,
        "view.toolbar.icon_only",
        "Icons Only",
        lambda: window.set_toolbar_button_style("icon_only"),
        checkable=True,
    )
    tb_style_menu.addSeparator()
    tb_style_menu.addAction(window.top_bar.toggleViewAction())
    for plugin_tb in window.plugin_toolbars.values():
        tb_style_menu.addAction(plugin_tb.toggleViewAction())
    units_menu = view_menu.addMenu("Display Units")
    _add_action(
        window,
        units_menu,
        "view.units.metric",
        "Metric (degC, km/h, kPa, g/s)",
        lambda: window.set_unit_system("metric"),
        checkable=True,
    )
    _add_action(
        window,
        units_menu,
        "view.units.imperial",
        "Imperial (degF, mph, psi, lb/min)",
        lambda: window.set_unit_system("imperial"),
        checkable=True,
    )
    _add_action(
        window,
        view_menu,
        "view.health",
        "Protocol Health Details",
        window.toggle_health_footer,
        checkable=True,
    )
    _add_action(
        window,
        view_menu,
        "view.fps_overlay",
        "Show FPS Overlay",
        window.toggle_fps_overlay,
        checkable=True,
    )
    return view_menu


def _build_tools_menu(
    window: DashboardMainWindow,
    inline_tools: list[MenuContribution],
    nested_tools: list[MenuContribution],
) -> QMenu:
    tools_menu = window.menuBar().addMenu("&Tools")
    _add_action(
        window, tools_menu, "tools.dtc_manager", "DTC Manager...", window.open_dtc_manager_dialog
    )
    _add_action(
        window,
        tools_menu,
        "tools.ecu_tools",
        "ECU Tools && Learning Table View...",
        window.open_ecu_tools_dialog,
    )
    _add_action(
        window,
        tools_menu,
        "tools.service_functions",
        "Service Functions...",
        window.open_service_functions_dialog,
    )
    _add_action(
        window,
        tools_menu,
        "tools.dynamic_watch",
        "Dynamic Watch...",
        window.open_dynamic_watch_dialog,
    )
    _add_action(
        window,
        tools_menu,
        "ch.virtuals",
        "Virtual Parameters (fx)...",
        window.open_virtuals_dialog,
        shortcut="Alt+Shift+V",
    )
    _add_action(
        window,
        tools_menu,
        "tools.load_logger_xml",
        "Load RomRaider logger.xml...",
        window.open_load_logger_xml_dialog,
    )
    for contrib in inline_tools:
        _populate_contribution_menu(window, tools_menu, contrib)
    if nested_tools:
        tools_menu.addSeparator()
        for contrib in nested_tools:
            mount_menu_contribution(window, contrib, parent=tools_menu)
    tools_menu.addSeparator()
    _add_action(window, tools_menu, "tools.flasher", "ECU Flasher...", window.open_flash_dialog)
    _add_action(window, tools_menu, "tools.plugins", "Plugins...", window.open_plugins_dialog)
    _add_action(
        window,
        tools_menu,
        "tools.protocol",
        "Protocol && Schema Info...",
        window.open_protocol_info_dialog,
    )
    return tools_menu


def _build_help_menu(
    window: DashboardMainWindow,
    inline_help: list[MenuContribution],
    nested_help: list[MenuContribution],
) -> QMenu:
    help_menu = window.menuBar().addMenu("&Help")
    _add_action(
        window,
        help_menu,
        "help.docs",
        "Documentation",
        lambda: window.open_external_url(DOCS_URL),
        menu_role=QAction.MenuRole.NoRole,
    )
    _add_action(
        window,
        help_menu,
        "help.github",
        "GitHub Repository",
        lambda: window.open_external_url(GITHUB_URL),
        menu_role=QAction.MenuRole.NoRole,
    )
    help_menu.addSeparator()
    _add_action(
        window,
        help_menu,
        "help.donate",
        "Donate",
        window.open_support_url,
        menu_role=QAction.MenuRole.NoRole,
    )
    if inline_help:
        help_menu.addSeparator()
        for contrib in inline_help:
            _populate_contribution_menu(window, help_menu, contrib)
    if nested_help:
        help_menu.addSeparator()
        for contrib in nested_help:
            mount_menu_contribution(window, contrib, parent=help_menu)
    if sys.platform != "darwin":
        help_menu.addSeparator()
        _add_action(
            window,
            help_menu,
            "app.check_updates",
            "Check for Updates...",
            window.open_update_dialog,
            menu_role=QAction.MenuRole.NoRole,
        )
        help_menu.addSeparator()
        _add_action(
            window,
            help_menu,
            "app.about",
            f"About {PRODUCT_NAME}",
            window.open_about_dialog,
            menu_role=QAction.MenuRole.AboutRole,
        )
    return help_menu


def _mount_extra_core_contributions(
    window: DashboardMainWindow,
    core_menus: dict[str, QMenu],
    inline_core_contribs: dict[str, list[MenuContribution]],
    nested_by_parent: dict[str, list[MenuContribution]],
) -> None:
    for menu_key, contribs in inline_core_contribs.items():
        target = core_menus.get(menu_key)
        if target is None:
            continue
        is_persistent_file = target is window.persistent_file_menu
        for contrib in contribs:
            added = _populate_contribution_menu(window, target, contrib)
            if is_persistent_file and added:
                window.persistent_file_ext_actions.extend(added)
    for parent_key, contribs in nested_by_parent.items():
        target = core_menus.get(parent_key)
        for contrib in contribs:
            mounted = mount_menu_contribution(window, contrib, parent=target)
            if target is window.persistent_file_menu:
                window.persistent_file_ext_actions.append(mounted.menuAction())


def build_menubar(window: DashboardMainWindow) -> None:
    """Populate ``window.menuBar()`` with core and extension menus."""
    persistent_file, persistent_file_actions = _reset_menubar_keep_persistent_file(window)

    all_contribs = window.menu_registry.menus()
    top_contribs = [
        c
        for c in all_contribs
        if (c.parent_menu is None or c.parent_menu == "")
        and c.menu_id.strip().lower() not in _CORE_MENU_IDS
    ]
    inline_core_contribs: dict[str, list[MenuContribution]] = {}
    nested_by_parent: dict[str, list[MenuContribution]] = {}
    for contrib in all_contribs:
        if contrib.parent_menu is not None and contrib.parent_menu != "":
            nested_by_parent.setdefault(contrib.parent_menu.strip().lower(), []).append(contrib)
        elif contrib.menu_id.strip().lower() in _CORE_MENU_IDS:
            inline_core_contribs.setdefault(contrib.menu_id.strip().lower(), []).append(contrib)

    file_menu = _build_file_menu(window, persistent_file, persistent_file_actions)
    ecu_menu = _build_ecu_menu(window)
    for contrib in top_contribs:
        mount_menu_contribution(window, contrib)
    view_menu = _build_view_menu(window)
    tools_menu = _build_tools_menu(
        window,
        inline_core_contribs.pop("tools", []),
        nested_by_parent.pop("tools", []),
    )
    inline_help = inline_core_contribs.pop("help", [])
    nested_help = nested_by_parent.pop("help", [])
    _mount_extra_core_contributions(
        window,
        {"file": file_menu, "ecu": ecu_menu, "view": view_menu, "tools": tools_menu},
        inline_core_contribs,
        nested_by_parent,
    )

    _build_help_menu(window, inline_help, nested_help)
    window.last_menu_sync_sig = None


def mount_menu_contribution(
    window: DashboardMainWindow,
    contrib: MenuContribution,
    *,
    parent: QMenu | None = None,
) -> QMenu:
    menu = (
        parent.addMenu(contrib.title)
        if parent is not None
        else window.menuBar().addMenu(contrib.title)
    )
    window.extension_menus.append(menu)
    _populate_contribution_menu(window, menu, contrib)
    return menu


__all__ = ["build_menubar", "mount_menu_contribution", "sync_menu_states"]
