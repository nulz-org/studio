"""Top-level menubar builder and dynamic state synchronizer for the workbench window."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import QMenu

from tools.can_dashboard.extensions import MenuContribution

if TYPE_CHECKING:
    from tools.can_dashboard.qt_ui.shell import DashboardMainWindow


def build_menubar(window: DashboardMainWindow) -> None:
    """Populate ``window.menuBar()`` with core and extension menus."""
    mb = window.menuBar()
    mb.clear()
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
        action = QAction(text, window)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        if menu_role is not None:
            action.setMenuRole(menu_role)
        action.setCheckable(checkable)
        action.triggered.connect(lambda _checked=False: slot())
        menu.addAction(action)
        window._menu_actions[key] = action
        return action

    # File
    file_menu = mb.addMenu("&File")
    _act(file_menu, "file.open", "Open Recording...", window.open_replay_file_dialog, shortcut="Ctrl+O")
    _act(file_menu, "file.save_recording", "Save Recording...", window.save_recording_as, shortcut="Ctrl+S")
    _act(file_menu, "file.export_loop", "Export Loop...", window.open_export_loop_dialog)
    _act(file_menu, "file.last_recording", "Last Recording", window.open_last_recording)
    _act(file_menu, "file.demo_recording", "Demo Recording", window.open_demo_recording)
    file_menu.addSeparator()
    _act(file_menu, "file.save_preset", "Save Session Preset...", window.save_session_preset)
    _act(file_menu, "file.presets", "Load Session Preset...", window.open_presets_dialog)
    _act(file_menu, "file.export_session", "Export Session...", window.export_session_json)
    _act(file_menu, "file.import_session", "Import Session...", window.import_session_json)
    _act(
        file_menu,
        "file.restore_default",
        "Restore Default Session",
        lambda: window.restore_default_workspace(confirm=True),
    )
    file_menu.addSeparator()
    # Keep "Settings..." visible inside File on macOS AND also provide the native app-menu Settings entry.
    _act(
        file_menu,
        "file.settings",
        "Settings...",
        window.open_settings_dialog,
        shortcut="Ctrl+,",
        menu_role=QAction.MenuRole.NoRole,
    )
    _act(
        file_menu,
        "app.settings",
        "Settings...",
        window.open_settings_dialog,
        menu_role=QAction.MenuRole.PreferencesRole,
    )
    file_menu.addSeparator()
    _act(file_menu, "file.quit", "Quit", window.close, shortcut="Ctrl+Q")

    # Connection
    conn_menu = mb.addMenu("&Connection")
    _act(conn_menu, "conn.connect", "Connect", window.toggle_connect, shortcut="F5")
    _act(conn_menu, "conn.stream", "Start Stream", window.toggle_stream, shortcut="F6")
    conn_menu.addSeparator()
    _act(
        conn_menu,
        "conn.iface.usbbus1",
        "Interface: PCAN_USBBUS1",
        lambda: window.set_interface_channel("PCAN_USBBUS1"),
        checkable=True,
    )
    _act(
        conn_menu,
        "conn.iface.usbbus2",
        "Interface: PCAN_USBBUS2",
        lambda: window.set_interface_channel("PCAN_USBBUS2"),
        checkable=True,
    )
    conn_menu.addSeparator()
    _act(conn_menu, "conn.ack", "ACK \u00b7 Active Acknowledgement", window.toggle_ack, checkable=True)
    _act(conn_menu, "conn.demo", "DEMO \u00b7 Deterministic Source", window.toggle_demo, checkable=True)
    _act(conn_menu, "conn.auto", "AUTO \u00b7 ECU EEPROM Autostart", window.controller.toggle_autostart, checkable=True)

    # Recording
    rec_menu = mb.addMenu("&Recording")
    _act(rec_menu, "rec.toggle", "Start Recording", window.toggle_record, shortcut="F9")
    _act(rec_menu, "rec.mark", "Set Manual Marker (M)", window.mark_now)
    _act(rec_menu, "rec.trc", "Pair Raw CAN Trace (TRC)", window.toggle_record_trc, checkable=True)
    rec_menu.addSeparator()
    _act(rec_menu, "rec.replay", "Switch to Replay Mode", window.toggle_replay_mode, shortcut="Alt+R")
    _act(rec_menu, "rec.play", "Play Playback (Space)", window.controller.toggle_play)
    _act(rec_menu, "rec.loop", "Loop Region", window.controller.toggle_loop, checkable=True)
    _act(rec_menu, "rec.in", "Set IN Point (I)", window.controller.toggle_loop_in)
    _act(rec_menu, "rec.out", "Set OUT Point (O)", window.controller.toggle_loop_out)
    rec_menu.addSeparator()
    _act(rec_menu, "rec.events", "Recorded Events...", window.open_events_dialog)

    # Channels
    ch_menu = mb.addMenu("C&hannels")
    _act(ch_menu, "ch.catalog", "Channel Catalog", window.toggle_channel_catalog, shortcut="Ctrl+K", checkable=True)
    _act(ch_menu, "ch.virtuals", "Virtual Parameters (fx)...", window.open_virtuals_dialog, shortcut="Alt+V")
    _act(ch_menu, "ch.dynpage", "ECU Dynamic Page...", window.open_dynamic_page_dialog, shortcut="Alt+P")
    ch_menu.addSeparator()
    _act(ch_menu, "ch.colors", "Channel Colors...", window.open_colors_dialog)

    # Extension menu contributions (e.g. ROM menu).
    for contrib in window.menu_registry.menus():
        mount_menu_contribution(window, contrib)

    # View
    view_menu = mb.addMenu("&View")
    _act(view_menu, "view.add_widget", "Add Widget...", lambda: window.open_widget_editor(None), shortcut="Alt+A")
    _act(view_menu, "view.new_tab", "New Tab...", window.new_tab, shortcut="Alt+T")
    view_menu.addSeparator()
    _act(view_menu, "view.theme", "Toggle Dark / Daylight Theme", window.toggle_theme)
    _act(view_menu, "view.health", "Protocol Health Details", window.toggle_health_footer, checkable=True)
    _act(view_menu, "view.fps_overlay", "Show FPS Overlay", window.toggle_fps_overlay, checkable=True)

    # Tools
    tools_menu = mb.addMenu("&Tools")
    _act(tools_menu, "tools.feed", "RomRaider Live Feed...", window.open_live_feed_dialog, checkable=True)
    _act(tools_menu, "tools.events", "Recorded Events...", window.open_events_dialog)
    tools_menu.addSeparator()
    _act(tools_menu, "tools.protocol", "Protocol & Schema Info...", window.open_protocol_info_dialog)


def mount_menu_contribution(window: DashboardMainWindow, contrib: MenuContribution) -> None:
    menu = window.menuBar().addMenu(contrib.title)
    window._extension_menus.append(menu)
    for item in contrib.items:
        if item.separator_before:
            menu.addSeparator()
        action = QAction(item.label, window)
        if item.shortcut:
            action.setShortcut(QKeySequence(item.shortcut))
        action.setCheckable(item.checkable)
        action.setProperty("action_id", item.action_id or item.item_id)
        if item.handler is not None:
            action.triggered.connect(lambda _checked=False, fn=item.handler: fn())
        menu.addAction(action)
        window._menu_actions[item.action_id or item.item_id] = action


def sync_menu_states(window: DashboardMainWindow) -> None:
    """Update dynamic labels, enabled flags, and checkmarks across all menus."""
    in_replay = window.controller.player is not None
    recording = window.controller.recorder is not None
    connected = window.controller.source_is_active() and not in_replay
    streaming = window.controller.stream_command == "stop" and connected
    playing = bool(in_replay and window.controller.player.playing)
    page_label = window.controller.model.page_configuration_label or "DEFAULT"
    feed_on = bool(window.controller.feed_settings.enabled)
    last_rec = getattr(window, "_last_recording_path", None)

    a = window._menu_actions

    if "file.save_recording" in a:
        has_saveable = in_replay or (last_rec is not None and last_rec.exists())
        a["file.save_recording"].setEnabled(has_saveable)
    if "file.last_recording" in a:
        has_last = last_rec is not None and last_rec.exists()
        a["file.last_recording"].setEnabled(has_last)
        a["file.last_recording"].setText(
            f"Last Recording ({last_rec.name})" if has_last else "Last Recording"
        )
    if "file.export_loop" in a:
        a["file.export_loop"].setEnabled(in_replay)
    if "file.presets" in a:
        a["file.presets"].setEnabled(True)

    if "conn.connect" in a:
        a["conn.connect"].setText("Disconnect" if connected else "Connect")
        a["conn.connect"].setEnabled(not in_replay)
    if "conn.stream" in a:
        a["conn.stream"].setText("Stop Stream" if streaming else "Start Stream")
        a["conn.stream"].setEnabled(not in_replay and connected and window._ack)
    if "conn.iface.usbbus1" in a:
        a["conn.iface.usbbus1"].setChecked(window._channel == "PCAN_USBBUS1")
        a["conn.iface.usbbus1"].setEnabled(not in_replay and not window._demo)
    if "conn.iface.usbbus2" in a:
        a["conn.iface.usbbus2"].setChecked(window._channel == "PCAN_USBBUS2")
        a["conn.iface.usbbus2"].setEnabled(not in_replay and not window._demo)
    if "conn.ack" in a:
        a["conn.ack"].setChecked(window._ack)
        a["conn.ack"].setEnabled(not in_replay and not window._demo)
    if "conn.demo" in a:
        a["conn.demo"].setChecked(window._demo)
    if "conn.auto" in a:
        a["conn.auto"].setChecked(bool(window.controller.model.telemetry_autostart_enabled))

    if "rec.toggle" in a:
        a["rec.toggle"].setText("Stop Recording" if recording else "Start Recording")
        a["rec.toggle"].setEnabled(not in_replay)
    if "rec.mark" in a:
        a["rec.mark"].setEnabled(recording and not in_replay)
    if "rec.trc" in a:
        a["rec.trc"].setChecked(window.controller.settings.record_trc)
    if "rec.replay" in a:
        a["rec.replay"].setText("Switch to Live Mode" if in_replay else "Switch to Replay Mode")
    if "rec.play" in a:
        a["rec.play"].setText("Pause Playback (Space)" if playing else "Play Playback (Space)")
        a["rec.play"].setEnabled(in_replay)
    if "rec.loop" in a:
        a["rec.loop"].setEnabled(in_replay)
        a["rec.loop"].setChecked(bool(in_replay and window.controller.player.loop))
    if "rec.in" in a:
        a["rec.in"].setEnabled(in_replay)
    if "rec.out" in a:
        a["rec.out"].setEnabled(in_replay)

    if "ch.catalog" in a:
        a["ch.catalog"].setChecked(window.dock_host.is_dock_visible("channels"))
    if "ch.dynpage" in a:
        a["ch.dynpage"].setText(f"ECU Dynamic Page ({page_label})...")

    if "view.health" in a:
        a["view.health"].setChecked(window.footer.expanded)
    if "view.fps_overlay" in a:
        a["view.fps_overlay"].setChecked(bool(window.controller.settings.show_fps_overlay))
    if "tools.feed" in a:
        a["tools.feed"].setChecked(feed_on)
        a["tools.feed"].setText(
            "RomRaider Live Feed (Active)..." if feed_on else "RomRaider Live Feed..."
        )

    for listener in tuple(getattr(window, "_menu_state_listeners", ())):
        listener(a)
