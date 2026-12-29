"""Offscreen PySide6 tests for ROM Workbench Live Edit provider lifecycle and sync."""

from __future__ import annotations

from unittest import mock

import pytest
from PySide6.QtWidgets import QMenu

from nulz import cli
from nulz.channels import ChannelSpec
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.plugin import RomWorkbenchPlugin
from nulz.qt_ui.rom.tree_dock import LIVE_BADGE_ROLE
from nulz.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom.live_tuning import (
    LiveSyncState,
    LiveTuningError,
    LiveTuningStatus,
)
from qt_tests._rom_live_tuning_helpers import (
    MockLiveTuningManager,
    MockLiveTuningProvider,
    assert_rendered_non_blank,
    create_synthetic_live_roms_and_pack,
    ensure_qapp,
    make_window_with_syn_live,
    render_to_image,
)


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qapp(["pytest-qt-rom-live-tuning"])


def test_live_tuning_provider_lookup_sync_badges_and_flash_only_rejection(qt_app, tmp_path) -> None:
    window, plugin, session, provider, mgr, _rom2 = make_window_with_syn_live(tmp_path)
    try:
        matches = window.plugin_host.live_tuning_providers.for_rom(session.definition)
        assert matches == (provider,)

        live_2d = session.table("tbl-live-2d")
        flash_2d = session.table("tbl-flash-2d")
        live_3d = session.table("tbl-live-3d")
        live_scalar = session.table("tbl-live-scalar")

        # Initial off state: topbar button shows "Live" as quick entry point,
        # while tree/card badges and active-only ROM menu items stay hidden.
        assert not plugin.live_status_pill.isHidden()
        assert window._topbar_widget_actions[plugin.live_status_pill].isVisible()
        assert plugin.live_status_pill.text() == "Live"
        assert not plugin.live_status_pill.icon().isNull()
        assert "[LIVE]" not in plugin.tree_dock._table_items[live_2d.id].text(0)
        assert "[FLASH]" not in plugin.tree_dock._table_items[flash_2d.id].text(0)
        assert plugin.tree_dock._table_items[live_2d.id].data(0, LIVE_BADGE_ROLE) == ""
        assert plugin.tree_dock._table_items[flash_2d.id].data(0, LIVE_BADGE_ROLE) == ""
        assert "Live Tuning:" not in plugin.tree_dock._table_items[live_2d.id].toolTip(0)
        assert "FLASH-ONLY" not in plugin.tree_dock._table_items[flash_2d.id].toolTip(0)
        for avail_act in ("rom.live.toggle_arm", "rom.live.reconnect"):
            assert window._menu_actions[avail_act].isVisible()
            assert window._menu_actions[avail_act].isEnabled()
        for inactive_act in (
            "rom.live.revert_all",
            "rom.live.verify",
            "rom.live.commit_flash",
        ):
            assert not window._menu_actions[inactive_act].isVisible()
            assert not window._menu_actions[inactive_act].isEnabled()

        # Open 2D (live + flash-only), 3D (live), and Parameters cards.
        spec_live_2d = plugin.open_table_widget(live_2d.id)
        spec_flash_2d = plugin.open_table_widget(flash_2d.id)
        spec_live_3d = plugin.open_table_widget(live_3d.id)
        spec_params = plugin.open_params_widget(category=live_scalar.category)
        assert (
            spec_live_2d is not None
            and spec_flash_2d is not None
            and spec_live_3d is not None
            and spec_params is not None
        )
        qt_app.processEvents()

        cards = window.workspace_area.canvas._cards
        card_live_2d = cards[spec_live_2d.id]
        card_flash_2d = cards[spec_flash_2d.id]
        card_live_3d = cards[spec_live_3d.id]
        card_params = cards[spec_params.id]
        assert isinstance(card_live_2d, Rom2DWidgetCard)
        assert isinstance(card_flash_2d, Rom2DWidgetCard)
        assert isinstance(card_live_3d, Rom3DWidgetCard)
        assert isinstance(card_params, RomParamsWidgetCard)

        assert card_live_2d.live_sync_badge.isHidden()
        assert card_flash_2d.live_sync_badge.isHidden()
        assert card_live_3d.live_sync_badge.isHidden()
        assert card_params._row_refs[live_scalar.id]["live_badge"].isHidden()
        assert card_params._row_refs["tbl-flash-scalar"]["live_badge"].isHidden()

        # Enable Live Edit and verify topbar button, ROM menu actions, tree, and card badges.
        status = plugin.arm_live_tuning()
        qt_app.processEvents()
        assert status is not None and status.armed
        assert plugin.live_status_pill.text() == "Live \u00b7 0/8"
        arm_action = window._menu_actions["rom.live.toggle_arm"]
        assert arm_action.isVisible()
        assert arm_action.isChecked()
        assert arm_action.text() == "Disable Live Edit..."
        for active_act in (
            "rom.live.revert_all",
            "rom.live.verify",
            "rom.live.reconnect",
            "rom.live.commit_flash",
        ):
            assert window._menu_actions[active_act].isVisible()
        assert plugin.tree_dock._table_items[live_2d.id].data(0, LIVE_BADGE_ROLE) == "live"
        assert plugin.tree_dock._table_items[flash_2d.id].data(0, LIVE_BADGE_ROLE) == ""
        assert "Live Tuning: LIVE" in plugin.tree_dock._table_items[live_2d.id].toolTip(0)
        assert "FLASH-ONLY" in plugin.tree_dock._table_items[flash_2d.id].toolTip(0)
        assert not card_live_2d.live_sync_badge.isHidden()
        assert card_live_2d.live_sync_badge.text() == "LIVE"
        assert not card_flash_2d.live_sync_badge.isHidden()
        assert card_flash_2d.live_sync_badge.text() == "FLASH-ONLY"
        assert not card_live_3d.live_sync_badge.isHidden()
        assert card_live_3d.live_sync_badge.text() == "LIVE"
        assert not card_params._row_refs[live_scalar.id]["live_badge"].isHidden()
        assert card_params._row_refs[live_scalar.id]["live_badge"].text() == "LIVE"
        assert not card_params._row_refs["tbl-flash-scalar"]["live_badge"].isHidden()
        assert card_params._row_refs["tbl-flash-scalar"]["live_badge"].text() == "FLASH-ONLY"

        # Edit a cell on the live 2D table -> syncs to RAM and updates cell/card/tree badges.
        sc_live = session.active_scaling(live_2d.id)
        orig_val = session.read_cell(live_2d.id, 0, 0)
        assert session.write_table_cells(
            live_2d.id, {(0, 0): orig_val + sc_live.fine_step()}, label="Live 2D edit"
        )
        qt_app.processEvents()

        assert mgr.write_count >= 2
        assert mgr.table_state(live_2d) == LiveSyncState.SYNCED
        assert card_live_2d.table_canvas._cell_live_state(live_2d, 0, 0) == LiveSyncState.SYNCED
        assert card_live_2d.live_sync_badge.text() == "SYNCED"
        assert "[SYNCED]" in plugin.tree_dock._table_items[live_2d.id].text(0)
        assert plugin.tree_dock._table_items[live_2d.id].data(0, LIVE_BADGE_ROLE) == "synced"
        assert plugin.live_status_pill.text() == "Live \u00b7 1/8"

        # Edit a cell on the live 3D table and direct scalar -> SYNCED on both cards.
        sc_3d = session.active_scaling(live_3d.id)
        assert session.write_table_cells(
            live_3d.id,
            {(0, 0): session.read_cell(live_3d.id, 0, 0) + sc_3d.fine_step()},
            label="Live 3D edit",
        )
        sc_1d = session.active_scaling(live_scalar.id)
        assert session.write_table_cells(
            live_scalar.id,
            {(0, 0): session.read_cell(live_scalar.id, 0, 0) + sc_1d.fine_step()},
            label="Live scalar edit",
        )
        qt_app.processEvents()
        assert card_live_3d.live_sync_badge.text() == "SYNCED"
        assert card_live_3d.table_canvas._cell_live_state(live_3d, 0, 0) == LiveSyncState.SYNCED
        assert card_params._row_refs[live_scalar.id]["live_badge"].text() == "SYNCED"

        # Render 2D table canvas, 3D canvas, and tree dock in dark & day themes.
        card_live_2d.view_toggle_btn.setChecked(True)
        for theme_name in ("dark", "day"):
            window.apply_theme_name(theme_name)
            qt_app.processEvents()
            assert_rendered_non_blank(render_to_image(card_live_2d))
            assert_rendered_non_blank(render_to_image(card_live_3d))
            assert_rendered_non_blank(render_to_image(plugin.tree_dock))

        # Edit a cell on the flash_only 2D table -> LOCAL ONLY (amber badge + clear non-blocking
        # toast notice) with zero ECU writes and no error alarm.
        toasts: list[str] = []
        orig_push = window.toasts.push

        def _record_toast(msg: str, *args, **kwargs):
            toasts.append(msg)
            return orig_push(msg, *args, **kwargs)

        writes_before = mgr.write_count
        sc_flash = session.active_scaling(flash_2d.id)
        orig_flash_val = session.read_cell(flash_2d.id, 0, 0)
        with mock.patch.object(window.toasts, "push", side_effect=_record_toast):
            assert session.write_table_cells(
                flash_2d.id,
                {(0, 0): orig_flash_val + sc_flash.fine_step()},
                label="Flash-only edit",
            )
            qt_app.processEvents()

            assert mgr.write_count == writes_before
            assert not mgr.status.ram_diverged
            assert card_flash_2d.live_sync_badge.text() == "LOCAL ONLY"
            assert window.theme.amber in card_flash_2d.live_sync_badge.styleSheet()
            assert "not written to ecu ram" in card_flash_2d.live_sync_badge.toolTip().lower()
            assert "[LOCAL]" in plugin.tree_dock._table_items[flash_2d.id].text(0)
            assert "[FAILED]" not in plugin.tree_dock._table_items[flash_2d.id].text(0)
            assert plugin.live_status_pill.text() == "Live \u00b7 2/8"
            assert len(toasts) == 1
            assert flash_2d.name in toasts[0]
            assert "local rom buffer" in toasts[0].lower()
            assert "not written to ecu ram" in toasts[0].lower()

            # Repeated edits to the same flash-only table while toast is active do not spam.
            assert session.write_table_cells(
                flash_2d.id,
                {(0, 1): session.read_cell(flash_2d.id, 0, 1) + sc_flash.fine_step()},
                label="Flash-only edit 2",
            )
            qt_app.processEvents()
            assert len(toasts) == 1

            # Editing a different flash-only table updates the notice with its name.
            flash_scalar = session.table("tbl-flash-scalar")
            orig_fs_val = session.read_cell(flash_scalar.id, 0, 0)
            assert session.write_table_cells(
                flash_scalar.id,
                {(0, 0): orig_fs_val + 1.0},
                label="Flash-only scalar edit",
            )
            qt_app.processEvents()
            assert len(toasts) == 2
            assert flash_scalar.name in toasts[-1]

            # Reverting the active flash-only table back to stock dismisses without new notice.
            assert session.revert_table(flash_scalar.id)
            qt_app.processEvents()
            assert len(toasts) == 2

            # Editing a flash-only axis on a live-tunable table warns clearly.
            orig_ax_val = float(session.read_axis_values(live_2d.id, "x")[0])
            assert session.write_axis_values(live_2d.id, "x", {0: orig_ax_val + 50.0})
            qt_app.processEvents()
            assert len(toasts) == 3
            assert live_2d.name in toasts[-1]
            assert "axis" in toasts[-1].lower()
            assert "not written to ecu ram" in toasts[-1].lower()

            # Undoing the flash-only axis edit dismisses the active toast and clears the key.
            assert session.undo() is not None
            qt_app.processEvents()
            assert not window.toasts.has_toast("rom.live.flash_only")
            assert plugin._last_flash_only_notice_key == ""

            # Combined edit modifying live cell while restoring flash-only axis to stock does
            # not push a false axis flash-only notice.
            assert session.write_axis_values(live_2d.id, "x", {0: orig_ax_val + 50.0})
            qt_app.processEvents()
            window.toasts.clear()
            toasts_before_combo = len(toasts)
            changed_combo, _axes_copied = session.write_table_and_axes(
                live_2d.id,
                {(0, 1): session.read_cell(live_2d.id, 0, 1) + sc_live.fine_step()},
                axis_updates={"x": {0: orig_ax_val}},
                label="Live cell edit + axis restore",
            )
            assert changed_combo
            qt_app.processEvents()
            assert len(toasts) == toasts_before_combo
            assert not window.toasts.has_toast("rom.live.flash_only")

            # Reverting all changes dismisses an active flash-only table toast and clears key.
            assert session.write_table_cells(
                flash_2d.id,
                {(0, 2): session.read_cell(flash_2d.id, 0, 2) + sc_flash.fine_step()},
                label="Flash-only edit before revert_all",
            )
            qt_app.processEvents()
            assert window.toasts.has_toast("rom.live.flash_only")
            assert session.revert_all()
            qt_app.processEvents()
            assert not window.toasts.has_toast("rom.live.flash_only")
            assert plugin._last_flash_only_notice_key == ""

            # Real CAN/ECU write error on live-tunable table fails closed -> FAILED + toast.
            mgr.fail_next_live_write = "ECU CAN write timeout (0x0100)"
            assert session.write_table_cells(
                live_2d.id,
                {(0, 0): orig_val + 2 * sc_live.fine_step()},
                label="Live write fault",
            )
            qt_app.processEvents()
            assert mgr.table_state(live_2d) == LiveSyncState.FAILED
            assert card_live_2d.live_sync_badge.text() == "FAILED"
            assert "[FAILED]" in plugin.tree_dock._table_items[live_2d.id].text(0)
            assert any("CAN write timeout" in m for m in toasts)

            # While Live Edit is disarmed, editing a flash-only table does not emit a live toast.
            plugin.disarm_live_tuning(revert=False, interactive=False)
            qt_app.processEvents()
            toasts.clear()
            assert session.write_table_cells(
                flash_2d.id,
                {(0, 2): session.read_cell(flash_2d.id, 0, 2) + sc_flash.fine_step()},
                label="Offline flash-only edit",
            )
            qt_app.processEvents()
            assert toasts == []
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_tuning_bus_lifecycle_disconnect_ecu_reset_map_slot_and_revert(
    qt_app, tmp_path
) -> None:
    window, plugin, session, _provider, mgr, _rom2 = make_window_with_syn_live(tmp_path)
    try:
        live_2d = session.table("tbl-live-2d")
        spec_live_2d = plugin.open_table_widget(live_2d.id)
        assert spec_live_2d is not None
        qt_app.processEvents()
        card_live_2d = window.workspace_area.canvas._cards[spec_live_2d.id]
        assert isinstance(card_live_2d, Rom2DWidgetCard)

        # Verify generic semantic telemetry context forwarding via model.value()
        # and semantic catalog lookup on telemetry_context_changed events.
        with mock.patch.object(
            window.controller.model,
            "value",
            side_effect=lambda k, default=None: 3 if k == "active_map_slot" else default,
        ):
            window.controller.emit_bus_lifecycle("telemetry_context_changed")
            qt_app.processEvents()
        assert mgr.telemetry_context == {"active_map_slot": 3}

        with mock.patch.object(window.controller.model, "active_map_slot", 1, create=True):
            window.controller.emit_bus_lifecycle("telemetry_context_changed")
            qt_app.processEvents()
            assert mgr.telemetry_context == {"active_map_slot": 1}

        plugin.arm_live_tuning()
        sc_live = session.active_scaling(live_2d.id)
        orig_val = session.read_cell(live_2d.id, 0, 0)
        assert session.write_table_cells(
            live_2d.id, {(0, 0): orig_val + sc_live.fine_step()}, label="Live edit"
        )
        qt_app.processEvents()
        assert mgr.armed
        assert card_live_2d.live_sync_badge.text() == "SYNCED"

        # CAN bus disconnect auto-disarms fail-closed, shows Diverged, keeps SYNCED on card.
        window.controller.emit_bus_lifecycle("disconnected")
        qt_app.processEvents()
        assert not mgr.armed
        assert mgr.status.ram_diverged
        assert plugin.live_status_pill.text() == "Live \u00b7 Diverged"
        assert not card_live_2d.live_sync_badge.isHidden()
        assert card_live_2d.live_sync_badge.text() == "SYNCED"
        assert window._menu_actions["rom.live.revert_all"].isVisible()

        # Re-enable recovers active slots.
        plugin.arm_live_tuning()
        qt_app.processEvents()
        assert mgr.armed
        assert len(mgr.status.allocations) == 1
        assert plugin.live_status_pill.text() == "Live \u00b7 1/8"

        # Transient telemetry stall (ecu_reset while RAM intact) is ignored.
        mgr.ecu_reset_cleared = False
        window.controller.emit_bus_lifecycle("ecu_reset")
        qt_app.processEvents()
        assert mgr.armed
        assert len(mgr.status.allocations) == 1

        # Real ECU reset clears RAM overlays, auto-disarms, and marks cells FAILED/Diverged.
        mgr.ecu_reset_cleared = True
        window.controller.emit_bus_lifecycle("ecu_reset")
        qt_app.processEvents()
        assert not mgr.armed
        assert mgr.status.ram_diverged
        assert mgr.status.allocations == ()
        assert plugin.live_status_pill.text() == "Live \u00b7 Diverged"
        assert not card_live_2d.live_sync_badge.isHidden()
        assert card_live_2d.live_sync_badge.text() == "FAILED"
        assert window._menu_actions["rom.live.revert_all"].isVisible()

        # Revert All clears divergence and hides active-only badges and RAM menu items again.
        rev_status = plugin.live_revert_all()
        qt_app.processEvents()
        assert rev_status is not None
        assert mgr.revert_count == 1
        assert not mgr.armed
        assert not mgr.status.ram_diverged
        assert plugin.live_status_pill.text() == "Live"
        assert card_live_2d.live_sync_badge.isHidden()
        assert "[LIVE]" not in plugin.tree_dock._table_items[live_2d.id].text(0)
        assert plugin.tree_dock._table_items[live_2d.id].data(0, LIVE_BADGE_ROLE) == ""
        assert "Live Tuning:" not in plugin.tree_dock._table_items[live_2d.id].toolTip(0)
        for avail_act in ("rom.live.toggle_arm", "rom.live.reconnect"):
            assert window._menu_actions[avail_act].isVisible()
            assert window._menu_actions[avail_act].isEnabled()
        for inactive_act in (
            "rom.live.revert_all",
            "rom.live.verify",
            "rom.live.commit_flash",
        ):
            assert not window._menu_actions[inactive_act].isVisible()
            assert not window._menu_actions[inactive_act].isEnabled()
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_tuning_lock_ram_verify_reconnect_and_commit_to_flash_handoff(
    qt_app, tmp_path
) -> None:
    window, plugin, session, _provider, mgr, _rom2 = make_window_with_syn_live(tmp_path)
    try:
        live_2d = session.table("tbl-live-2d")
        live_scalar = session.table("tbl-live-scalar")
        spec_params = plugin.open_params_widget(category=live_scalar.category)
        assert spec_params is not None
        qt_app.processEvents()
        card_params = window.workspace_area.canvas._cards[spec_params.id]
        assert isinstance(card_params, RomParamsWidgetCard)

        plugin.arm_live_tuning()
        sc_2d = session.active_scaling(live_2d.id)
        assert session.write_table_cells(
            live_2d.id,
            {(0, 0): session.read_cell(live_2d.id, 0, 0) + sc_2d.fine_step()},
            label="2D edit",
        )
        sc_1d = session.active_scaling(live_scalar.id)
        assert session.write_table_cells(
            live_scalar.id,
            {(0, 0): session.read_cell(live_scalar.id, 0, 0) + sc_1d.fine_step()},
            label="Scalar edit",
        )
        qt_app.processEvents()
        assert card_params._row_refs[live_scalar.id]["live_badge"].text() == "SYNCED"

        # Readback verification succeeds against simulated ECU RAM.
        assert plugin.live_verify_readback() is True

        # Disarm with revert=False keeps changes active in RAM (no "LOCKED" jargon in UI),
        # so live badges and RAM menu actions stay visible.
        lock_status = plugin.disarm_live_tuning(revert=False)
        qt_app.processEvents()
        assert lock_status is not None and lock_status.locked_keep_ram
        assert plugin.live_status_pill.text() == "Live \u00b7 RAM active"
        assert not card_params._row_refs[live_scalar.id]["live_badge"].isHidden()
        assert card_params._row_refs[live_scalar.id]["live_badge"].text() == "SYNCED"
        for active_act in (
            "rom.live.revert_all",
            "rom.live.verify",
            "rom.live.reconnect",
            "rom.live.commit_flash",
        ):
            assert window._menu_actions[active_act].isVisible()

        # Reconnect Sync discovers mapped slot.
        discovered = plugin.live_reconnect_sync()
        assert len(discovered) == 1
        assert discovered[0].rom_addr == live_2d.address

        # Re-arm and verify Commit Changes to Flash disarms Live Edit and passes working bytes.
        plugin.arm_live_tuning()
        assert mgr.armed
        captured: list[FlashDialog] = []

        def _fake_exec(dlg_self: FlashDialog) -> int:
            captured.append(dlg_self)
            return int(FlashDialog.DialogCode.Rejected)

        with mock.patch.object(FlashDialog, "exec", _fake_exec):
            plugin.commit_live_to_rom_flash()
        qt_app.processEvents()

        assert not mgr.armed
        assert len(captured) == 1
        assert captured[0]._target_image == bytes(session.working)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_non_live_tuning_rom_hides_live_ui_and_disables_actions(qt_app, tmp_path) -> None:
    pack_path, _rom1_path, rom2_path = create_synthetic_live_roms_and_pack(tmp_path)
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    provider = MockLiveTuningProvider()
    window.plugin_host.live_tuning_providers.register(provider)
    raw_plugin = getattr(window, "rom_plugin", None)
    plugin = (
        raw_plugin if isinstance(raw_plugin, RomWorkbenchPlugin) else install_rom_plugin(window)
    )
    try:
        # Before opening any ROM, all live menu actions and their leading separator stay hidden.
        for action_id in (
            "rom.live.toggle_arm",
            "rom.live.revert_all",
            "rom.live.verify",
            "rom.live.reconnect",
            "rom.live.commit_flash",
        ):
            assert not window._menu_actions[action_id].isVisible()
            assert not window._menu_actions[action_id].isEnabled()

        plugin.load_definition_pack(pack_path, persist=False)
        session = plugin.open_rom(
            rom2_path,
            persist=False,
            reveal_dock=False,
            interactive=False,
        )
        qt_app.processEvents()

        assert session.definition.live_tuning is None
        assert window.plugin_host.live_tuning_providers.for_rom(session.definition) == ()
        assert plugin.live_tuning is None
        assert plugin.live_status_pill.isHidden()
        assert not window._topbar_widget_actions[plugin.live_status_pill].isVisible()

        for item in plugin.tree_dock._table_items.values():
            txt = item.text(0)
            assert "[LIVE]" not in txt
            assert "[FLASH]" not in txt
            assert item.data(0, LIVE_BADGE_ROLE) == ""

        spec_2d = plugin.open_table_widget("syn02-2d")
        spec_3d = plugin.open_table_widget("syn02-3d")
        spec_params = plugin.open_params_widget(category="Limiters")
        assert spec_2d is not None and spec_3d is not None and spec_params is not None
        qt_app.processEvents()

        cards = window.workspace_area.canvas._cards
        card_2d = cards[spec_2d.id]
        card_3d = cards[spec_3d.id]
        card_params = cards[spec_params.id]
        assert isinstance(card_2d, Rom2DWidgetCard)
        assert isinstance(card_3d, Rom3DWidgetCard)
        assert isinstance(card_params, RomParamsWidgetCard)
        assert card_2d.live_sync_badge.isHidden()
        assert card_3d.live_sync_badge.isHidden()
        assert len(card_params._row_refs) > 0
        assert all(ref["live_badge"].isHidden() for ref in card_params._row_refs.values())

        for action_id in (
            "rom.live.toggle_arm",
            "rom.live.revert_all",
            "rom.live.verify",
            "rom.live.reconnect",
            "rom.live.commit_flash",
        ):
            assert not window._menu_actions[action_id].isVisible()
            assert not window._menu_actions[action_id].isEnabled()
        toggle_act = window._menu_actions["rom.live.toggle_arm"]
        rom_menu = toggle_act.parent()
        assert isinstance(rom_menu, QMenu)
        rom_menu_actions = rom_menu.actions()
        sep_idx = rom_menu_actions.index(toggle_act) - 1
        assert sep_idx >= 0 and rom_menu_actions[sep_idx].isSeparator()
        assert not rom_menu_actions[sep_idx].isVisible()
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_meta_rom_without_provider_hides_all_live_ui(qt_app, tmp_path) -> None:
    """A ROM declaring live_tuning metadata without an active provider must show zero live UI."""
    pack_path, rom1_path, _rom2_path = create_synthetic_live_roms_and_pack(tmp_path)
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    raw_plugin = getattr(window, "rom_plugin", None)
    plugin = (
        raw_plugin if isinstance(raw_plugin, RomWorkbenchPlugin) else install_rom_plugin(window)
    )
    try:
        plugin.load_definition_pack(pack_path, persist=False)
        session = plugin.open_rom(
            rom1_path,
            persist=False,
            reveal_dock=False,
            interactive=False,
        )
        qt_app.processEvents()

        assert session.definition.live_tuning is not None
        assert plugin.live_tuning is None
        assert plugin.live_status_pill.isHidden()
        assert not window._topbar_widget_actions[plugin.live_status_pill].isVisible()

        for action_id in (
            "rom.live.toggle_arm",
            "rom.live.revert_all",
            "rom.live.verify",
            "rom.live.reconnect",
            "rom.live.commit_flash",
        ):
            assert not window._menu_actions[action_id].isVisible()
            assert not window._menu_actions[action_id].isEnabled()

        for item in plugin.tree_dock._table_items.values():
            assert item.data(0, LIVE_BADGE_ROLE) == ""
            assert "Live Tuning:" not in item.toolTip(0)

        spec_2d = plugin.open_table_widget("tbl-live-2d")
        spec_3d = plugin.open_table_widget("tbl-live-3d")
        spec_params = plugin.open_params_widget(category="Limiters")
        assert spec_2d is not None and spec_3d is not None and spec_params is not None
        qt_app.processEvents()

        cards = window.workspace_area.canvas._cards
        card_2d = cards[spec_2d.id]
        card_3d = cards[spec_3d.id]
        card_params = cards[spec_params.id]
        assert isinstance(card_2d, Rom2DWidgetCard)
        assert isinstance(card_3d, Rom3DWidgetCard)
        assert isinstance(card_params, RomParamsWidgetCard)
        assert card_2d.live_sync_badge.isHidden()
        assert card_3d.live_sync_badge.isHidden()
        assert all(ref["live_badge"].isHidden() for ref in card_params._row_refs.values())

        # Installing a provider on live reload exposes entry points, keeping badges off until armed.
        provider = MockLiveTuningProvider()
        window.plugin_host.live_tuning_providers.register(provider)
        plugin.on_plugins_reloaded()
        qt_app.processEvents()
        assert not plugin.live_status_pill.isHidden()
        assert window._topbar_widget_actions[plugin.live_status_pill].isVisible()
        assert window._menu_actions["rom.live.toggle_arm"].isVisible()
        assert window._menu_actions["rom.live.reconnect"].isVisible()
        assert not window._menu_actions["rom.live.revert_all"].isVisible()
        assert card_2d.live_sync_badge.isHidden()

        # Arming shows badges; unloading the provider cleans everything up again.
        plugin.arm_live_tuning()
        qt_app.processEvents()
        assert not card_2d.live_sync_badge.isHidden()
        assert window._menu_actions["rom.live.revert_all"].isVisible()

        window.plugin_host.live_tuning_providers.unregister(provider.provider_id)
        plugin.on_plugins_reloaded()
        qt_app.processEvents()
        assert plugin.live_status_pill.isHidden()
        assert not window._topbar_widget_actions[plugin.live_status_pill].isVisible()
        assert not window._menu_actions["rom.live.toggle_arm"].isVisible()
        assert not window._menu_actions["rom.live.reconnect"].isVisible()
        assert not window._menu_actions["rom.live.revert_all"].isVisible()
        assert card_2d.live_sync_badge.isHidden()
        assert card_3d.live_sync_badge.isHidden()
        assert all(ref["live_badge"].isHidden() for ref in card_params._row_refs.values())
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_rom_switch_close_shutdown_teardown_and_zero_listener_leaks(qt_app, tmp_path) -> None:
    window, plugin, session, provider, mgr, rom2_path = make_window_with_syn_live(tmp_path)
    ctrl = window.controller
    try:
        syn01_sid = plugin.session_manager.active_session_id
        assert syn01_sid is not None
        assert len(provider.created_managers) == 1
        assert len(ctrl._bus_lifecycle_listeners) == 1

        # Opening SYN02 (non-live) tears down and closes the SYN01 manager cleanly.
        plugin.open_rom(
            rom2_path,
            persist=False,
            reveal_dock=False,
            interactive=False,
        )
        syn02_sid = plugin.session_manager.active_session_id
        assert syn02_sid is not None
        assert plugin.live_tuning is None
        assert mgr.closed is True
        assert mgr.close_count == 1
        assert len(session._transaction_listeners) == 0

        # Stale status from the previous ROM's manager must be ignored (no toast pushed).
        stale_toasts: list[str] = []
        with mock.patch.object(
            window.toasts,
            "push",
            side_effect=lambda m, *a, **kw: stale_toasts.append(m),
        ):
            plugin._apply_live_tuning_status(
                mgr, LiveTuningStatus(last_error="stale error from old ROM")
            )
            qt_app.processEvents()
        assert stale_toasts == []

        # Switching back to SYN01 creates a fresh manager without leaking the previous one.
        plugin.switch_active_rom(syn01_sid)
        mgr2 = plugin.live_tuning
        assert isinstance(mgr2, MockLiveTuningManager)
        assert mgr2 is not mgr
        assert len(provider.created_managers) == 2

        # Closing SYN01 closes mgr2 and removes all transaction listeners.
        assert plugin.close_rom(syn01_sid, interactive=False)
        assert mgr2.closed is True
        assert mgr2.close_count == 1
        assert plugin.live_tuning is None
        assert len(session._transaction_listeners) == 0
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()

    # After shutdown, ZERO bus lifecycle listeners remain on controller and late calls are no-ops.
    assert len(ctrl._bus_lifecycle_listeners) == 0
    plugin._handle_bus_lifecycle_event("disconnected")
    plugin._apply_live_tuning_status(
        plugin._live_tuning, LiveTuningStatus(last_error="post-shutdown error")
    )


