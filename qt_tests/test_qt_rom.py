"""Offscreen PySide6 tests for the ROM calibration workbench extension (#225)."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QWheelEvent
from PySide6.QtWidgets import QGroupBox, QLineEdit, QMenu

from nulz import cli
from nulz.qt_ui.rom import (
    ROM_DOCK_ID,
    ROM_MENU_ID,
    install_rom_plugin,
)
from nulz.qt_ui.rom.dialogs import (
    AxisSetupDialog,
    DefinitionManagerDialog,
    PclinkMathDialog,
    RomDiffSummaryDialog,
    RomInfoDialog,
)
from nulz.qt_ui.rom.help_popover import hide_help_popover
from nulz.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.theme import format_axis_value
from nulz.rom import DefinitionSourceEntry
from qt_tests._qt_rom_helpers import (
    SyntheticLayoutChecksumProvider,
    create_synthetic_rom_and_pack,
    ensure_qapp,
    render_to_image,
)


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qapp(["pytest-qt-rom"])


def test_rom_plugin_registers_via_extensions_and_renders_all_widgets_in_both_themes(
    qt_app, tmp_path
):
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
    try:
        plugin = install_rom_plugin(window)

        # Verify extension contract registrations.
        for type_id in ("rom3d", "rom2d", "romparams"):
            assert window.widget_registry.has(type_id)
            assert type_id in window.factory_registry._factories
        assert window.dock_registry.has(ROM_DOCK_ID)
        assert any(m.menu_id == ROM_MENU_ID for m in window.menu_registry.menus())

        # Clean boot keeps the 8-tab Demo Preset without auto-injecting ROM Tuning.
        expected_demo_tabs = [
            "Overview",
            "Fuel",
            "Ignition & Knock",
            "Boost & VVT",
            "Transient & Idle",
            "Safety & Pressures",
            "Pull & Dyno",
            "Dynamics",
        ]
        assert [t.name for t in window.workspace.tabs] == expected_demo_tabs
        assert window.is_workspace_dirty() is False

        # Register synthetic checksum provider and load synthetic nulz-json pack + ROM.
        window.plugin_host.checksums.register(SyntheticLayoutChecksumProvider())
        pack_path, rom_path = create_synthetic_rom_and_pack(tmp_path)
        plugin.load_definition_pack(pack_path)
        session = plugin.open_rom(rom_path)
        assert session.definition.rom_id.xmlid == "SYN01"
        assert "SYN01" in plugin.status_pill.text()
        assert plugin.tree_dock.tree.topLevelItemCount() > 0

        # ROM Tuning tab auto-binds its placeholder maps when a ROM opens.
        plugin.open_rom_tuning_tab()
        qt_app.processEvents()
        rom_tab = window.workspace.active_tab
        assert rom_tab is not None and rom_tab.name == "ROM Tuning"
        rt_main = next(w for w in rom_tab.widgets if w.id == "rt-3d-main")
        assert rt_main.options.get("table_id")

        # Open a 3D map, a 2D map, and focus the Parameters panel on the active tab.
        tbl3d = session.definition.table_by_name("Main Cam Target")
        assert tbl3d is not None
        tbl2d = next(t for t in session.definition.tables if t.is_2d)

        spec3d = plugin.open_table_widget(tbl3d.id)
        spec2d = plugin.open_table_widget(tbl2d.id)
        spec_params = plugin.open_params_widget()
        assert spec3d is not None and spec2d is not None and spec_params is not None

        qt_app.processEvents()
        cards = window.workspace_area.canvas._cards
        card3d = cards[spec3d.id]
        card2d = cards[spec2d.id]
        card_params = cards[spec_params.id]
        assert isinstance(card3d, Rom3DWidgetCard)
        assert isinstance(card2d, Rom2DWidgetCard)
        assert isinstance(card_params, RomParamsWidgetCard)

        # Feed live tracker points and paint in both Dark Instrument and Daylight themes.
        x_vals = [float(v) for v in session.read_axis_values(tbl3d.id, "x")]
        y_vals = [float(v) for v in session.read_axis_values(tbl3d.id, "y")]
        for i in range(5):
            plugin.tracker.observe(
                {
                    "engine_load_pct": x_vals[min(i + 1, len(x_vals) - 1)],
                    "engine_rpm": y_vals[min(i + 1, len(y_vals) - 1)],
                    "afr": 12.8,
                },
                timestamp=i * 0.2,
            )

        for theme_name in ("dark", "day"):
            window.apply_theme_name(theme_name)
            qt_app.processEvents()
            # Table view + compare modes.
            for mode in ("current", "compare", "delta", "pct_diff"):
                card3d.table_canvas.set_view_mode(mode)
                assert not render_to_image(card3d).isNull()
            # 3D Surface Persp + Iso + Edit mode.
            card3d.surface_btn.setChecked(True)
            card3d.surface_canvas.set_projection("persp")
            assert not render_to_image(card3d).isNull()
            card3d.surface_canvas.set_projection("iso")
            card3d.surface_canvas.set_interaction_mode("edit")
            assert not render_to_image(card3d).isNull()
            card3d.surface_btn.setChecked(False)
            # 2D Curve + Table and Parameters widget.
            assert not render_to_image(card2d).isNull()
            assert not render_to_image(card_params).isNull()

        # Verify ROM dialogs instantiate, preview, edit, and export cleanly.
        rev_before = session.revision
        math_dlg = PclinkMathDialog(session, tbl3d.id, [(2, 2), (2, 3)], parent=window)
        math_dlg.expr_input.setText("+1.5")
        assert math_dlg._ok_btn.isEnabled()
        math_dlg._apply_and_accept()
        assert math_dlg.applied_count == 2
        assert session.revision > rev_before
        plugin._on_rom_edited()
        assert "*2" in plugin.status_pill.text()
        assert "(2)" in window._menu_actions["rom.diff"].text()
        assert window._menu_actions["rom.undo"].isEnabled()

        # Verify reverse_y flip + global Compare View propagation.
        card3d.table_canvas.set_reverse_y(True)
        assert not render_to_image(card3d).isNull()
        card3d.table_canvas.set_reverse_y(False)
        plugin.set_compare_view("delta")
        assert card3d.table_canvas._view_mode == "delta"
        assert window._menu_actions["rom.view.delta"].isChecked()
        plugin.set_compare_view("current")

        axis_dlg = AxisSetupDialog(
            session, plugin.tracker, tbl3d.id, window.controller.catalog, parent=window
        )
        t_idx = axis_dlg.trail_len_combo.findData(48)
        assert t_idx >= 0
        axis_dlg.trail_len_combo.setCurrentIndex(t_idx)
        h_idx = axis_dlg.hit_mode_combo.findData("on_entry")
        assert h_idx >= 0
        axis_dlg.hit_mode_combo.setCurrentIndex(h_idx)
        axis_dlg._save_and_accept()
        assert plugin.tracker.trail_length == 48
        assert plugin.tracker.hit_mode == "on_entry"

        # Verify direct-typing initial_text pre-fill in PclinkMathDialog and table keyboard ops.
        prefill_dlg = PclinkMathDialog(
            session, tbl3d.id, [(0, 0)], parent=window, initial_text="*1.05"
        )
        assert prefill_dlg.expr_input.text() == "*1.05"
        assert prefill_dlg._ok_btn.isEnabled()
        prefill_dlg.close()

        typed_signals: list[str] = []
        card3d.table_canvas.math_requested.disconnect(card3d.open_math_dialog)
        card3d.table_canvas.math_requested.connect(typed_signals.append)
        try:
            card3d.table_canvas.keyPressEvent(
                QKeyEvent(
                    QKeyEvent.Type.KeyPress,
                    Qt.Key.Key_A,
                    Qt.KeyboardModifier.ControlModifier,
                )
            )
            assert len(card3d.table_canvas.selected_cells) == tbl3d.rows * tbl3d.cols
            card3d.table_canvas.keyPressEvent(
                QKeyEvent(
                    QKeyEvent.Type.KeyPress,
                    Qt.Key.Key_Asterisk,
                    Qt.KeyboardModifier.NoModifier,
                    "*",
                )
            )
            assert typed_signals == ["*"]
        finally:
            card3d.table_canvas.math_requested.disconnect(typed_signals.append)
            card3d.table_canvas.math_requested.connect(card3d.open_math_dialog)

        # Verify 3D surface zoom, camera reset, and P/E mode toggles.
        card3d.surface_btn.setChecked(True)
        orig_zoom = card3d.surface_canvas._zoom
        wheel_ev = QWheelEvent(
            QPointF(100, 100),
            QPointF(100, 100),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        card3d.surface_canvas.wheelEvent(wheel_ev)
        assert card3d.surface_canvas._zoom > orig_zoom
        card3d.surface_canvas.reset_camera()
        assert card3d.surface_canvas._zoom == card3d.surface_canvas.DEFAULT_ZOOM
        # Verify 3D surface defaults to Isometric projection and P/E toggles work.
        assert card3d.proj_btn.isChecked()
        card3d.surface_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_P, Qt.KeyboardModifier.NoModifier)
        )
        assert not card3d.proj_btn.isChecked()
        card3d.surface_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_P, Qt.KeyboardModifier.NoModifier)
        )
        assert card3d.proj_btn.isChecked()
        card3d.surface_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_E, Qt.KeyboardModifier.NoModifier)
        )
        assert card3d.edit_mode_btn.isChecked()
        card3d.surface_btn.setChecked(False)

        # Verify 2D curve multi-point selection and ArrowUp stepping.
        card2d.curve_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
        )
        assert len(card2d.curve_canvas._selected_indices) == 2
        rev_2d = session.revision
        card2d.curve_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier)
        )
        assert session.revision > rev_2d

        diff_dlg = RomDiffSummaryDialog(session, parent=window)
        assert diff_dlg.table.rowCount() >= 1

        info_dlg = RomInfoDialog(session, parent=window)
        assert info_dlg.cs_table.rowCount() >= 4
        info_dlg._verify_export_preview()
        assert "VALID" in info_dlg.cs_status.text()

        # Export modified .bin and verify checksums.
        out_bin = plugin.export_rom(tmp_path / "syn01-export.bin")
        assert out_bin.is_file()
        assert out_bin.stat().st_size == len(session.stock_bytes)

        # Verify dynamic engine/MCU identity label, hierarchical tree, current-tab opening,
        # group-scoped parameters + math input, docks, menu actions, and AxisSetupDialog lock.
        assert window.brand_label.text() == "I4-2000 / MCU32"
        assert window.brand_label.isHidden()
        rom_dock = window.dock_registry.get(ROM_DOCK_ID)
        channels_dock = window.dock_registry.get("channels")
        assert rom_dock is not None and rom_dock.side == "left"
        assert channels_dock is not None and channels_dock.side == "left"
        assert "file.demo_recording" not in window._menu_actions
        assert "file.save_preset" not in window._menu_actions
        assert "app.about" in window._menu_actions
        assert not axis_dlg.unlock_edit_check.isChecked()
        assert axis_dlg.tabs.count() == 2

        # Verify Fit and Logged Value Cross Hairs actions work from card context menus cleanly.
        menu3d = QMenu(card3d)
        card3d.extra_menu_actions(menu3d)
        for act in menu3d.actions():
            if "Fit Table" in act.text() or "Cross Hairs" in act.text():
                act.trigger()
        assert card3d._fit_to_card is True
        assert card3d.table_canvas._crosshair is False

        # Opening a scalar param creates a group-scoped parameters widget on the current tab,
        # and editing it updates in-place without collapsing expanded tree categories.
        diag_item = next(
            (
                item
                for i in range(plugin.tree_dock.tree.topLevelItemCount())
                if (item := plugin.tree_dock.tree.topLevelItem(i)) is not None
                and "Diagnostics" in item.text(0)
            ),
            None,
        )
        if diag_item is not None:
            diag_item.setExpanded(True)
        scalar_tbl = next(t for t in session.definition.tables if t.is_1d)
        scoped_spec = plugin.open_table_widget(scalar_tbl.id)
        assert scoped_spec is not None
        assert scoped_spec.type == "romparams"
        assert scoped_spec.options.get("category") == scalar_tbl.category
        qt_app.processEvents()
        scoped_card = window.workspace_area.canvas._cards[scoped_spec.id]
        assert isinstance(scoped_card, RomParamsWidgetCard)
        rev_p = session.revision
        for tid, ctrl in scoped_card._param_controls:
            if tid == scalar_tbl.id and isinstance(ctrl, QLineEdit):
                ctrl.setText("+1")
                scoped_card._commit_scalar(tid, ctrl, scalar_tbl.scaling)
                break
        assert session.revision >= rev_p
        if diag_item is not None:
            assert diag_item.isExpanded()

        # 2D & 3D card parity: click-anchored (?) help popovers and table-mode Fit toggle.
        assert card2d._table_help_text
        assert card2d._title_help_btn.toolTip() == ""
        card2d._show_table_help()
        qt_app.processEvents()
        hide_help_popover()
        assert card3d.table_canvas._y_help_btn.objectName() == "HelpBadgeBtn"
        assert card3d.table_canvas.y_axis_tooltip()
        card3d.table_canvas._show_y_axis_help()
        qt_app.processEvents()
        hide_help_popover()
        assert not card2d.fit_btn.isChecked()
        assert card2d.fit_btn.isHidden()
        card2d.view_toggle_btn.setChecked(True)
        qt_app.processEvents()
        assert not card2d.fit_btn.isHidden()

        # Opening a table on a different tab creates a widget on that tab without jumping tabs.
        primary_tab_id = window.workspace.tabs[0].id
        window.select_tab(primary_tab_id)
        qt_app.processEvents()
        new_spec = plugin.open_table_widget(tbl3d.id)
        assert new_spec is not None
        assert window.workspace.active_tab_id == primary_tab_id

        # Shared-axis badge is visible immediately in AxisSetupDialog header.
        shared_tbl = session.definition.table_by_name("Main Ignition Surface")
        assert shared_tbl is not None
        shared_dlg = AxisSetupDialog(
            session, plugin.tracker, shared_tbl.id, window.controller.catalog, parent=window
        )
        assert shared_dlg.shared_badge is not None
        assert "Shared axis" in shared_dlg.shared_badge.text()
        shared_dlg.close()

        # Mirrored table tree badge, card sync badge, and RomInfoDialog resync UI.
        mir_tbl = session.definition.table_by_name("Requested Torque Conversion")
        assert mir_tbl is not None and mir_tbl.has_mirrors
        mir_item = plugin.tree_dock._table_items[mir_tbl.id]
        assert "[2x]" in mir_item.text(0)
        mir_tip = mir_item.toolTip(0)
        assert "0x00240" in mir_tip or "0x0240" in mir_tip or "0x240" in mir_tip

        spec_mir = plugin.open_table_widget(mir_tbl.id)
        assert spec_mir is not None
        qt_app.processEvents()
        card_mir = window.workspace_area.canvas._cards[spec_mir.id]
        assert isinstance(card_mir, Rom3DWidgetCard)
        assert not card_mir.mirror_badge.isHidden()
        assert "2x Sync" in card_mir.mirror_badge.text()
        assert "240" in card_mir._mirror_help_text.upper()
        assert mir_tbl.y_axis is not None and mir_tbl.y_axis.description
        assert "Y Axis:" in card_mir._table_help_text
        assert mir_tbl.y_axis.description[:24] in card_mir._table_help_text
        y_tip = card_mir.table_canvas.y_axis_tooltip()
        assert mir_tbl.y_axis.description[:24] in y_tip
        assert f"0x{mir_tbl.y_axis.mirrors[0]:06X}" in y_tip

        # AxisSetupDialog displays synced mirror address and axis description.
        mir_axis_dlg = AxisSetupDialog(
            session, plugin.tracker, mir_tbl.id, window.controller.catalog, parent=window
        )
        group_titles = [gb.title() for gb in mir_axis_dlg.findChildren(QGroupBox)]
        assert any("synced:" in title for title in group_titles)
        mir_axis_dlg.close()

        # Corrupt one mirror byte and verify RomInfoDialog surfaces divergence and resyncs it.
        session.working[mir_tbl.mirrors[0]] ^= 0xFF
        info_dlg = RomInfoDialog(session, parent=window, on_changed=plugin._on_rom_edited)
        assert info_dlg.mirror_table is not None
        assert info_dlg.resync_mirrors_btn is not None
        assert info_dlg.resync_mirrors_btn.isEnabled()
        info_dlg._resync_mirrors()
        assert session.check_mirror_parity() == []
        assert not info_dlg.resync_mirrors_btn.isEnabled()
        info_dlg.close()

        # Axis value formatter never emits scientific notation on large ranges.
        assert format_axis_value(13000.0, 13000.0) == "13000"
        assert "e" not in format_axis_value(12500.0, 12500.0).lower()

        # Persist workspace containing ROM widgets to settings.json and verify restart re-hydration.
        window.commit_workspace(window.workspace)
        window.controller.wait_background(2.0)
    finally:
        window.shutdown()

    # Restart against the existing settings.json on disk (regression test for settings.load kwargs).
    restarted = DashboardMainWindow(plan)
    try:
        plugin2 = install_rom_plugin(restarted)
        rom_tab2 = next((t for t in restarted.workspace.tabs if t.name == "ROM Tuning"), None)
        assert rom_tab2 is not None
        assert plugin2 is not None
        restarted.select_tab(rom_tab2.id)
        qt_app.processEvents()
        restarted_cards = restarted.workspace_area.canvas._cards
        assert isinstance(restarted_cards["rt-3d-main"], Rom3DWidgetCard)
        assert isinstance(restarted_cards["rt-2d"], Rom2DWidgetCard)
        assert isinstance(restarted_cards["rt-params"], RomParamsWidgetCard)
    finally:
        restarted.shutdown()

    # Also verify startup with an existing settings.json whose workspace is null.
    legacy_settings = tmp_path / "legacy-settings.json"
    legacy_settings.write_text(
        '{"version": 2, "theme": "dark", "workspace": null}\n', encoding="utf-8"
    )
    plan_legacy = cli.parse_cli(
        ["--demo", "--no-auto-connect", "--no-log-file", "--settings", str(legacy_settings)]
    )
    assert isinstance(plan_legacy, cli.LaunchDashboard)
    win_legacy = DashboardMainWindow(plan_legacy)
    try:
        install_rom_plugin(win_legacy)
        assert [t.name for t in win_legacy.workspace.tabs] == expected_demo_tabs
        assert win_legacy.is_workspace_dirty() is False
    finally:
        win_legacy.shutdown()


def test_definition_manager_dialog_xml_float_and_settings_persistence(qt_app, tmp_path):
    """Verify DefinitionManagerDialog, XML float/geometry rendering, and restart persistence."""
    xml_path = tmp_path / "subaru_demo.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom>
    <romid>
      <xmlid>SUBBASE</xmlid>
      <memmodel>SH7058</memmodel>
      <endian>big</endian>
      <filesize>256</filesize>
    </romid>
    <table name="Boost Target" type="3D" category="Turbo//Boost" storagetype="float"
           sizex="2" sizey="2" swapxy="true" flipx="true" userlevel="2">
      <scaling units="bar" expression="x" to_byte="x" format="0.00"/>
      <scaling units="PSI" expression="x*14.50377" to_byte="x/14.50377" format="0.0"/>
      <table type="X Axis" name="TPS" storagetype="float" sizex="2">
        <scaling units="%" expression="x" to_byte="x" format="0"/>
      </table>
      <table type="Y Axis" name="RPM" storagetype="float" sizey="2">
        <scaling units="RPM" expression="x" to_byte="x" format="0"/>
      </table>
    </table>
  </rom>
  <rom base="SUBBASE">
    <romid>
      <xmlid>SUBXML1</xmlid>
      <internalidaddress>0004</internalidaddress>
      <internalidstring>SUBXML1</internalidstring>
      <make>Subaru</make>
      <model>Impreza</model>
      <checksummodule>subarudbw</checksummodule>
    </romid>
    <checksum type="subarudbw" start="0x0" end="0x100"/>
    <table name="Boost Target" storageaddress="0x0040">
      <table type="X Axis" storageaddress="0x0020"/>
      <table type="Y Axis" storageaddress="0x0030"/>
    </table>
  </rom>
</roms>
""",
        encoding="utf-8",
    )
    bin_path = tmp_path / "subxml1.bin"
    raw = bytearray(256)
    raw[0x04 : 0x04 + 7] = b"SUBXML1"
    struct.pack_into(">2f", raw, 0x20, 20.0, 80.0)
    struct.pack_into(">2f", raw, 0x30, 2000.0, 5000.0)
    struct.pack_into(">4f", raw, 0x40, 0.8, 1.0, 1.2, 1.5)
    bin_path.write_bytes(bytes(raw))

    settings_path = tmp_path / "settings.json"
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--enable-plugin",
            "subaru",
            "--settings",
            str(settings_path),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)

    json_pack, syn_rom_path = create_synthetic_rom_and_pack(tmp_path)

    window = DashboardMainWindow(plan)
    try:
        plugin = install_rom_plugin(window)
        assert "rom.def_manager" in window._menu_actions

        # Exercise DefinitionManagerDialog add (nulz-json + XML), reorder, toggle, and apply.
        dlg = DefinitionManagerDialog(plugin.def_manager, parent=window)
        dlg.add_paths([json_pack, xml_path])
        assert dlg.table.rowCount() >= 2
        # Move the newly added XML to priority #1.
        dlg.table.selectRow(dlg.table.rowCount() - 1)
        while dlg.table.currentRow() > 0:
            assert dlg.move_selected(-1)
        assert dlg.result_entries()[0].path == str(xml_path.resolve())
        assert "matchable ROM(s)" in dlg.summary_label.text()

        # Apply configured priority list to plugin (persists to settings.json).
        pack = plugin.apply_definition_sources(dlg.result_entries(), persist=True)
        dlg.close()
        assert "SUBXML1" in pack.rom_ids()
        assert "SYN01" in pack.rom_ids()
        window.controller.wait_background(2.0)

        # Auto-match the synthetic Subaru XML .bin and render 3D float widget + RomInfoDialog.
        session = plugin.open_rom(bin_path, persist=False)
        assert session.definition.rom_id.xmlid == "SUBXML1"
        boost = session.definition.table_by_name("Boost Target")
        assert boost is not None
        spec = plugin.open_table_widget(boost.id)
        assert spec is not None
        qt_app.processEvents()
        card = window.workspace_area.canvas._cards[spec.id]
        assert isinstance(card, Rom3DWidgetCard)
        assert not render_to_image(card).isNull()
        # Switch scaling to PSI and re-render cleanly.
        session.set_table_scaling(boost.id, "PSI")
        assert not render_to_image(card).isNull()

        info_dlg = RomInfoDialog(session, parent=window)
        assert "subarudbw" in info_dlg.cs_status.text()
        assert info_dlg.cs_table.rowCount() == 1
        info_dlg.close()

        # Synthetic nulz-json .bin also auto-matches across the same multi-pack manager.
        syn_session = plugin.open_rom(syn_rom_path, persist=False)
        assert syn_session.definition.rom_id.xmlid == "SYN01"
    finally:
        window.shutdown()

    # Restart window and confirm persisted definition_sources reload in priority order.
    restarted = DashboardMainWindow(plan)
    try:
        plugin2 = install_rom_plugin(restarted)
        assert plugin2.pack is not None
        assert plugin2.def_manager.entries()[0] == DefinitionSourceEntry(
            str(xml_path.resolve()), True
        )
        assert plugin2.pack.by_id("SUBXML1") is not None
        assert plugin2.pack.by_id("SYN01") is not None

        # Explicitly clearing all definition sources persists across restart.
        plugin2.apply_definition_sources((), persist=True)
        restarted.controller.wait_background(2.0)
        assert plugin2.pack is None
    finally:
        restarted.shutdown()

    cleared = DashboardMainWindow(plan)
    try:
        plugin3 = install_rom_plugin(cleared)
        assert plugin3.pack is None
        assert plugin3.def_manager.entries() == ()
    finally:
        cleared.shutdown()


