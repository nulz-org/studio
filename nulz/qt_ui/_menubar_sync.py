"""Dynamic menubar action state synchronization for the workbench window."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from nulz.updater import versions_equal

if TYPE_CHECKING:
    from PySide6.QtGui import QAction

    from nulz.qt_ui.shell import DashboardMainWindow


def _cached_last_rec_exists(
    window: DashboardMainWindow,
    *,
    now_mono: float | None = None,
) -> tuple[bool, str]:
    last_rec = window.last_recording_path
    if now_mono is None:
        clock = getattr(getattr(window, "controller", None), "clock", None)
        mono_fn = getattr(clock, "monotonic", None)
        now = float(mono_fn()) if callable(mono_fn) else time.monotonic()
    else:
        now = now_mono
    cached_rec = window.last_rec_exists_cache
    if cached_rec is not None and cached_rec[0] == last_rec and (now - cached_rec[2]) < 2.0:
        exists = cached_rec[1]
    else:
        exists = bool(last_rec is not None and last_rec.exists())
        window.last_rec_exists_cache = (last_rec, exists, now)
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


def _available_plugin_update_count(window: DashboardMainWindow) -> int:
    updates = getattr(window, "available_plugin_updates", None)
    if not isinstance(updates, dict):
        return 0
    return sum(1 for info in updates.values() if getattr(info, "should_notify", False))


def _updates_menu_label(avail_ver: str, plugin_update_count: int) -> str:
    if avail_ver and plugin_update_count > 0:
        noun = "plugin" if plugin_update_count == 1 else "plugins"
        return f"Updates Available (v{avail_ver} + {plugin_update_count} {noun})..."
    if avail_ver:
        return f"Update Available (v{avail_ver})..."
    if plugin_update_count == 1:
        return "Plugin Update Available..."
    if plugin_update_count > 1:
        return f"Plugin Updates Available ({plugin_update_count})..."
    return "Check for Updates..."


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


def _sync_demo_source_actions(
    window: DashboardMainWindow,
    actions: dict[str, QAction],
    *,
    demo_sources: tuple[tuple[str, str, str], ...],
    flashing: bool,
) -> None:
    selected = str(getattr(window, "demo_source_selection", "auto") or "auto").strip().lower()
    prefix = "conn.demo_source."
    labels_by_id = {sid: label for sid, label, _mode in demo_sources}
    for key, act in actions.items():
        if not key.startswith(prefix):
            continue
        sid = key[len(prefix) :]
        label = labels_by_id.get(sid)
        if label is not None and act.text() != label:
            act.setText(label)
        if act.isChecked() != (sid == selected):
            act.setChecked(sid == selected)
        if act.isEnabled() != (not flashing):
            act.setEnabled(not flashing)


def _sync_tools_and_watch_actions(
    window: DashboardMainWindow,
    actions: dict[str, QAction],
    *,
    flashing: bool,
) -> None:
    for key in (
        "rec.replay",
        "file.open",
        "file.settings",
        "app.settings",
        "app.check_updates",
        "tools.flasher",
        "tools.dtc_manager",
        "tools.ecu_tools",
        "tools.service_functions",
        "tools.load_logger_xml",
        "tools.plugins",
        "tools.protocol",
        "rec.trc",
    ):
        _set_action_enabled(actions, key, val=not flashing)
    wm = getattr(window.controller, "watch_manager", None)
    has_watch = bool(wm is not None and wm.has_providers())
    _set_action_enabled(actions, "tools.dynamic_watch", val=has_watch and not flashing)
    dw_act = actions.get("tools.dynamic_watch")
    if dw_act is not None:
        dw_act.setToolTip(
            "Configure live Dynamic Watch channels"
            if has_watch
            else "No Dynamic Watch providers registered by enabled plugins"
        )
    from nulz.qt_ui._shell_onboarding import (  # noqa: PLC0415
        available_official_catalog_plugins,
        has_external_plugins_installed,
    )

    avail_cat = (
        0
        if has_external_plugins_installed(window)
        else len(available_official_catalog_plugins(window))
    )
    _set_action_text(
        actions,
        "tools.plugins",
        f"Plugins... ({avail_cat} available)" if avail_cat > 0 else "Plugins...",
    )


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
    plugin_update_count: int,
    demo_sources: tuple[tuple[str, str, str], ...],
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
    in_protocol_mode = (
        window.controller.connection_mode() == "protocol"
        if hasattr(window.controller, "connection_mode")
        else False
    )
    has_active_proto = bool(window.controller.active_protocol_sessions())
    _set_action_enabled(actions, "conn.poll_params", val=has_active_proto and not flashing)
    from nulz.qt_ui._shell_protocol_menu import (  # noqa: PLC0415
        sync_connect_tooltip_and_channels_dock,
    )

    sync_connect_tooltip_and_channels_dock(window, connected=connected, flashing=flashing)
    live_can = window.live_can_mode_selected and not in_protocol_mode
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
    _sync_demo_source_actions(
        window,
        actions,
        demo_sources=demo_sources,
        flashing=flashing,
    )

    _set_action_text(actions, "rec.toggle", "Stop Recording" if recording else "Start Recording")
    _set_action_enabled(
        actions, "rec.toggle", val=not in_replay and not flashing and (recording or connected)
    )
    _set_action_enabled(actions, "rec.csv", val=not in_replay and not flashing and not recording)
    _set_action_enabled(actions, "rec.mark", val=recording and not in_replay and not flashing)
    _sync_tools_and_watch_actions(window, actions, flashing=flashing)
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
        _updates_menu_label(avail_ver, plugin_update_count),
    )

    for listener in window.menu_state_listeners:
        listener(actions)

    for key in ("agent.mcp_running", "agent.external", "agent.settings"):
        _set_action_enabled(actions, key, val=not flashing)


def sync_menu_states(
    window: DashboardMainWindow,
    *,
    force: bool = False,
    now_mono: float | None = None,
) -> None:
    """Update dynamic labels, enabled flags, and checkmarks across all menus."""
    player = window.controller.player
    in_replay = player is not None
    recording = window.controller.recorder is not None
    connected = window.controller.source_is_active() and not in_replay
    playing = bool(player is not None and player.playing)
    loop_on = bool(player is not None and player.loop)
    has_last, last_rec_key = _cached_last_rec_exists(window, now_mono=now_mono)
    ch_vis = window.dock_host.is_dock_visible("channels")
    rom_session = window.rom_plugin.session if window.rom_plugin is not None else None
    rom_builder_ids = tuple(p.provider_id for p in window.plugin_host.rom_builders.providers())
    rom_sig = (
        id(rom_session) if rom_session is not None else 0,
        rom_session.revision if rom_session is not None else -1,
        getattr(window.rom_plugin, "_compare_view", ""),
        window.dock_host.is_dock_visible("rom_tree"),
        rom_builder_ids,
    )
    avail_ver = _available_update_version(window)
    plugin_update_count = _available_plugin_update_count(window)
    flashing = bool(getattr(window, "bus_exclusive_active", window.flashing_active))
    demo_sources = (
        window.controller.available_demo_sources()
        if hasattr(window.controller, "available_demo_sources")
        else ()
    )
    wm = getattr(window.controller, "watch_manager", None)
    watch_snap = wm.snapshot() if wm is not None else None
    watch_sig = (
        bool(wm.has_providers()) if wm is not None else False,
        bool(watch_snap.active) if watch_snap is not None else False,
        int(watch_snap.signal_count) if watch_snap is not None else 0,
        int(wm.revision) if wm is not None else 0,
    )
    ch_label_fn = getattr(window, "_cached_channel_display_label", None)
    ch_label_sig = str(ch_label_fn()) if callable(ch_label_fn) else ""
    sig: tuple[object, ...] = (
        in_replay,
        recording,
        connected,
        playing,
        loop_on,
        last_rec_key,
        window.channel_name,
        str(getattr(window, "_transport_provider", "") or ""),
        str(getattr(window, "_transport_interface", "") or ""),
        ch_label_sig,
        str(getattr(window, "_connect_mode", "can") or "can"),
        str(getattr(window, "_connect_target_id", "") or ""),
        int(getattr(window, "_bitrate", 0) or 0),
        window.ack_enabled,
        window.live_can_mode_selected,
        window.controller.connection_mode()
        if hasattr(window.controller, "connection_mode")
        else "idle",
        bool(window.controller.active_protocol_sessions()),
        window.hardware_listen_only_supported,
        window.demo_enabled,
        getattr(window, "demo_source_selection", "auto"),
        demo_sources,
        bool(window.controller.settings.record_trc),
        ch_vis,
        window.footer.expanded,
        bool(window.controller.settings.show_fps_overlay),
        window.controller.settings.unit_system,
        window.controller.settings.toolbar_button_style,
        bool(window.controller.settings.dock_hover_open),
        rom_sig,
        avail_ver,
        plugin_update_count,
        tuple(window.plugin_host.loaded_plugin_ids()),
        watch_sig,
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
        plugin_update_count=plugin_update_count,
        demo_sources=demo_sources,
        flashing=flashing,
    )


__all__ = ["sync_menu_states"]
