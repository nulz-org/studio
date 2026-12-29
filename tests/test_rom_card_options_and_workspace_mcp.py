"""Toolkit-free tests for ROM card options, 2D X-axis metadata, and workspace MCP tools."""

from __future__ import annotations

import json
import struct
from typing import TYPE_CHECKING, Any

import pytest

from nulz.controller import DashboardController
from nulz.extensions import WidgetTypeSpec
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.rom.card_options import (
    is_discrete_axis,
    is_discrete_x_axis,
    sanitize_rom2d_options,
    sanitize_rom3d_options,
    validate_rom_card_options,
)
from nulz.rom.engine import RomSession
from nulz.rom.models import AxisDef, RomDefinition, RomIdDef, SwitchStateDef, TableDef
from nulz.rom.scaling import ScalingDef
from nulz.rom.tracker import RomLiveTracker
from nulz.workspace import GRID_COLS, GRID_MAX_COLS, TabSpec, WidgetSpec, Workspace

if TYPE_CHECKING:
    from pathlib import Path


def _call_raw(server: DashboardMcpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    resp = server.protocol.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert isinstance(resp, dict)
    return resp["result"]


def _call_json(server: DashboardMcpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    res = _call_raw(server, name, arguments)
    assert res["isError"] is False, res
    return json.loads(res["content"][0]["text"])


def _register_rom_widgets(ctrl: DashboardController) -> None:
    for spec in (
        WidgetTypeSpec(
            type_id="rom3d",
            label="ROM 3D Map",
            category="calibration",
            default_w=14,
            default_h=10,
            min_w=8,
            min_h=6,
            validate_options=sanitize_rom3d_options,
        ),
        WidgetTypeSpec(
            type_id="rom2d",
            label="ROM 2D Map",
            category="calibration",
            default_w=12,
            default_h=7,
            min_w=6,
            min_h=5,
            validate_options=sanitize_rom2d_options,
        ),
        WidgetTypeSpec(
            type_id="romparams",
            label="ROM Parameters",
            category="calibration",
            default_w=10,
            default_h=9,
            min_w=6,
            min_h=5,
        ),
    ):
        ctrl.plugin_host.widgets.register(spec, replace=True)


def _make_mixed_rom_session() -> RomSession:
    image = bytearray(0x400)
    image[0:6] = b"AXM130"
    struct.pack_into(">4H", image, 0x040, 100, 120, 140, 160)
    struct.pack_into(">4H", image, 0x060, 10, 20, 30, 40)
    struct.pack_into(">4H", image, 0x080, 20, 40, 60, 80)
    struct.pack_into(">3H", image, 0x0A0, 15, 25, 35)
    struct.pack_into(">4H", image, 0x0C0, 1000, 2000, 3000, 4000)
    struct.pack_into(">2H", image, 0x0E0, 50, 100)
    image[0x100] = 7
    image[0x110] = 0x01

    sc_pct = ScalingDef(name="pct", units="%", expression="x*0.5", to_raw="x*2")
    sc_kmh = ScalingDef(name="kmh", units="km/h", expression="x*1", to_raw="x*1")
    sc_mph = ScalingDef(name="mph", units="mph", expression="x*0.621371", to_raw="x/0.621371")
    sc_rpm = ScalingDef(name="rpm", units="RPM", expression="x*1", to_raw="x*1")

    tbl_gear_2d = TableDef(
        id="gear_limit_2d",
        name="Gear Boost Limit",
        category="Boost",
        description="",
        type="2D",
        address=0x040,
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
            scaling=ScalingDef(units=""),
            static_values=("1st", "2nd", "3rd", "4th"),
        ),
    )
    tbl_rom_2d = TableDef(
        id="speed_comp_2d",
        name="Speed Compensation",
        category="Fuel",
        description="",
        type="2D",
        address=0x060,
        storage_type="uint16",
        endian="big",
        size_x=4,
        size_y=1,
        scaling=sc_pct,
        x_axis=AxisDef(
            kind="rom",
            name="Vehicle Speed",
            address=0x080,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=sc_kmh,
            scalings=(sc_kmh, sc_mph),
            static_values=None,
        ),
    )
    tbl_static_num_2d = TableDef(
        id="rpm_static_2d",
        name="Static RPM Curve",
        category="Ignition",
        description="",
        type="2D",
        address=0x0A0,
        storage_type="uint16",
        endian="big",
        size_x=3,
        size_y=1,
        scaling=sc_pct,
        x_axis=AxisDef(
            kind="static",
            name="RPM",
            address=None,
            storage_type=None,
            endian="big",
            length=3,
            scaling=sc_rpm,
            static_values=(1000.0, 2000.0, 3000.0),
        ),
    )
    tbl_no_axis_2d = TableDef(
        id="no_axis_2d",
        name="Unlabeled 2D",
        category="Misc",
        description="",
        type="2D",
        address=0x0E0,
        storage_type="uint16",
        endian="big",
        size_x=2,
        size_y=1,
        scaling=sc_pct,
        x_axis=None,
    )
    tbl_3d = TableDef(
        id="ign_3d",
        name="Main Ignition",
        category="Ignition",
        description="",
        type="3D",
        address=0x040,
        storage_type="uint16",
        endian="big",
        size_x=2,
        size_y=2,
        scaling=sc_pct,
        x_axis=AxisDef(
            kind="rom",
            name="RPM",
            address=0x0C0,
            storage_type="uint16",
            endian="big",
            length=2,
            scaling=sc_rpm,
            static_values=None,
        ),
    )
    tbl_1d = TableDef(
        id="idle_rpm_1d",
        name="Target Idle RPM",
        category="Idle",
        description="",
        type="1D",
        address=0x100,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        scaling=sc_rpm,
    )
    tbl_sw = TableDef(
        id="flag_sw",
        name="Feature Switch",
        category="Flags",
        description="",
        type="Switch",
        address=0x110,
        storage_type="bloblist",
        endian="big",
        size_x=1,
        size_y=1,
        states=(
            SwitchStateDef(name="Disabled", data=b"\x00"),
            SwitchStateDef(name="Enabled", data=b"\x01"),
        ),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="AXM130",
            internal_id_address=0,
            internal_id_string="AXM130",
            file_size=len(image),
        ),
        checksum_layout=None,
        tables=(
            tbl_gear_2d,
            tbl_rom_2d,
            tbl_static_num_2d,
            tbl_no_axis_2d,
            tbl_3d,
            tbl_1d,
            tbl_sw,
        ),
    )
    return RomSession(rom_def, bytes(image))


