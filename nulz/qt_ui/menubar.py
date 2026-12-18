"""Top-level menubar builder and dynamic state synchronizer for the workbench window."""

from __future__ import annotations

import sys
import time
from typing import TYPE_CHECKING, Callable

from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import QMenu

from tools.can_dashboard import PRODUCT_NAME
from tools.can_dashboard.extensions import MenuContribution
from tools.can_dashboard.updater import versions_equal

if TYPE_CHECKING:
    from tools.can_dashboard.qt_ui.shell import DashboardMainWindow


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
        window._menu_actions[item.action_id or item.item_id] = action
    return added


def _clear_menu_tree(menu: QMenu) -> None:
    """Clear actions recursively while still attached to QMenuBar so macOS QCocoaMenu removes native items."""
    for act in list(menu.actions()):
        sub = act.menu()
        if sub is not None:
            _clear_menu_tree(sub)
        menu.removeAction(act)


def build_menubar(window: DashboardMainWindow) -> None:
    """Populate ``window.menuBar()`` with core and extension menus."""
    mb = window.menuBar()
    persistent_file = getattr(window, "_persistent_file_menu", None) if sys.platform == "darwin" else None
    persistent_file_actions: dict[str, QAction] = (
        dict(getattr(window, "_persistent_file_actions", {}))
        if persistent_file is not None
        else {}
    )
    old_menus: list[QMenu] = []
    for act in list(mb.actions()):
        menu = act.menu()
        if menu is not None and menu is persistent_file:
            continue
        if menu is not None:
            _clear_menu_tree(menu)
            old_menus.append(menu)
        mb.removeAction(act)
    for old_menu in old_menus:
        old_menu.setParent(None)
        old_menu.deleteLater()
    window._menu_actions.clear()
    window._extension_menus.clear()

    def _act(
        menu: QMenu,
        key: str,
        text: str,
        slot: Callable[[], None],
        *,
        shortcut: str | None = None,
        checkable: bool = False,
        menu_role: QAction.MenuRole | None = None,
    ) -> QAction:
        action = QAction(text, menu)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        if menu_role is not None:
            action.setMenuRole(menu_role)
        action.setCheckable(checkable)
        action.triggered.connect(lambda _checked=False: slot())
        menu.addAction(action)
        window._menu_actions[key] = action
        return action

    all_contribs = window.menu_registry.menus()
    _core_menu_ids = frozenset({"file", "ecu", "view", "tools"})
    top_contribs = [
        c
        for c in all_contribs
        if not c.parent_menu and c.menu_id.strip().lower() not in _core_menu_ids
    ]
    inline_core_contribs: dict[str, list[MenuContribution]] = {}
    nested_by_parent: dict[str, list[MenuContribution]] = {}
    for contrib in all_contribs:
        if contrib.parent_menu:
            nested_by_parent.setdefault(contrib.parent_menu.strip().lower(), []).append(contrib)
        elif contrib.menu_id.strip().lower() in _core_menu_ids:
            inline_core_contribs.setdefault(contrib.menu_id.strip().lower(), []).append(contrib)

    # File (kept persistent on macOS because Qt6 QCocoaMenuBar duplicates ApplicationSpecificRole
    # NSMenuItems in NSApp.mainMenu if their owning QMenu/QAction is torn down and recreated).
    if persistent_file is not None:
        file_menu = persistent_file
        for sub_act in list(getattr(window, "_persistent_file_ext_actions", ())):
            sub_menu = sub_act.menu()
            if sub_menu is not None:
                _clear_menu_tree(sub_menu)
            file_menu.removeAction(sub_act)
            if sub_menu is not None:
                sub_menu.setParent(None)
                sub_menu.deleteLater()
            else:
                sub_act.setParent(None)
                sub_act.deleteLater()
        window._persistent_file_ext_actions = []  # type: ignore[attr-defined]
        window._menu_actions.update(persistent_file_actions)
    else:
        file_menu = mb.addMenu("&File")
        _act(file_menu, "file.open", "Open Recording...", window.open_replay_file_dialog, shortcut="Ctrl+O")
        _act(file_menu, "file.save_recording", "Save Recording...", window.save_recording_as, shortcut="Ctrl+Alt+S")
        _act(file_menu, "file.export_loop", "Export Loop...", window.open_export_loop_dialog)
        _act(file_menu, "file.last_recording", "Last Recording", window.open_last_recording)
        file_menu.addSeparator()
        _act(file_menu, "file.save_session", "Save Session", window.save_current_session, shortcut="Ctrl+S")
        _act(file_menu, "file.save_session_as", "Save Session As...", window.save_session_as)
        _act(file_menu, "file.presets", "Manage Sessions...", window.open_presets_dialog)
        _act(file_menu, "file.export_session", "Export Session...", window.export_session_json)
        _act(file_menu, "file.import_session", "Import Session...", window.import_session_json)
        _act(
            file_menu,
            "file.restore_default",
            "Restore Default Session",
            lambda: window.restore_default_workspace(confirm=True),
        )
        if sys.platform == "darwin":
            # On macOS, About, Settings (Cmd+,), Check for Updates, and Quit live in the native app menu.
            _act(
                file_menu,
                "app.about",
                f"About {PRODUCT_NAME}",
                window.open_about_dialog,
                menu_role=QAction.MenuRole.AboutRole,
            )
            _act(
                file_menu,
                "app.settings",
                "Settings...",
                window.open_settings_dialog,
                shortcut="Ctrl+,",
                menu_role=QAction.MenuRole.PreferencesRole,
            )
            _act(
                file_menu,
                "app.check_updates",
                "Check for Updates...",
                window.open_update_dialog,
                menu_role=QAction.MenuRole.ApplicationSpecificRole,
            )
            _act(
                file_menu,
                "file.quit",
                "Quit",
                window.close,
                shortcut="Ctrl+Q",
                menu_role=QAction.MenuRole.QuitRole,
            )
            window._persistent_file_menu = file_menu  # type: ignore[attr-defined]
            window._persistent_file_actions = dict(window._menu_actions)  # type: ignore[attr-defined]
            window._persistent_file_ext_actions = []  # type: ignore[attr-defined]
        else:
            file_menu.addSeparator()
            _act(
                file_menu,
                "file.settings",
                "Settings...",
                window.open_settings_dialog,
                shortcut="Ctrl+,",
                menu_role=QAction.MenuRole.NoRole,
            )
            file_menu.addSeparator()
            _act(file_menu, "file.quit", "Quit", window.close, shortcut="Ctrl+Q")

    def _shared(menu: QMenu, key: str, action: QAction) -> QAction:
        menu.addAction(action)
        window._menu_actions[key] = action
        return action

    # ECU (Connection, Recording, Replay)
    ecu_menu = mb.addMenu("&ECU")
    _shared(ecu_menu, "conn.connect", window.act_connect)
    _shared(ecu_menu, "conn.stream", window.act_stream)
    adapter_menu = ecu_menu.addMenu("Adapter && Mode")
    _act(
        adapter_menu,
        "conn.iface.usbbus1",
        "Interface: PCAN_USBBUS1",
        lambda: window.set_interface_channel("PCAN_USBBUS1"),
        checkable=True,
    )
    _act(
        adapter_menu,
        "conn.iface.usbbus2",
        "Interface: PCAN_USBBUS2",
        lambda: window.set_interface_channel("PCAN_USBBUS2"),
        checkable=True,
    )
    adapter_menu.addSeparator()
    _act(adapter_menu, "conn.ack", "ACK \u00b7 Active Acknowledgement", window.toggle_ack, checkable=True)
    _act(adapter_menu, "conn.demo", "DEMO \u00b7 Deterministic Source", window.toggle_demo, checkable=True)
    _act(adapter_menu, "conn.auto", "AUTO \u00b7 ECU EEPROM Autostart", window.controller.toggle_autostart, checkable=True)
    ecu_menu.addSeparator()
    _shared(ecu_menu, "rec.toggle", window.act_record)
    _act(ecu_menu, "rec.csv", "Record CSV Log...", window.start_csv_recording_dialog)
    _shared(ecu_menu, "rec.mark", window.act_mark)
    _act(ecu_menu, "rec.trc", "Pair Raw CAN Trace (TRC)", window.toggle_record_trc, checkable=True)
    ecu_menu.addSeparator()
    replay_menu = ecu_menu.addMenu("Replay")
    _shared(replay_menu, "rec.replay", window.act_replay)
    _act(replay_menu, "rec.play", "Play Playback (Space)", window.controller.toggle_play)
    _act(replay_menu, "rec.loop", "Loop Region", window.controller.toggle_loop, checkable=True)
    _act(replay_menu, "rec.in", "Set IN Point (I)", window.controller.toggle_loop_in)
    _act(replay_menu, "rec.out", "Set OUT Point (O)", window.controller.toggle_loop_out)
    _act(ecu_menu, "rec.events", "Recorded Events...", window.open_events_dialog)

    # Top-level extension menu contributions (e.g. ROM menu).
    for contrib in top_contribs:
        mount_menu_contribution(window, contrib)

    # View
    view_menu = mb.addMenu("&View")
    _act(view_menu, "view.add_widget", "Add Widget...", lambda: window.open_widget_editor(None), shortcut="Alt+A")
    _act(view_menu, "view.new_tab", "New Tab...", window.new_tab, shortcut="Alt+T")
    view_menu.addSeparator()
    _act(view_menu, "ch.catalog", "Channel Catalog", window.toggle_channel_catalog, shortcut="Ctrl+K", checkable=True)
    panels_menu = view_menu.addMenu("Panels")
    for dock_id in window.dock_host.all_dock_ids():
        act = window.dock_host.toggle_view_action(dock_id)
        if act is not None:
            panels_menu.addAction(act)
    panels_menu.addSeparator()
    _act(
        panels_menu,
        "view.dock_hover_open",
        "Auto-Hide Open on Hover",
        window.toggle_dock_hover_open,
        checkable=True,
    )
    _act(panels_menu, "view.reset_docks", "Reset Panel Layout", window.reset_dock_layout)
    _act(view_menu, "ch.colors", "Channel Colors...", window.open_colors_dialog)
    view_menu.addSeparator()
    _act(view_menu, "view.theme", "Toggle Dark / Daylight Theme", window.toggle_theme)
    tb_style_menu = view_menu.addMenu("Toolbar Style")
    _act(tb_style_menu, "view.toolbar.icon_text", "Icons && Text", lambda: window.set_toolbar_button_style("icon_text"), checkable=True)
    _act(tb_style_menu, "view.toolbar.icon_only", "Icons Only", lambda: window.set_toolbar_button_style("icon_only"), checkable=True)
    tb_style_menu.addSeparator()
    tb_style_menu.addAction(window.top_bar.toggleViewAction())
    for plugin_tb in getattr(window, "_plugin_toolbars", {}).values():
        tb_style_menu.addAction(plugin_tb.toggleViewAction())
    units_menu = view_menu.addMenu("Display Units")
    _act(units_menu, "view.units.metric", "Metric (degC, km/h, kPa, g/s)", lambda: window.set_unit_system("metric"), checkable=True)
    _act(units_menu, "view.units.imperial", "Imperial (degF, mph, psi, lb/min)", lambda: window.set_unit_system("imperial"), checkable=True)
    _act(view_menu, "view.health", "Protocol Health Details", window.toggle_health_footer, checkable=True)
    _act(view_menu, "view.fps_overlay", "Show FPS Overlay", window.toggle_fps_overlay, checkable=True)

    # Tools
    tools_menu = mb.addMenu("&Tools")
    _act(tools_menu, "tools.dtc_manager", "DTC Manager...", window.open_dtc_manager_dialog)
    _act(tools_menu, "tools.ecu_tools", "ECU Tools && Learning Table View...", window.open_ecu_tools_dialog)
    _act(tools_menu, "ch.virtuals", "Virtual Parameters (fx)...", window.open_virtuals_dialog, shortcut="Alt+V")
    for contrib in inline_core_contribs.pop("tools", ()):
        _populate_contribution_menu(window, tools_menu, contrib)
    tools_contribs = nested_by_parent.pop("tools", [])
    if tools_contribs:
        tools_menu.addSeparator()
        for contrib in tools_contribs:
            mount_menu_contribution(window, contrib, parent=tools_menu)
    tools_menu.addSeparator()
    _act(tools_menu, "tools.flasher", "ECU Flasher...", window.open_flash_dialog)
    _act(tools_menu, "tools.plugins", "Plugins...", window.open_plugins_dialog)
    _act(tools_menu, "tools.protocol", "Protocol && Schema Info...", window.open_protocol_info_dialog)

    # Mount any inline or nested contributions targeting other known core menus.
    core_menus = {
        "file": file_menu,
        "ecu": ecu_menu,
        "view": view_menu,
        "tools": tools_menu,
    }
    for menu_key, contribs in inline_core_contribs.items():
        target = core_menus.get(menu_key)
        if target is not None:
            is_persistent_file = target is getattr(window, "_persistent_file_menu", None)
            for contrib in contribs:
                added = _populate_contribution_menu(window, target, contrib)
                if is_persistent_file and added:
                    window._persistent_file_ext_actions.extend(added)  # type: ignore[attr-defined]
    for parent_key, contribs in nested_by_parent.items():
        target = core_menus.get(parent_key)
        for contrib in contribs:
            mounted = mount_menu_contribution(window, contrib, parent=target)
            if target is getattr(window, "_persistent_file_menu", None) and mounted is not None:
                window._persistent_file_ext_actions.append(mounted.menuAction())  # type: ignore[attr-defined]

    # Help (Windows / Linux only; on macOS both About and Check for Updates live in the native app menu).
    if sys.platform != "darwin":
        help_menu = mb.addMenu("&Help")
        _act(
            help_menu,
            "app.check_updates",
            "Check for Updates...",
            window.open_update_dialog,
            menu_role=QAction.MenuRole.NoRole,
        )
        help_menu.addSeparator()
        _act(
            help_menu,
            "app.about",
            f"About {PRODUCT_NAME}",
            window.open_about_dialog,
            menu_role=QAction.MenuRole.AboutRole,
        )
    window._last_menu_sync_sig = None  # type: ignore[attr-defined]


