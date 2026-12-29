"""Qt offscreen tests for ROM card display option persistence, defaults, and live MCP sync."""

from __future__ import annotations

import json
import struct
from dataclasses import replace as dc_replace
from typing import TYPE_CHECKING, Any, cast

from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge
from nulz.qt_ui.dialogs.widget_editor import WidgetEditorDialog
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.card_2d import Rom2DWidgetCard
from nulz.qt_ui.rom.card_3d import Rom3DWidgetCard
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom.engine import RomSession
from nulz.rom.models import AxisDef, RomDefinition, RomIdDef, TableDef
from nulz.rom.scaling import ScalingDef
from nulz.workspace import WidgetSpec, Workspace
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

if TYPE_CHECKING:
    from pathlib import Path


def _make_rom_session_for_card_options() -> tuple[RomSession, TableDef, TableDef, TableDef]:
    image = bytearray(0x4000)
    image[0:6] = b"OPT130"
    # 3D Ignition table (3x3) @ 0x1000, X axis @ 0x1100, Y axis @ 0x1120
    struct.pack_into(">9H", image, 0x1000, 10, 14, 18, 12, 16, 20, 14, 18, 22)
    struct.pack_into(">3H", image, 0x1100, 1000, 2500, 4500)
    struct.pack_into(">3H", image, 0x1120, 20, 60, 100)
    # 2D Continuous Curve (4 pts) @ 0x2000, X axis @ 0x2100
    struct.pack_into(">4H", image, 0x2000, 100, 130, 165, 195)
    struct.pack_into(">4H", image, 0x2100, 1000, 2500, 4000, 6000)
    # 2D Discrete Gear Table (4 pts) @ 0x3000 with static string X labels
    struct.pack_into(">4H", image, 0x3000, 180, 210, 230, 240)

    sc_deg = ScalingDef(name="deg", units="deg", expression="x*0.5", to_raw="x*2")
    sc_pct = ScalingDef(name="pct", units="%", expression="x*0.5", to_raw="x*2")
    sc_rpm = ScalingDef(name="rpm", units="RPM", expression="x*1", to_raw="x*1")
    sc_load = ScalingDef(name="load", units="g/rev", expression="x*0.02", to_raw="x*50")

    tbl_3d = TableDef(
        id="ign_3d",
        name="Ignition Map 3D",
        category="Ignition",
        description="",
        type="3D",
        address=0x1000,
        storage_type="uint16",
        endian="big",
        size_x=3,
        size_y=3,
        scaling=sc_deg,
        x_axis=AxisDef(
            kind="rom",
            name="RPM",
            address=0x1100,
            storage_type="uint16",
            endian="big",
            length=3,
            scaling=sc_rpm,
            static_values=None,
        ),
        y_axis=AxisDef(
            kind="rom",
            name="Load",
            address=0x1120,
            storage_type="uint16",
            endian="big",
            length=3,
            scaling=sc_load,
            static_values=None,
        ),
    )
    tbl_2d_cont = TableDef(
        id="maf_2d",
        name="Continuous Curve 2D",
        category="Fuel",
        description="",
        type="2D",
        address=0x2000,
        storage_type="uint16",
        endian="big",
        size_x=4,
        size_y=1,
        scaling=sc_pct,
        x_axis=AxisDef(
            kind="rom",
            name="RPM",
            address=0x2100,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=sc_rpm,
            static_values=None,
        ),
    )
    tbl_2d_disc = TableDef(
        id="gear_2d",
        name="Gear Boost Limit 2D",
        category="Boost",
        description="",
        type="2D",
        address=0x3000,
        storage_type="uint16",
        endian="big",
        size_x=4,
        size_y=1,
        scaling=sc_pct,
        x_axis=AxisDef(
            kind="static",
            name="Gear",
            address=None,
            storage_type=None,
            endian="big",
            length=4,
            scaling=ScalingDef(),
            static_values=("1st", "2nd", "3rd", "4th"),
        ),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="OPT130",
            internal_id_address=0,
            internal_id_string="OPT130",
            file_size=len(image),
        ),
        checksum_layout=None,
        tables=(tbl_3d, tbl_2d_cont, tbl_2d_disc),
    )
    return RomSession(rom_def, bytes(image)), tbl_3d, tbl_2d_cont, tbl_2d_disc


def _mcp_call(server: DashboardMcpServer, name: str, args: dict[str, Any]) -> dict[str, Any]:
    resp = server.protocol.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
    )
    assert isinstance(resp, dict)
    assert resp["result"]["isError"] is False, resp
    return json.loads(resp["result"]["content"][0]["text"])