def test_discrete_axis_classification_and_option_sanitization() -> None:
    def _static_ax(vals: tuple[Any, ...] | None) -> AxisDef:
        return AxisDef(
            kind="static",
            name="X",
            address=None,
            storage_type=None,
            endian="big",
            length=len(vals) if vals is not None else 0,
            scaling=ScalingDef(),
            static_values=vals,
        )

    assert is_discrete_axis(None) is False
    assert is_discrete_axis(_static_ax(None)) is False
    assert is_discrete_axis(_static_ax(())) is False
    assert is_discrete_axis(_static_ax((1000.0, 2000.0, 3000.0))) is False
    assert is_discrete_axis(_static_ax(("100", "200"))) is False
    assert is_discrete_axis(_static_ax(("1st", "2nd", "3rd"))) is True
    assert is_discrete_axis(_static_ax(("Above", "Below"))) is True
    assert is_discrete_axis(_static_ax(("R", 1.0, 2.0, 3.0))) is True
    assert is_discrete_axis(_static_ax(("Bit 0", "Bit 1"))) is True
    assert is_discrete_axis(_static_ax(("NaN", "1"))) is True
    assert is_discrete_x_axis(None) is False

    rom_ax = AxisDef(
        kind="rom",
        name="RPM",
        address=0x10,
        storage_type="uint16",
        endian="big",
        length=4,
        scaling=ScalingDef(units="RPM"),
        static_values=None,
    )
    assert is_discrete_axis(rom_ax) is False

    assert sanitize_rom2d_options({"table_id": "t1"}) == {"table_id": "t1"}
    assert sanitize_rom2d_options(
        {
            "table_id": "t1",
            "display_mode": " TABLE ",
            "fit_to_card": 1,
            "crosshair": 0,
            "collapsed": 1,
            "expanded_h": 7,
        }
    ) == {
        "table_id": "t1",
        "display_mode": "table",
        "fit_to_card": True,
        "crosshair": False,
        "collapsed": True,
        "expanded_h": 7,
    }
    assert sanitize_rom2d_options({"table_id": "t1", "display_mode": "bogus"}) == {"table_id": "t1"}

    assert sanitize_rom3d_options(
        {
            "table_id": "t3",
            "display_mode": "SURFACE",
            "fit_to_card": True,
            "heatmap": False,
            "crosshair": False,
            "trail": False,
            "cell_overlay": "AVG",
        }
    ) == {
        "table_id": "t3",
        "display_mode": "surface",
        "fit_to_card": True,
        "heatmap": False,
        "crosshair": False,
        "trail": False,
        "cell_overlay": "avg",
    }
    assert sanitize_rom3d_options(
        {"table_id": "t3", "display_mode": "bad", "cell_overlay": "bad"}
    ) == {"table_id": "t3"}

    assert validate_rom_card_options("rom2d", {"display_mode": None}) == {}
    assert validate_rom_card_options(
        "rom3d", {"cell_overlay": None, "display_mode": "surface"}
    ) == {"display_mode": "surface"}
    with pytest.raises(ValueError, match="display_mode"):
        validate_rom_card_options("rom2d", {"display_mode": "surface"})
    with pytest.raises(ValueError, match="cell_overlay"):
        validate_rom_card_options("rom3d", {"cell_overlay": "bogus"})
    with pytest.raises(ValueError, match="boolean"):
        validate_rom_card_options("rom3d", {"heatmap": "yes"})