def mount_menu_contribution(
    window: DashboardMainWindow,
    contrib: MenuContribution,
    *,
    parent: QMenu | None = None,
) -> QMenu:
    menu = parent.addMenu(contrib.title) if parent is not None else window.menuBar().addMenu(contrib.title)
    window._extension_menus.append(menu)
    _populate_contribution_menu(window, menu, contrib)
    return menu


def sync_menu_states(window: DashboardMainWindow, *, force: bool = False) -> None:
    """Update dynamic labels, enabled flags, and checkmarks across all menus."""
    in_replay = window.controller.player is not None
    recording = window.controller.recorder is not None
    connected = window.controller.source_is_active() and not in_replay
    streaming = window.controller.stream_command == "stop" and connected
    playing = bool(in_replay and window.controller.player.playing)
    loop_on = bool(in_replay and window.controller.player.loop)
    watch_label = window.controller.watch_metric("watch_status") or "OFF"
    last_rec = getattr(window, "_last_recording_path", None)
    now_mono = time.monotonic()
    cached_rec = getattr(window, "_last_rec_exists_cache", None)
    if (
        cached_rec is not None
        and cached_rec[0] == last_rec
        and (now_mono - cached_rec[2]) < 2.0
    ):
        last_rec_exists = cached_rec[1]
    else:
        last_rec_exists = bool(last_rec is not None and last_rec.exists())
        window._last_rec_exists_cache = (last_rec, last_rec_exists, now_mono)  # type: ignore[attr-defined]
    last_rec_key = str(last_rec) if last_rec_exists else ""
    autostart = bool(window.controller.model.telemetry_autostart_enabled)
    ch_vis = window.dock_host.is_dock_visible("channels")
    rom_plugin = getattr(window, "rom_plugin", None)
    rom_session = getattr(rom_plugin, "session", None)
    rom_sig = (
        id(rom_session) if rom_session is not None else 0,
        rom_session.revision if rom_session is not None else -1,
        getattr(rom_plugin, "_compare_view", ""),
        window.dock_host.is_dock_visible("rom_tree"),
    )
    avail_upd = getattr(window, "_available_update", None)
    cur_settings = window.controller.settings
    avail_ver = (
        avail_upd.latest.version
        if (
            avail_upd is not None
            and avail_upd.should_notify
            and avail_upd.latest is not None
            and avail_upd.channel == cur_settings.update_channel
            and not versions_equal(avail_upd.latest.version, cur_settings.skipped_version)
        )
        else ""
    )
    flashing = bool(getattr(window, "_flashing_active", False))
    sig = (
        in_replay,
        recording,
        connected,
        streaming,
        playing,
        loop_on,
        watch_label,
        last_rec_key,
        window._channel,
        window._ack,
        window._demo,
        autostart,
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
    if not force and getattr(window, "_last_menu_sync_sig", None) == sig:
        return
    window._last_menu_sync_sig = sig  # type: ignore[attr-defined]

    a = window._menu_actions

    def _set_en(key: str, val: bool) -> None:
        act = a.get(key)
        if act is not None and act.isEnabled() != val:
            act.setEnabled(val)

    def _set_chk(key: str, val: bool) -> None:
        act = a.get(key)
        if act is not None and act.isChecked() != val:
            act.setChecked(val)

    def _set_txt(key: str, val: str) -> None:
        act = a.get(key)
        if act is not None and act.text() != val:
            act.setText(val)

    has_last = bool(last_rec_key)
    _set_en("file.save_recording", in_replay or has_last)
    _set_en("file.last_recording", has_last and not flashing)
    _set_txt("file.last_recording", f"Last Recording ({last_rec.name})" if (has_last and last_rec) else "Last Recording")
    _set_en("file.export_loop", in_replay)
    _set_en("file.presets", True)

    _set_txt("conn.connect", "Disconnect" if connected else "Connect")
    _set_en("conn.connect", not in_replay and not flashing)
    _set_txt("conn.stream", "Stop Stream" if streaming else "Start Stream")
    _set_en("conn.stream", not in_replay and not flashing and connected and window._ack)
    _set_chk("conn.iface.usbbus1", window._channel == "PCAN_USBBUS1")
    _set_en("conn.iface.usbbus1", not in_replay and not flashing and not window._demo)
    _set_chk("conn.iface.usbbus2", window._channel == "PCAN_USBBUS2")
    _set_en("conn.iface.usbbus2", not in_replay and not flashing and not window._demo)
    _set_chk("conn.ack", window._ack)
    _set_en("conn.ack", not in_replay and not flashing and not window._demo)
    _set_chk("conn.demo", window._demo)
    _set_en("conn.demo", not flashing)
    _set_chk("conn.auto", autostart)
    _set_en("conn.auto", not flashing)

    _set_txt("rec.toggle", "Stop Recording" if recording else "Start Recording")
    _set_en("rec.toggle", not in_replay and not flashing and (recording or connected))
    _set_en("rec.csv", not in_replay and not flashing and not recording)
    _set_en("rec.mark", recording and not in_replay and not flashing)
    _set_en("rec.replay", not flashing)
    _set_en("file.open", not flashing)
    _set_en("file.settings", not flashing)
    _set_en("app.settings", not flashing)
    _set_en("app.check_updates", not flashing)
    _set_en("tools.flasher", not flashing)
    _set_en("tools.dtc_manager", not flashing)
    _set_en("tools.ecu_tools", not flashing)
    _set_en("tools.plugins", not flashing)
    _set_en("tools.protocol", not flashing)
    _set_en("rec.trc", not flashing)
    _set_chk("rec.trc", window.controller.settings.record_trc)
    _set_txt("rec.replay", "Switch to Live Mode" if in_replay else "Toggle Replay Bar")
    _set_chk("rec.replay", bool(in_replay or getattr(window, "_replay_bar_open", False)))
    _set_txt("rec.play", "Pause Playback (Space)" if playing else "Play Playback (Space)")
    _set_en("rec.play", in_replay)
    _set_en("rec.loop", in_replay)
    _set_chk("rec.loop", loop_on)
    _set_en("rec.in", in_replay)
    _set_en("rec.out", in_replay)

    _set_chk("ch.catalog", ch_vis)

    _set_chk("view.health", window.footer.expanded)
    _set_chk("view.fps_overlay", bool(window.controller.settings.show_fps_overlay))
    cur_units = window.controller.settings.unit_system
    _set_chk("view.units.metric", cur_units == "metric")
    _set_chk("view.units.imperial", cur_units == "imperial")
    cur_tb = window.controller.settings.toolbar_button_style
    _set_chk("view.toolbar.icon_text", cur_tb == "icon_text")
    _set_chk("view.toolbar.icon_only", cur_tb == "icon_only")
    _set_chk("view.dock_hover_open", bool(window.controller.settings.dock_hover_open))
    _set_txt(
        "app.check_updates",
        f"Update Available (v{avail_ver})..." if avail_ver else "Check for Updates...",
    )

    for listener in tuple(getattr(window, "_menu_state_listeners", ())):
        listener(a)

    # Lock plugin-contributed bus/agent actions while ECU flashing is active.
    for key in ("ch.dynpage", "agent.mcp_running", "agent.external", "agent.settings"):
        _set_en(key, not flashing)