def test_rom2d_discrete_default_ui_persistence_and_mcp_live_sync(tmp_path: Path) -> None:
    app = ensure_qt_app()
    session, tbl_3d, tbl_2d_cont, tbl_2d_disc = _make_rom_session_for_card_options()
    plan = make_plan(tmp_path)
    win = DashboardMainWindow(plan)
    plugin = install_rom_plugin(win)
    bridge = QtWorkbenchBridge(win)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "mcp_cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    try:
        plugin.session = session
        win.resize(1360, 820)
        win.show()
        app.processEvents()

        # 1. Discrete-axis 2D table defaults to Table view when display_mode is unset;
        #    continuous-axis 2D table defaults to Curve view.
        spec_disc = plugin.open_table_widget(tbl_2d_disc.id)
        spec_cont = plugin.open_table_widget(tbl_2d_cont.id)
        spec_3d = plugin.open_table_widget(tbl_3d.id)
        assert spec_disc is not None and spec_cont is not None and spec_3d is not None
        app.processEvents()

        canvas = win.workspace_area.canvas
        card_disc = cast("Rom2DWidgetCard", canvas.card(spec_disc.id))
        card_cont = cast("Rom2DWidgetCard", canvas.card(spec_cont.id))
        card_3d = cast("Rom3DWidgetCard", canvas.card(spec_3d.id))

        assert card_disc.view_toggle_btn.isChecked() is True
        assert card_disc.stack.currentIndex() == 1
        assert not card_disc.fit_btn.isHidden()
        assert "display_mode" not in card_disc.spec.options

        assert card_cont.view_toggle_btn.isChecked() is False
        assert card_cont.stack.currentIndex() == 0
        assert card_cont.fit_btn.isHidden()

        # 2. UI toggles persist into workspace options for both rom2d and rom3d.
        card_disc.view_toggle_btn.click()  # Table -> Curve (explicit override)
        card_disc.live_btn.click()  # Crosshair True -> False
        card_cont.view_toggle_btn.click()  # Curve -> Table
        card_cont.fit_btn.click()  # Fit False -> True

        card_3d.heat_btn.click()  # Heat True -> False
        card_3d.cross_btn.click()  # Cross True -> False
        card_3d.trail_btn.click()  # Trail True -> False
        card_3d.hits_btn.click()  # Hits -> Log Avg ('avg')
        card_3d.fit_btn.click()  # Fit False -> True
        card_3d.surface_btn.click()  # Table -> 3D Surface
        app.processEvents()

        ws_json = win.workspace.to_json()
        ws_reloaded = Workspace.from_json(ws_json, registry=win.widget_registry)
        active_tab = ws_reloaded.active_tab
        assert active_tab is not None
        by_id = {w.id: w for w in active_tab.widgets}

        assert by_id[spec_disc.id].options["display_mode"] == "curve"
        assert by_id[spec_disc.id].options["crosshair"] is False
        assert by_id[spec_cont.id].options["display_mode"] == "table"
        assert by_id[spec_cont.id].options["fit_to_card"] is True
        assert by_id[spec_3d.id].options == {
            "table_id": tbl_3d.id,
            "heatmap": False,
            "crosshair": False,
            "trail": False,
            "cell_overlay": "avg",
            "fit_to_card": True,
            "display_mode": "surface",
        }

        # 3. Widget recreation from serialized workspace preserves all rom2d & rom3d states.
        fresh_card_disc = Rom2DWidgetCard(
            by_id[spec_disc.id],
            get_session=lambda: plugin.session,
            get_tracker=lambda: plugin.tracker,
            get_catalog=lambda: win.controller.catalog,
            on_rom_edited=lambda: None,
        )
        fresh_card_3d = Rom3DWidgetCard(
            by_id[spec_3d.id],
            get_session=lambda: plugin.session,
            get_tracker=lambda: plugin.tracker,
            get_catalog=lambda: win.controller.catalog,
            on_rom_edited=lambda: None,
        )
        try:
            assert fresh_card_disc.view_toggle_btn.isChecked() is False
            assert fresh_card_disc.stack.currentIndex() == 0
            assert fresh_card_disc.live_btn.isChecked() is False
            assert fresh_card_disc.table_canvas.crosshair_enabled is False

            assert fresh_card_3d.surface_btn.isChecked() is True
            assert fresh_card_3d.stack.currentIndex() == 1
            assert fresh_card_3d.heat_btn.isChecked() is False
            assert fresh_card_3d.table_canvas.gradient_enabled is False
            assert fresh_card_3d.cross_btn.isChecked() is False
            assert fresh_card_3d.table_canvas.crosshair_enabled is False
            assert fresh_card_3d.trail_btn.isChecked() is False
            assert fresh_card_3d.table_canvas.snake_trail_enabled is False
            assert fresh_card_3d.table_canvas.hit_mode == "avg"
            assert fresh_card_3d.hits_btn.text() == "Log Avg"
            assert fresh_card_3d.fit_btn.isChecked() is True
            assert fresh_card_3d.fit_btn.isHidden() is True
        finally:
            fresh_card_disc.close()
            fresh_card_3d.close()

        # 4. Live MCP manage_widgets update syncs existing Qt cards immediately.
        _mcp_call(
            server,
            "manage_widgets",
            {
                "action": "update",
                "widget_id": spec_3d.id,
                "options": {
                    "display_mode": "table",
                    "heatmap": True,
                    "crosshair": True,
                    "trail": True,
                    "cell_overlay": "off",
                    "fit_to_card": False,
                },
            },
        )
        _mcp_call(
            server,
            "manage_widgets",
            {
                "action": "update",
                "widget_id": spec_disc.id,
                "options": {"display_mode": None, "crosshair": True},
            },
        )
        app.processEvents()

        assert card_3d.surface_btn.isChecked() is False
        assert card_3d.stack.currentIndex() == 0
        assert card_3d.heat_btn.isChecked() is True
        assert card_3d.cross_btn.isChecked() is True
        assert card_3d.trail_btn.isChecked() is True
        assert card_3d.table_canvas.hit_mode == "off"
        assert card_3d.hits_btn.text() == "Hits:Off"
        assert card_3d.fit_btn.isChecked() is False
        assert not card_3d.fit_btn.isHidden()

        # Clearing display_mode on discrete 2D table restores automatic Table default live.
        assert card_disc.view_toggle_btn.isChecked() is True
        assert card_disc.stack.currentIndex() == 1
        assert card_disc.live_btn.isChecked() is True

        # 5. WidgetEditorDialog preserves rom3d/rom2d display options when editing title,
        # including when no ROM or a different ROM is open.
        catalog = win.controller.catalog
        assert catalog is not None
        dlg = WidgetEditorDialog(
            widget=by_id[spec_3d.id],
            catalog=catalog,
            widget_registry=win.widget_registry,
            colors={},
            theme=win.theme,
            rom_tables=[(tbl_3d.id, tbl_3d.name, tbl_3d.type)],
            parent=win,
        )
        try:
            dlg.title_edit.setText("Renamed 3D")
            dlg._on_save()
            assert dlg.result_spec is not None
            assert dlg.result_spec.title == "Renamed 3D"
            assert dlg.result_spec.options == by_id[spec_3d.id].options
        finally:
            dlg.close()

        saved_2d = WidgetSpec(
            id="w-2d-offline",
            type="rom2d",
            title="Offline 2D",
            ids=(),
            x=0,
            y=0,
            w=10,
            h=6,
            options={
                "table_id": "fuel_1d",
                "display_mode": "table",
                "crosshair": False,
                "fit_to_card": True,
            },
        )
        for rom_tables in ((), [("other_tbl", "Other 2D", "2D")]):
            dlg_offline = WidgetEditorDialog(
                widget=saved_2d,
                catalog=catalog,
                widget_registry=win.widget_registry,
                colors={},
                theme=win.theme,
                rom_tables=rom_tables,
                parent=win,
            )
            try:
                dlg_offline.title_edit.setText("Still Offline 2D")
                dlg_offline._on_save()
                assert dlg_offline.result_spec is not None
                assert dlg_offline.result_spec.options == saved_2d.options
            finally:
                dlg_offline.close()

        # Explicitly choosing another 2D table resets display_mode so the new table auto-selects.
        dlg_switch = WidgetEditorDialog(
            widget=saved_2d,
            catalog=catalog,
            widget_registry=win.widget_registry,
            colors={},
            theme=win.theme,
            rom_tables=[("other_tbl", "Other 2D", "2D")],
            parent=win,
        )
        try:
            other_idx = dlg_switch.rom_table_combo.findData("other_tbl")
            assert other_idx >= 0
            dlg_switch.rom_table_combo.setCurrentIndex(other_idx)
            dlg_switch._on_save()
            assert dlg_switch.result_spec is not None
            assert dlg_switch.result_spec.options == {
                "table_id": "other_tbl",
                "crosshair": False,
                "fit_to_card": True,
            }
        finally:
            dlg_switch.close()

        # rom2d without table_id preserves display_mode when saved without a ROM.
        unbound_2d = dc_replace(saved_2d, id="w-2d-unbound", options={"display_mode": "table"})
        dlg_unbound = WidgetEditorDialog(
            widget=unbound_2d,
            catalog=catalog,
            widget_registry=win.widget_registry,
            colors={},
            theme=win.theme,
            rom_tables=(),
            parent=win,
        )
        try:
            dlg_unbound._on_save()
            assert dlg_unbound.result_spec is not None
            assert dlg_unbound.result_spec.options == {"table_id": "", "display_mode": "table"}
        finally:
            dlg_unbound.close()

        # 6. Late ROM session load flips unset discrete-axis rom2d from Curve to Table cleanly.
        plugin.session = None
        late_spec = dc_replace(spec_disc, id="w-late-disc", options={"table_id": tbl_2d_disc.id})
        late_card = Rom2DWidgetCard(
            late_spec,
            get_session=lambda: plugin.session,
            get_tracker=lambda: plugin.tracker,
            get_catalog=lambda: win.controller.catalog,
            on_rom_edited=lambda: None,
        )
        try:
            assert late_card.stack.currentIndex() == 0
            plugin.session = session
            late_card.refresh_from_session()
            assert late_card.stack.currentIndex() == 1
            assert late_card.view_toggle_btn.isChecked() is True
            assert "display_mode" not in late_card.spec.options
        finally:
            late_card.close()
    finally:
        server.stop()
        win.shutdown()
        win.deleteLater()
        app.processEvents()