def test_list_rom_tables_exposes_2d_x_axis_metadata(tmp_path) -> None:
    session = _make_mixed_rom_session()
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    bridge = HeadlessWorkbenchBridge(
        ctrl,
        rom_session=session,
        rom_tracker=RomLiveTracker(session),
        artifacts_dir=tmp_path / "artifacts",
    )
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    try:
        listing = _call_json(server, "list_rom_tables", {})
        by_id = {row["id"]: row for row in listing["tables"]}

        assert by_id["gear_limit_2d"]["x_axis_discrete"] is True
        assert by_id["gear_limit_2d"]["x_axis_kind"] == "static"
        assert by_id["gear_limit_2d"]["x_axis_unit"] == ""

        assert by_id["speed_comp_2d"]["x_axis_discrete"] is False
        assert by_id["speed_comp_2d"]["x_axis_kind"] == "rom"
        assert by_id["speed_comp_2d"]["x_axis_unit"] == "km/h"

        assert by_id["rpm_static_2d"]["x_axis_discrete"] is False
        assert by_id["rpm_static_2d"]["x_axis_kind"] == "static"
        assert by_id["rpm_static_2d"]["x_axis_unit"] == "RPM"

        assert by_id["no_axis_2d"]["x_axis_discrete"] is False
        assert by_id["no_axis_2d"]["x_axis_kind"] is None
        assert by_id["no_axis_2d"]["x_axis_unit"] == ""

        assert by_id["ign_3d"]["x_axis_discrete"] is False
        assert by_id["ign_3d"]["x_axis_kind"] == "rom"
        assert by_id["ign_3d"]["x_axis_unit"] == "RPM"

        assert "x_axis_discrete" not in by_id["idle_rpm_1d"]
        assert "x_axis_discrete" not in by_id["flag_sw"]

        # Switching active X-axis unit is reflected immediately in list_rom_tables.
        session.set_axis_scaling("speed_comp_2d", "x", 1)
        listing_mph = _call_json(server, "list_rom_tables", {"kind": "2D"})
        by_id_mph = {row["id"]: row for row in listing_mph["tables"]}
        assert by_id_mph["speed_comp_2d"]["x_axis_unit"] == "mph"
    finally:
        server.stop()
        ctrl.close()


