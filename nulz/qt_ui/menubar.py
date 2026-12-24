"""Top-level menubar builder and dynamic state synchronizer for the workbench window."""

from __future__ import annotations

import sys
import time
from typing import TYPE_CHECKING

from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import QMenu

from nulz import PRODUCT_NAME
from nulz.updater import versions_equal

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.extensions import MenuContribution
    from nulz.qt_ui.shell import DashboardMainWindow

_CORE_MENU_IDS = frozenset({"file", "ecu", "view", "tools"})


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
        action.setProperty("action_id", item.action_id or item.item_id)
        if item.handler is not None:
            action.triggered.connect(lambda _checked=False, fn=item.handler: fn())
        menu.addAction(action)
        added.append(action)
        window.menu_actions[item.action_id or item.item_id] = action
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
    action.triggered.connect(lambda _checked=False: slot())
    menu.addAction(action)
    window.menu_actions[key] = action
    return action


def _add_shared_action(
    window: DashboardMainWindow, menu: QMenu, key: str, action: QAction
) -> QAction:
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
    _add_action(
        window,
        file_menu,
        "file.save_session",
        "Save Session",
        window.save_current_session,
        shortcut="Ctrl+S",
    )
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
    _add_action(
        window,
        file_menu,
        "file.restore_default",
        "Restore Default Session",
        lambda: window.restore_default_workspace(confirm=True),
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
        "DEMO \u00b7 Deterministic Source",
        window.toggle_demo,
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
    _add_action(window, view_menu, "view.new_tab", "New Tab...", window.new_tab, shortcut="Alt+T")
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
        "ch.virtuals",
        "Virtual Parameters (fx)...",
        window.open_virtuals_dialog,
        shortcut="Alt+V",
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
    _mount_extra_core_contributions(
        window,
        {"file": file_menu, "ecu": ecu_menu, "view": view_menu, "tools": tools_menu},
        inline_core_contribs,
        nested_by_parent,
    )

    if sys.platform != "darwin":
        help_menu = window.menuBar().addMenu("&Help")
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


def _cached_last_rec_exists(window: DashboardMainWindow) -> tuple[bool, str]:
    last_rec = window.last_recording_path
    now_mono = time.monotonic()
    cached_rec = window.last_rec_exists_cache
    if cached_rec is not None and cached_rec[0] == last_rec and (now_mono - cached_rec[2]) < 2.0:
        exists = cached_rec[1]
    else:
        exists = bool(last_rec is not None and last_rec.exists())
        window.last_rec_exists_cache = (last_rec, exists, now_mono)
    return exists, (str(last_rec) if exists else "")


def _available_update_version(window: DashboardMainWindow) -> str:
    avail_upd = window.available_update
    cur_settings = window.controller.settings
    if (
        avail_upd is not None
        and avail_upd.should_notify
        and avail_upd.latest is not None
        and avail_upd.channel == cur_settings.update_channel
        and not versions_equal(avail_upd.latest.version, cur_settings.skipped_version)
    ):
        return avail_upd.latest.version
    return ""


def _set_action_enabled(actions: dict[str, QAction], key: str, *, val: bool) -> None:
    act = actions.get(key)
    if act is not None and act.isEnabled() != val:
        act.setEnabled(val)


def _set_action_checked(actions: dict[str, QAction], key: str, *, val: bool) -> None:
    act = actions.get(key)
    if act is not None and act.isChecked() != val:
        act.setChecked(val)


def _set_action_text(actions: dict[str, QAction], key: str, val: str) -> None:
    act = actions.get(key)
    if act is not None and act.text() != val:
        act.setText(val)


def _apply_menu_action_states(  # noqa: PLR0913
    window: DashboardMainWindow,
    *,
    in_replay: bool,
    recording: bool,
    connected: bool,
    playing: bool,
    loop_on: bool,
    has_last: bool,
    ch_vis: bool,
    avail_ver: str,
    flashing: bool,
) -> None:
    actions = window.menu_actions
    last_rec = window.last_recording_path
    _set_action_enabled(actions, "file.save_recording", val=in_replay or has_last)
    _set_action_enabled(actions, "file.last_recording", val=has_last and not flashing)
    _set_action_text(
        actions,
        "file.last_recording",
        f"Last Recording ({last_rec.name})"
        if (has_last and last_rec is not None)
        else "Last Recording",
    )
    _set_action_enabled(actions, "file.export_loop", val=in_replay)
    _set_action_enabled(actions, "file.presets", val=True)

    _set_action_text(actions, "conn.connect", "Disconnect" if connected else "Connect")
    _set_action_enabled(actions, "conn.connect", val=not in_replay and not flashing)
    _set_action_enabled(actions, "conn.settings", val=not flashing)
    live_can = window.live_can_mode_selected
    hw_listen_only = window.hardware_listen_only_supported
    ack_act = actions.get("conn.ack")
    if ack_act is not None and ack_act.isVisible() != live_can:
        ack_act.setVisible(live_can)
    _set_action_text(
        actions,
        "conn.ack",
        (
            "Passive CAN Mode (Listen-Only)"
            if hw_listen_only
            else "Passive CAN Mode (TX Disabled \u00b7 Adapter ACKs)"
        ),
    )
    _set_action_checked(actions, "conn.ack", val=not window.ack_enabled)
    _set_action_enabled(
        actions,
        "conn.ack",
        val=live_can and not in_replay and not flashing and not window.demo_enabled,
    )
    _set_action_checked(actions, "conn.demo", val=window.demo_enabled)
    _set_action_enabled(actions, "conn.demo", val=not flashing)

    _set_action_text(actions, "rec.toggle", "Stop Recording" if recording else "Start Recording")
    _set_action_enabled(
        actions, "rec.toggle", val=not in_replay and not flashing and (recording or connected)
    )
    _set_action_enabled(actions, "rec.csv", val=not in_replay and not flashing and not recording)
    _set_action_enabled(actions, "rec.mark", val=recording and not in_replay and not flashing)
    for key in (
        "rec.replay",
        "file.open",
        "file.settings",
        "app.settings",
        "app.check_updates",
        "tools.flasher",
        "tools.dtc_manager",
        "tools.ecu_tools",
        "tools.plugins",
        "tools.protocol",
        "rec.trc",
    ):
        _set_action_enabled(actions, key, val=not flashing)
    _set_action_checked(actions, "rec.trc", val=window.controller.settings.record_trc)
    _set_action_text(
        actions, "rec.replay", "Switch to Live Mode" if in_replay else "Toggle Replay Bar"
    )
    _set_action_checked(actions, "rec.replay", val=bool(in_replay or window.replay_bar_open))
    _set_action_text(
        actions, "rec.play", "Pause Playback (Space)" if playing else "Play Playback (Space)"
    )
    for key in ("rec.play", "rec.loop", "rec.in", "rec.out"):
        _set_action_enabled(actions, key, val=in_replay)
    _set_action_checked(actions, "rec.loop", val=loop_on)

    _set_action_checked(actions, "ch.catalog", val=ch_vis)
    _set_action_checked(actions, "view.health", val=window.footer.expanded)
    _set_action_checked(
        actions, "view.fps_overlay", val=bool(window.controller.settings.show_fps_overlay)
    )
    cur_units = window.controller.settings.unit_system
    _set_action_checked(actions, "view.units.metric", val=cur_units == "metric")
    _set_action_checked(actions, "view.units.imperial", val=cur_units == "imperial")
    cur_tb = window.controller.settings.toolbar_button_style
    _set_action_checked(actions, "view.toolbar.icon_text", val=cur_tb == "icon_text")
    _set_action_checked(actions, "view.toolbar.icon_only", val=cur_tb == "icon_only")
    _set_action_checked(
        actions, "view.dock_hover_open", val=bool(window.controller.settings.dock_hover_open)
    )
    _set_action_text(
        actions,
        "app.check_updates",
        f"Update Available (v{avail_ver})..." if avail_ver else "Check for Updates...",
    )

    for listener in window.menu_state_listeners:
        listener(actions)

    for key in ("agent.mcp_running", "agent.external", "agent.settings"):
        _set_action_enabled(actions, key, val=not flashing)


def sync_menu_states(window: DashboardMainWindow, *, force: bool = False) -> None:
    """Update dynamic labels, enabled flags, and checkmarks across all menus."""
    player = window.controller.player
    in_replay = player is not None
    recording = window.controller.recorder is not None
    connected = window.controller.source_is_active() and not in_replay
    playing = bool(player is not None and player.playing)
    loop_on = bool(player is not None and player.loop)
    has_last, last_rec_key = _cached_last_rec_exists(window)
    ch_vis = window.dock_host.is_dock_visible("channels")
    rom_session = window.rom_plugin.session if window.rom_plugin is not None else None
    rom_sig = (
        id(rom_session) if rom_session is not None else 0,
        rom_session.revision if rom_session is not None else -1,
        getattr(window.rom_plugin, "_compare_view", ""),
        window.dock_host.is_dock_visible("rom_tree"),
    )
    avail_ver = _available_update_version(window)
    flashing = window.flashing_active
    sig: tuple[object, ...] = (
        in_replay,
        recording,
        connected,
        playing,
        loop_on,
        last_rec_key,
        window.channel_name,
        window.ack_enabled,
        window.live_can_mode_selected,
        window.hardware_listen_only_supported,
        window.demo_enabled,
        bool(window.controller.settings.record_trc),
        ch_vis,
        window.footer.expanded,
        bool(window.controller.settings.show_fps_overlay),
        window.controller.settings.unit_system,
        window.controller.settings.toolbar_button_style,
        bool(window.controller.settings.dock_hover_open),
        rom_sig,
        avail_ver,
        flashing,
    )
    if not force and window.last_menu_sync_sig == sig:
        return
    window.last_menu_sync_sig = sig
    _apply_menu_action_states(
        window,
        in_replay=in_replay,
        recording=recording,
        connected=connected,
        playing=playing,
        loop_on=loop_on,
        has_last=has_last,
        ch_vis=ch_vis,
        avail_ver=avail_ver,
        flashing=flashing,
    )