def test_rom_plugin_autoloads_plugin_bundled_defs_and_respects_user_clear(
    qt_app, tmp_path, monkeypatch
):
    """Fresh profiles auto-load bundled plugin ROM defs, live-refresh on plugin install,
    and respect an explicit user clear in Definition Manager."""
    monkeypatch.delenv("NULZ_ROM_DEFS_PATH", raising=False)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    settings_path = tmp_path / "settings.json"

    def _create_bundled_plugin(target_dir: Path) -> Path:
        defs_dir = target_dir / "data" / "rom-defs"
        defs_dir.mkdir(parents=True)
        (target_dir / "plugin.toml").write_text(
            '[plugin]\nid = "acme.bundled"\nname = "Acme Bundled"\nversion = "1.0.0"\n'
            'api_version = "1.0"\nentrypoint = "entry:create_plugin"\n',
            encoding="utf-8",
        )
        (target_dir / "entry.py").write_text(
            "from nulz_studio_sdk import PluginManifest\n"
            "class _P:\n"
            "    manifest = PluginManifest(\n"
            "        plugin_id='acme.bundled', name='Acme Bundled', version='1.0.0'\n"
            "    )\n"
            "    def register_core(self, ctx):\n"
            "        pass\n"
            "def create_plugin():\n"
            "    return _P()\n",
            encoding="utf-8",
        )
        (target_dir / "data" / "pack.toml").write_text(
            '[pack]\nid = "acme.bundled"\nrom_defs = "rom-defs"\n',
            encoding="utf-8",
        )
        (defs_dir / "bnd1.romdef.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "roms": [
                        {
                            "rom_id": {
                                "xmlid": "BND1",
                                "internal_id_address": 0,
                                "internal_id_string": "BND1_MARK",
                                "ecu_id": "BND1",
                                "file_size": 64,
                            },
                            "tables": [],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return defs_dir

    rom_bin = tmp_path / "bnd1.bin"
    raw = bytearray(64)
    raw[0 : len(b"BND1_MARK")] = b"BND1_MARK"
    rom_bin.write_bytes(bytes(raw))

    # 1) Start with empty plugins_dir -> no definitions loaded yet.
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(settings_path),
            "--plugin-dir",
            str(plugins_dir),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        plugin = install_rom_plugin(window)
        assert plugin.pack is None
        assert not window.controller.settings.definition_sources_configured

        # 2) Install plugin into plugins_dir and trigger live reload -> auto-loads bundled defs.
        defs_dir = _create_bundled_plugin(plugins_dir / "acme_bundled")
        window._reload_plugins_live((), ())
        assert plugin.pack is not None
        assert any(r.rom_id.xmlid == "BND1" for r in plugin.pack.roms)
        assert not window.controller.settings.definition_sources_configured
        sess = plugin.open_rom(rom_bin, persist=False, interactive=False)
        assert sess.definition.rom_id.xmlid == "BND1"

        # 3) User explicitly clears Definition Manager -> persisted empty & respected on reload.
        plugin.apply_definition_sources((), persist=True)
        assert plugin.pack is None
        assert window.controller.settings.definition_sources_configured is True
        window._reload_plugins_live((), ())
        assert plugin.pack is None

        # 4) DefinitionManagerDialog's Add Default Pack button can re-add bundled plugin defs
        #    and renders human-readable pack name, Origin column, and full resolved path tooltips.
        local_dir = tmp_path / "local-defs-folder"
        local_dir.mkdir()
        (local_dir / "local1.romdef.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "roms": [
                        {
                            "rom_id": {
                                "xmlid": "LOC1",
                                "internal_id_address": 0,
                                "internal_id_string": "LOC1",
                                "ecu_id": "LOC1",
                                "file_size": 64,
                            },
                            "tables": [],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        local_file = tmp_path / "local_single.json"
        local_file.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "Local Named Pack",
                    "roms": [
                        {
                            "rom_id": {
                                "xmlid": "LOC2",
                                "internal_id_address": 0,
                                "internal_id_string": "LOC2",
                                "ecu_id": "LOC2",
                                "file_size": 64,
                            },
                            "tables": [],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        dlg = DefinitionManagerDialog(
            plugin.def_manager,
            default_packs_provider=plugin._default_definition_candidates,
            parent=window,
        )
        try:
            headers = [
                dlg.table.horizontalHeaderItem(c).text()
                for c in range(dlg.table.columnCount())
                if dlg.table.horizontalHeaderItem(c) is not None
            ]
            assert headers == ["Priority", "Source", "Origin", "Format", "ROMs", "Status"]
            assert dlg.add_default_btn.isEnabled()
            dlg._add_default_pack()
            assert len(dlg.result_entries()) == 1
            assert Path(dlg.result_entries()[0].path).resolve() == defs_dir.resolve()
            assert not dlg.add_default_btn.isEnabled()

            # Plugin-provided rom-defs renders human-readable pack name & Plugin origin.
            src0 = dlg.table.item(0, 1)
            org0 = dlg.table.item(0, 2)
            assert src0 is not None and org0 is not None
            assert src0.text() == "Acme Bundled ROM Definitions"
            assert src0.text() != "rom-defs"
            assert org0.text() == "Plugin: Acme Bundled v1.0.0"
            assert src0.toolTip() == str(defs_dir.resolve())
            assert org0.toolTip() == str(defs_dir.resolve())

            # Add local folder & named local file and check their Source, Origin, and tooltips.
            dlg.add_paths([local_dir, local_file])
            src1, org1 = dlg.table.item(1, 1), dlg.table.item(1, 2)
            src2, org2 = dlg.table.item(2, 1), dlg.table.item(2, 2)
            assert src1 is not None and org1 is not None
            assert src2 is not None and org2 is not None
            assert src1.text() == "local-defs-folder"
            assert org1.text() == "Local folder"
            assert src1.toolTip() == str(local_dir.resolve())
            assert src2.text() == "Local Named Pack"
            assert org2.text() == "Local file"
            assert src2.toolTip() == str(local_file.resolve())

            # Default dialog geometry keeps both Origin and Source readable without crushing Source.
            dlg.show()
            qt_app.processEvents()
            assert dlg.width() >= 960
            assert 110 <= dlg.table.columnWidth(2) <= 300
            assert dlg.table.columnWidth(1) >= 220
        finally:
            dlg.close()
    finally:
        window.shutdown()

    # 5) Fresh clean profile with plugin already installed -> auto-loads at startup.
    fresh_settings = tmp_path / "fresh-settings.json"
    plan2 = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(fresh_settings),
            "--plugin-dir",
            str(plugins_dir),
        ]
    )
    assert isinstance(plan2, cli.LaunchDashboard)
    window2 = DashboardMainWindow(plan2)
    try:
        plugin2 = install_rom_plugin(window2)
        assert plugin2.pack is not None
        assert any(r.rom_id.xmlid == "BND1" for r in plugin2.pack.roms)
        sess2 = plugin2.open_rom(rom_bin, persist=False, interactive=False)
        assert sess2.definition.rom_id.xmlid == "BND1"
    finally:
        window2.shutdown()