def test_manage_widgets_rom_options_strict_batch_replace_layout_and_wide_grid(tmp_path) -> None:
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    _register_rom_widgets(ctrl)
    tab1 = TabSpec(
        id="tab-main",
        name="Main",
        widgets=(
            WidgetSpec(
                id="w-left",
                type="rom2d",
                title="Speed Comp",
                ids=(),
                x=0,
                y=0,
                w=12,
                h=7,
                options={"table_id": "speed_comp_2d"},
            ),
        ),
    )
    tab2 = TabSpec(
        id="tab-wide",
        name="Wide Tab",
        widgets=(
            WidgetSpec(
                id="w-wide-1",
                type="rom3d",
                title="Ign 3D",
                ids=(),
                x=0,
                y=0,
                w=14,
                h=10,
                options={"table_id": "ign_3d"},
            ),
            WidgetSpec(
                id="w-wide-2",
                type="note",
                title="Notes",
                ids=(),
                x=28,
                y=0,
                w=14,
                h=8,
                options={
                    "markdown": "Wide note",
                    "images": [
                        {
                            "id": "img-1",
                            "name": "a.png",
                            "mime": "image/png",
                            "data_b64": "QUJDRA==",
                        }
                    ],
                },
            ),
        ),
    )
    ws = Workspace(
        active_tab_id=tab1.id,
        tabs=(tab1, tab2),
        colors={"rpm": "#00ff00"},
    )
    bridge = HeadlessWorkbenchBridge(ctrl, workspace=ws, artifacts_dir=tmp_path / "artifacts")
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    try:
        # 1. ROM display options round-trip via add + update + workspace JSON + rect feedback.
        added_3d = _call_json(
            server,
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab1.id,
                "type": "rom3d",
                "title": "Main Ign",
                "x": 12,
                "y": 0,
                "w": 14,
                "h": 10,
                "strict_position": True,
                "options": {
                    "table_id": "ign_3d",
                    "display_mode": "surface",
                    "fit_to_card": True,
                    "heatmap": False,
                    "crosshair": False,
                    "trail": False,
                    "cell_overlay": "avg",
                },
            },
        )
        assert added_3d["rect"] == {"x": 12, "y": 0, "w": 14, "h": 10}
        upd_2d = _call_json(
            server,
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab1.id,
                "widget_id": "w-left",
                "x": 0,
                "y": 0,
                "w": 12,
                "h": 8,
                "options": {"display_mode": "table", "fit_to_card": True, "crosshair": False},
            },
        )
        assert upd_2d["rect"] == {"x": 0, "y": 0, "w": 12, "h": 8}

        roundtripped = Workspace.from_json(
            bridge.workspace().to_json(), registry=ctrl.plugin_host.widgets
        )
        rt_tab1 = next(t for t in roundtripped.tabs if t.id == tab1.id)
        rt_2d = next(w for w in rt_tab1.widgets if w.id == "w-left")
        rt_3d = next(w for w in rt_tab1.widgets if w.id == added_3d["widget_id"])
        assert rt_2d.options == {
            "table_id": "speed_comp_2d",
            "display_mode": "table",
            "fit_to_card": True,
            "crosshair": False,
        }
        assert rt_3d.options == {
            "table_id": "ign_3d",
            "display_mode": "surface",
            "fit_to_card": True,
            "heatmap": False,
            "crosshair": False,
            "trail": False,
            "cell_overlay": "avg",
        }

        # Clearing display_mode with None restores unset auto behavior.
        _call_json(
            server,
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab1.id,
                "widget_id": "w-left",
                "options": {"display_mode": None},
            },
        )
        cur_2d = next(w for w in bridge.workspace().tabs[0].widgets if w.id == "w-left")
        assert "display_mode" not in cur_2d.options

        # Invalid ROM options fail cleanly without mutating workspace.
        bad_opt = _call_raw(
            server,
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab1.id,
                "widget_id": added_3d["widget_id"],
                "options": {"cell_overlay": "invalid"},
            },
        )
        assert bad_opt["isError"] is True
        assert "validation_error" in bad_opt["content"][0]["text"]

        # 2. strict_position=True rejects colliding add instead of silently relocating.
        before_strict = bridge.workspace()
        err_overlap = _call_raw(
            server,
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab1.id,
                "type": "rom2d",
                "x": 0,
                "y": 0,
                "w": 12,
                "h": 5,
                "strict_position": True,
                "options": {"table_id": "gear_limit_2d"},
            },
        )
        assert err_overlap["isError"] is True
        assert "overlap" in err_overlap["content"][0]["text"].lower()
        assert bridge.workspace() == before_strict

        # 3. Deferred end-of-batch validation with strict_position=True:
        #    add at (0, 0) while moving existing w-left to (0, 6) succeeds deterministically.
        batch_ok = _call_json(
            server,
            "manage_widgets",
            {
                "action": "batch",
                "tab_id": tab1.id,
                "strict_position": True,
                "operations": [
                    {
                        "action": "add",
                        "type": "rom2d",
                        "title": "Gear Limit",
                        "x": 0,
                        "y": 0,
                        "w": 12,
                        "h": 6,
                        "options": {"table_id": "gear_limit_2d"},
                    },
                    {
                        "action": "update",
                        "widget_id": "w-left",
                        "x": 0,
                        "y": 6,
                        "w": 12,
                        "h": 7,
                    },
                ],
            },
        )
        assert batch_ok["count"] == 2
        assert batch_ok["results"][0]["rect"] == {"x": 0, "y": 0, "w": 12, "h": 6}
        assert batch_ok["results"][1]["rect"] == {"x": 0, "y": 6, "w": 12, "h": 7}

        # Batch ending in overlap fails atomically with zero partial mutations.
        before_bad_batch = bridge.workspace()
        bad_batch = _call_raw(
            server,
            "manage_widgets",
            {
                "action": "batch",
                "tab_id": tab1.id,
                "strict_position": True,
                "operations": [
                    {
                        "action": "add",
                        "type": "rom2d",
                        "x": 0,
                        "y": 0,
                        "w": 8,
                        "h": 5,
                    },
                ],
            },
        )
        assert bad_batch["isError"] is True
        assert "overlap" in bad_batch["content"][0]["text"].lower()
        assert bridge.workspace() == before_bad_batch

        # 4. Wide dynamic grid support up to GRID_MAX_COLS (112) and rejection beyond 112.
        wide_add = _call_json(
            server,
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab2.id,
                "type": "rom2d",
                "title": "Far Right 2D",
                "x": GRID_MAX_COLS - 12,
                "y": 0,
                "w": 12,
                "h": 6,
                "strict_position": True,
                "options": {"table_id": "gear_limit_2d", "display_mode": "table"},
            },
        )
        assert wide_add["rect"] == {"x": 100, "y": 0, "w": 12, "h": 6}

        too_wide = _call_raw(
            server,
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab2.id,
                "type": "rom2d",
                "x": GRID_MAX_COLS - 4,
                "y": 10,
                "w": 8,
                "h": 5,
                "strict_position": True,
            },
        )
        assert too_wide["isError"] is True
        assert "validation_error" in too_wide["content"][0]["text"]

        # 5. Declarative replace_layout: preserves one widget, adds wide widget, drops others.
        replaced = _call_json(
            server,
            "manage_widgets",
            {
                "action": "replace_layout",
                "tab_id": tab1.id,
                "widgets": [
                    {
                        "widget_id": "w-left",
                        "x": 0,
                        "y": 0,
                        "w": 14,
                        "h": 7,
                        "options": {"display_mode": "curve"},
                    },
                    {
                        "type": "rom3d",
                        "title": "Wide 3D",
                        "x": 28,
                        "y": 0,
                        "w": 14,
                        "h": 10,
                        "options": {"table_id": "ign_3d", "heatmap": False},
                    },
                ],
            },
        )
        assert replaced["action"] == "replace_layout"
        assert replaced["count"] == 2
        assert replaced["grid_cols"] == 42
        assert replaced["widgets"][0]["preserved"] is True
        assert replaced["widgets"][0]["rect"] == {"x": 0, "y": 0, "w": 14, "h": 7}
        assert replaced["widgets"][1]["preserved"] is False
        assert replaced["widgets"][1]["rect"] == {"x": 28, "y": 0, "w": 14, "h": 10}
        assert added_3d["widget_id"] in replaced["removed_widget_ids"]

        # replace_layout rejects overlaps, duplicate widget_id, unknown widget_id, unknown tab_id.
        before_bad_replace = bridge.workspace()
        for bad_args in (
            {
                "action": "replace_layout",
                "tab_id": tab1.id,
                "widgets": [
                    {"widget_id": "w-left", "x": 0, "y": 0, "w": 10, "h": 5},
                    {"type": "rom2d", "x": 5, "y": 0, "w": 10, "h": 5},
                ],
            },
            {
                "action": "replace_layout",
                "tab_id": tab1.id,
                "widgets": [
                    {"widget_id": "w-left", "x": 0, "y": 0, "w": 10, "h": 5},
                    {"widget_id": "w-left", "x": 10, "y": 0, "w": 10, "h": 5},
                ],
            },
            {
                "action": "replace_layout",
                "tab_id": tab1.id,
                "widgets": [{"widget_id": "w-nonexistent", "x": 0, "y": 0, "w": 10, "h": 5}],
            },
            {
                "action": "replace_layout",
                "tab_id": "tab-missing",
                "widgets": [],
            },
        ):
            res = _call_raw(server, "manage_widgets", bad_args)
            assert res["isError"] is True
        assert bridge.workspace() == before_bad_replace

        # 6. get_workspace: full catalog hints + dynamic grid_cols + compact scoped reads.
        full_ws = _call_json(server, "get_workspace", {})
        assert full_ws["grid_cols"] == 42
        assert full_ws["grid_min_cols"] == GRID_COLS
        assert full_ws["grid_max_cols"] == GRID_MAX_COLS
        assert full_ws["tab_grid_cols"] == {tab1.id: 42, tab2.id: 112}

        cat_by_type = {item["type"]: item for item in full_ws["widget_catalog"]}
        assert cat_by_type["rom2d"]["min"] == [6, 5]
        assert "h=5" in cat_by_type["rom2d"]["sizing_hint"]
        assert "display_mode" in cat_by_type["rom2d"]["options"]
        assert cat_by_type["rom3d"]["min"] == [8, 6]
        assert "w >= 7" in cat_by_type["rom3d"]["sizing_hint"]
        assert "cell_overlay" in cat_by_type["rom3d"]["options"]
        assert "fit_to_card" in cat_by_type["rom3d"]["sizing_hint"]

        scoped_tab2 = _call_json(server, "get_workspace", {"tab_id": tab2.id})
        assert scoped_tab2["scoped"] is True
        assert scoped_tab2["tab_id"] == tab2.id
        assert scoped_tab2["tabs_count"] == 2
        assert scoped_tab2["grid_cols"] == 112
        assert len(scoped_tab2["workspace"]["tabs"]) == 1
        assert scoped_tab2["workspace"]["tabs"][0]["id"] == tab2.id
        assert "widget_catalog" not in scoped_tab2
        assert "presets" not in scoped_tab2
        assert "settings" not in scoped_tab2
        assert "colors" not in scoped_tab2["workspace"]
        assert "virtuals" not in scoped_tab2["workspace"]
        note_w = next(
            w for w in scoped_tab2["workspace"]["tabs"][0]["widgets"] if w["id"] == "w-wide-2"
        )
        assert "data_b64" not in note_w["options"]["images"][0]
        assert note_w["options"]["images"][0]["has_data"] is True

        scoped_active = _call_json(server, "get_workspace", {"active_only": True})
        assert scoped_active["scoped"] is True
        assert scoped_active["tab_id"] == tab1.id
        assert scoped_active["grid_cols"] == 42
        assert len(scoped_active["workspace"]["tabs"]) == 1
        assert len(json.dumps(scoped_active)) < len(json.dumps(full_ws))

        for bad_scope in (
            {"tab_id": "tab-unknown"},
            {"tab_id": tab1.id, "active_only": True},
            {"tab_id": ""},
            {"active_only": "yes"},
        ):
            res = _call_raw(server, "get_workspace", bad_scope)
            assert res["isError"] is True
    finally:
        server.stop()
        ctrl.close()