def test_interactive_live_tuning_errors_and_lock_keep_ram_failure(qt_app, tmp_path) -> None:
    window, plugin, session, _provider, mgr, _rom2 = make_window_with_syn_live(tmp_path)
    toasts: list[str] = []
    orig_push = window.toasts.push

    def _record_toast(msg: str, *args, **kwargs):
        toasts.append(msg)
        return orig_push(msg, *args, **kwargs)

    try:
        live_2d = session.table("tbl-live-2d")
        with mock.patch.object(window.toasts, "push", side_effect=_record_toast):
            # 1. arm_live_tuning(interactive=True) when mgr.arm raises LiveTuningError.
            toasts.clear()
            with mock.patch.object(mgr, "arm", side_effect=LiveTuningError("direct arm error")):
                st = plugin.arm_live_tuning(interactive=True)
            qt_app.processEvents()
            assert st is not None and not st.armed
            assert len(toasts) == 1
            assert "direct arm error" in toasts[0]

            # 2. Arm normally and edit a 2D table.
            toasts.clear()
            st = plugin.arm_live_tuning(interactive=True)
            assert st is not None and st.armed
            sc_2d = session.active_scaling(live_2d.id)
            assert session.write_table_cells(
                live_2d.id,
                {(0, 0): session.read_cell(live_2d.id, 0, 0) + sc_2d.fine_step()},
                label="Interactive setup edit",
            )
            qt_app.processEvents()

            # 3. live_verify_readback(interactive=True) when returning (False, [error]).
            toasts.clear()
            mgr.verify_override = (False, ["byte mismatch at 0x0100"])
            ok = plugin.live_verify_readback(interactive=True)
            mgr.verify_override = None
            qt_app.processEvents()
            assert ok is False
            assert len(toasts) == 1
            assert "byte mismatch" in toasts[0]

            # 4. live_verify_readback(interactive=True) when raising LiveTuningError.
            toasts.clear()
            with mock.patch.object(
                mgr,
                "readback_verify_all",
                side_effect=LiveTuningError("verify transport fault"),
            ):
                ok = plugin.live_verify_readback(interactive=True)
            qt_app.processEvents()
            assert ok is False
            assert len(toasts) == 1
            assert "verify transport fault" in toasts[0]

            # 5. live_reconnect_sync(interactive=True) when raising TimeoutError.
            toasts.clear()
            with mock.patch.object(
                mgr, "reconnect_sync", side_effect=TimeoutError("discover timeout")
            ):
                slots = plugin.live_reconnect_sync(interactive=True)
            qt_app.processEvents()
            assert slots == ()
            assert len(toasts) == 1
            assert "discover timeout" in toasts[0]

            # 6. live_revert_all(interactive=True) when raising TimeoutError.
            toasts.clear()
            with mock.patch.object(mgr, "revert_all", side_effect=TimeoutError("revert timeout")):
                rev_st = plugin.live_revert_all(interactive=True)
            qt_app.processEvents()
            assert rev_st is not None
            assert len(toasts) == 1
            assert "revert timeout" in toasts[0]

            # 7. disarm_live_tuning when LOCK_KEEP_RAM fails -> no contradicting "disarmed" toast.
            toasts.clear()
            mgr.fail_lock_keep_ram = True
            dis_st = plugin.disarm_live_tuning(revert=False, interactive=True)
            qt_app.processEvents()
            assert dis_st is not None and not dis_st.armed and not dis_st.locked_keep_ram
            assert "LOCK_KEEP_RAM" in dis_st.last_error
            assert len(toasts) == 1
            assert "LOCK_KEEP_RAM" in toasts[0]
            assert not any("Live Edit disabled" in m for m in toasts)

            # 8. commit_live_to_rom_flash when LOCK_KEEP_RAM fails -> surfaces clear warning.
            assert plugin.arm_live_tuning(interactive=True) is not None
            assert mgr.armed
            toasts.clear()
            with mock.patch.object(
                FlashDialog, "exec", return_value=int(FlashDialog.DialogCode.Rejected)
            ):
                plugin.commit_live_to_rom_flash()
            qt_app.processEvents()
            assert not mgr.armed
            assert any("LOCK_KEEP_RAM" in m for m in toasts)
            assert any("Warning: ECU RAM lock failed before flashing" in m for m in toasts)
            assert not any("Live Edit disabled" in m for m in toasts)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_tuning_receives_live_telemetry_context_updates_and_reset(qt_app, tmp_path) -> None:
    window, plugin, _session, _provider, mgr, _rom2 = make_window_with_syn_live(tmp_path)
    try:
        # Register a channel tagged with active_map_slot semantic on controller catalog.
        assert window.controller.catalog is not None
        window.controller.catalog = window.controller.catalog.with_channels(
            (
                ChannelSpec(
                    key="active_map_index",
                    label="Active map slot",
                    group="Context",
                    unit="idx",
                    semantics=("active_map_slot",),
                    semantic_priority=10,
                ),
            )
        )
        assert mgr.telemetry_context == {}

        # Live snapshot arrives with active_map_index = 2 -> forwarded via semantic tag.
        window.controller.model.set_value("active_map_index", 2.0)
        window.controller._notify_snapshot_listeners({"active_map_index": 2.0}, 1.0, is_seek=False)
        assert mgr.telemetry_context == {"active_map_slot": 2.0}

        # Map switch to slot 4 arrives -> forwarded immediately.
        window.controller.model.set_value("active_map_index", 4.0)
        window.controller._notify_snapshot_listeners({"active_map_index": 4.0}, 2.0, is_seek=False)
        assert mgr.telemetry_context == {"active_map_slot": 4.0}

        # Telemetry reset clears active_map_index -> manager notified with None (no stale slot).
        window.controller.model.pop_value("active_map_index", None)
        window.controller._notify_snapshot_listeners({}, 3.0, is_seek=False)
        assert mgr.telemetry_context == {"active_map_slot": None}

        # Replay snapshots must NOT contaminate live tuning context.
        window.controller.model.set_value("active_map_index", 3.0)
        window.controller._notify_snapshot_listeners({"active_map_index": 3.0}, 4.0, is_seek=False)
        assert mgr.telemetry_context == {"active_map_slot": 3.0}
        with mock.patch.object(window.controller, "player", object()):
            window.controller.model.set_value("active_map_index", 1.0)
            window.controller._notify_snapshot_listeners(
                {"active_map_index": 1.0}, 5.0, is_seek=True
            )
            assert mgr.telemetry_context == {"active_map_slot": 3.0}

        # Bus disconnect clears live telemetry context so stale slots do not survive.
        plugin._handle_bus_lifecycle_event("disconnected")
        assert mgr.telemetry_context == {"active_map_slot": None}

        # live_reconnect_sync forces fresh telemetry context sync before reconnect_sync().
        window.controller.model.set_value("active_map_index", 2.0)
        plugin.live_reconnect_sync()
        assert mgr.telemetry_context == {"active_map_slot": 2.0}

        # Live plugin reload tears down old manager cleanly and re-binds if still available.
        plugin.on_plugins_reloaded()
        assert plugin._live_tuning is not None
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_tuning_paint_and_params_avoid_per_cell_status_lookups(qt_app, tmp_path) -> None:
    """Painting table cells and refreshing parameter rows must not poll mgr.status per cell/row."""
    window, plugin, session, _provider, mgr, _rom2 = make_window_with_syn_live(tmp_path)
    try:
        live_3d = session.table("tbl-live-3d")
        live_scalar = session.table("tbl-live-scalar")
        spec_3d = plugin.open_table_widget(live_3d.id)
        spec_params = plugin.open_params_widget(category=live_scalar.category)
        assert spec_3d is not None and spec_params is not None
        qt_app.processEvents()

        cards = window.workspace_area.canvas._cards
        card_3d = cards[spec_3d.id]
        card_params = cards[spec_params.id]
        assert isinstance(card_3d, Rom3DWidgetCard)
        assert isinstance(card_params, RomParamsWidgetCard)
        assert len(card_params._row_refs) >= 2

        status_reads = 0
        cell_reads = 0
        orig_status_prop = type(mgr).status
        orig_cell_state = mgr.cell_state

        def _counting_status(self_mgr: MockLiveTuningManager) -> LiveTuningStatus:
            nonlocal status_reads
            status_reads += 1
            assert orig_status_prop.fget is not None
            return orig_status_prop.fget(self_mgr)

        def _counting_cell_state(addr: int) -> LiveSyncState:
            nonlocal cell_reads
            cell_reads += 1
            return orig_cell_state(addr)

        with (
            mock.patch.object(type(mgr), "status", property(_counting_status)),
            mock.patch.object(mgr, "cell_state", side_effect=_counting_cell_state),
        ):
            # Off state: painting table canvas triggers zero mgr.status and zero cell_state reads.
            status_reads = 0
            cell_reads = 0
            assert_rendered_non_blank(render_to_image(card_3d.table_canvas))
            assert status_reads == 0
            assert cell_reads == 0

            # Params rebuild / refresh / sync_values_in_place read mgr.status at most once each.
            status_reads = 0
            card_params.refresh_live_state()
            assert status_reads == 1

            status_reads = 0
            card_params.sync_values_in_place()
            assert status_reads == 1

            status_reads = 0
            card_params.rebuild_list()
            assert status_reads == 1

            # Arm, edit 3D table, and disarm with revert=False -> RAM active (armed=False).
            plugin.arm_live_tuning()
            sc_3d = session.active_scaling(live_3d.id)
            assert session.write_table_cells(
                live_3d.id,
                {(0, 0): session.read_cell(live_3d.id, 0, 0) + sc_3d.fine_step()},
                label="Live 3D edit for paint check",
            )
            plugin.disarm_live_tuning(revert=False)
            qt_app.processEvents()
            assert not mgr.armed and mgr.status.locked_keep_ram
            assert card_3d.table_canvas._cell_live_state(live_3d, 0, 0) == LiveSyncState.SYNCED

            # RAM active paint still performs zero mgr.status reads while querying cell states.
            status_reads = 0
            cell_reads = 0
            assert_rendered_non_blank(render_to_image(card_3d.table_canvas))
            assert status_reads == 0
            assert cell_reads > 0
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()