def test_manage_widgets_type_switch_drops_incompatible_rom_options(tmp_path: Path) -> None:
    ctrl = DashboardController(settings_path=None)
    _register_rom_widgets(ctrl)
    tab = TabSpec(
        id="tab-switch",
        name="Switch",
        widgets=(
            WidgetSpec(
                id="w-3d",
                type="rom3d",
                title="3D",
                ids=(),
                x=0,
                y=0,
                w=10,
                h=8,
                options={
                    "table_id": "ign_3d",
                    "display_mode": "surface",
                    "heatmap": False,
                    "trail": True,
                    "cell_overlay": "avg",
                    "collapsed": True,
                    "expanded_h": 8,
                },
            ),
            WidgetSpec(
                id="w-2d",
                type="rom2d",
                title="2D",
                ids=(),
                x=10,
                y=0,
                w=10,
                h=6,
                options={
                    "table_id": "fuel_2d",
                    "display_mode": "curve",
                    "crosshair": False,
                    "fit_to_card": True,
                },
            ),
        ),
    )
    bridge = HeadlessWorkbenchBridge(
        ctrl,
        workspace=Workspace(tabs=(tab,), active_tab_id=tab.id),
        artifacts_dir=tmp_path / "artifacts",
    )
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    try:
        # rom3d -> rom2d without explicit options drops rom3d-only options and keeps common keys.
        res_to_2d = _call_json(
            server,
            "manage_widgets",
            {"action": "update", "tab_id": tab.id, "widget_id": "w-3d", "type": "rom2d"},
        )
        assert res_to_2d["type"] == "rom2d"
        w3d_as_2d = next(w for w in bridge.workspace().tabs[0].widgets if w.id == "w-3d")
        assert w3d_as_2d.options == {"collapsed": True, "expanded_h": 8, "table_id": "ign_3d"}

        # rom2d -> rom3d with explicit options does not fail on old rom2d display_mode='curve'.
        res_to_3d = _call_json(
            server,
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab.id,
                "widget_id": "w-2d",
                "type": "rom3d",
                "options": {"display_mode": "surface", "cell_overlay": "hits"},
            },
        )
        assert res_to_3d["type"] == "rom3d"
        w2d_as_3d = next(w for w in bridge.workspace().tabs[0].widgets if w.id == "w-2d")
        assert w2d_as_3d.options == {
            "table_id": "fuel_2d",
            "display_mode": "surface",
            "cell_overlay": "hits",
        }
    finally:
        server.stop()
        ctrl.close()
