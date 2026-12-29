"""Toolkit-free tests for Phase 2 MCP stdio CLI, ROM parity, and hardening."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from nulz.controller import DashboardController
from nulz.mcp.bridge import (
    HeadlessWorkbenchBridge,
)
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.rom.defs import (
    AxisDef,
    BitDef,
    RomDefinition,
    RomIdDef,
    ScalingDef,
    SwitchStateDef,
    TableDef,
)
from nulz.rom.engine import RomSession
from nulz.rom.tracker import RomLiveTracker
from tests._mcp_phase2_helpers import (
    _call_tool,
    _make_synthetic_rom_session,
    _tool_json,
)


def test_mcp_stdio_cli_subprocess_runs_without_pyside6_and_frozen_command(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    from nulz.mcp.connect_snippets import default_stdio_command
    from nulz.mcp.grants import MCP_TOKEN_ENV, MCP_URL_ENV

    # Frozen runtime uses direct executable + --mcp-stdio.
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert default_stdio_command() == [sys.executable, "--mcp-stdio"]
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert default_stdio_command() == [sys.executable, "-m", "nulz.app", "--mcp-stdio"]

    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=tmp_path / "artifacts")
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    url = server.start(port=0)
    try:
        env = dict(os.environ)
        env[MCP_URL_ENV] = f"{url}/mcp"
        env[MCP_TOKEN_ENV] = server.auth.token
        stdin_lines = (
            "\n".join(
                [
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-06-18",
                                "capabilities": {},
                                "clientInfo": {"name": "stdio-test", "version": "1"},
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {
                                "name": "get_dashboard_state",
                                "arguments": {"section": "summary"},
                            },
                        }
                    ),
                ]
            )
            + "\n"
        )
        proc = subprocess.run(
            [sys.executable, "-m", "nulz.app", "--mcp-stdio"],
            input=stdin_lines,
            capture_output=True,
            text=True,
            env=env,
            timeout=15.0,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        assert len(replies) == 2
        assert replies[0]["id"] == 1 and "result" in replies[0]
        assert replies[1]["id"] == 2 and replies[1]["result"]["isError"] is False
    finally:
        server.stop()
        ctrl.close(timeout=5.0)


def test_mcp_batch_note_widget_and_compact_channels(tmp_path: Path) -> None:
    """Batch manage_widgets, Note widget with image_paths, compact list_channels, widget_catalog."""
    ctrl = DashboardController(settings_path=tmp_path / "settings_batch.json")
    try:
        bridge = HeadlessWorkbenchBridge(ctrl)
        server = DashboardMcpServer(
            bridge,
            auth=AuthStore(config_dir=tmp_path / "cfg_batch"),
            port=0,
            write_runtime_file=False,
            auto_register_repo_proxies=False,
        )
        # Minimal 1x1 PNG file for Note image_paths hydration
        img_path = tmp_path / "sample.png"
        img_path.write_bytes(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01"
            b"\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
        )

        def _call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            resp = server.protocol.handle_payload(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }
            )
            assert isinstance(resp, dict)
            assert resp["result"]["isError"] is False, resp
            return json.loads(resp["result"]["content"][0]["text"])

        # 1. list_channels returns groups list and omits verbose descriptions by default
        ch_all = _call("list_channels", {})
        assert isinstance(ch_all.get("groups"), list) and len(ch_all["groups"]) > 0
        assert ch_all["count"] > 0
        assert all("description" not in row for row in ch_all["channels"])

        # 2. manage_widgets batch adds telemetry + Note widget (with image_paths) in one call
        batch = _call(
            "manage_widgets",
            {
                "action": "batch",
                "operations": [
                    {
                        "action": "add",
                        "type": "instrument",
                        "title": "RPM",
                        "ids": ["rpm"],
                        "x": 0,
                        "y": 0,
                        "w": 4,
                        "h": 3,
                    },
                    {
                        "action": "add",
                        "type": "note",
                        "title": "Run Notes",
                        "x": 4,
                        "y": 0,
                        "w": 8,
                        "h": 6,
                        "options": {
                            "markdown": (
                                "# Checklist\n- [x] Warmup\n\n| A | B |\n|---|---|\n| 1 | 2 |"
                            ),
                            "image_paths": [str(img_path)],
                        },
                    },
                ],
            },
        )
        assert batch["action"] == "batch"
        assert batch["count"] == 2
        note_id = batch["results"][1]["widget_id"]

        # 3. get_workspace exposes widget_catalog and strips large data_b64 blobs from note images
        ws_doc = _call("get_workspace", {})
        assert any(entry["type"] == "note" for entry in ws_doc["widget_catalog"])
        assert any(
            entry["type"] == "romparams" and "category" in entry["options"]
            for entry in ws_doc["widget_catalog"]
        )
        active_tab = next(
            t for t in ws_doc["workspace"]["tabs"] if t["id"] == ws_doc["workspace"]["active"]
        )
        note_w = next(w for w in active_tab["widgets"] if w["id"] == note_id)
        assert "note-img://" in note_w["options"]["markdown"]
        assert len(note_w["options"]["images"]) == 1
        assert note_w["options"]["images"][0]["has_data"] is True
        assert "data_b64" not in note_w["options"]["images"][0]

        # 4. batch update + remove
        batch2 = _call(
            "manage_widgets",
            {
                "action": "batch",
                "operations": [
                    {"action": "update", "widget_id": note_id, "title": "Updated Notes"},
                    {"action": "remove", "widget_id": batch["results"][0]["widget_id"]},
                ],
            },
        )
        assert batch2["count"] == 2
        assert batch2["results"][0]["title"] == "Updated Notes"
    finally:
        ctrl.close(timeout=5.0)


def test_mcp_rom_mirror_parity_resync_and_axis_descriptions(tmp_path):
    buf = bytearray(0x200)
    # Primary table @ 0x20 (3x3 uint8), mirror @ 0x80
    for i in range(9):
        buf[0x20 + i] = 10 + i
        buf[0x80 + i] = 10 + i
    # Primary X axis @ 0x40 (3x uint16), mirror @ 0x90
    for i, val in enumerate((1000, 2000, 3000)):
        buf[0x40 + i * 2 : 0x42 + i * 2] = val.to_bytes(2, "big")
        buf[0x90 + i * 2 : 0x92 + i * 2] = val.to_bytes(2, "big")
    # Primary Y axis @ 0x50 (3x uint8), mirror @ 0xA0
    for i, val in enumerate((20, 50, 80)):
        buf[0x50 + i] = val
        buf[0xA0 + i] = val

    x_axis = AxisDef(
        kind="rom",
        name="RPM",
        address=0x40,
        storage_type="uint16",
        endian="big",
        length=3,
        scaling=ScalingDef(units="rpm", expression="x", to_raw="x"),
        static_values=None,
        channel_key="rpm",
        mirrors=(0x90,),
        description="Engine speed breakpoints (RPM).",
    )
    y_axis = AxisDef(
        kind="rom",
        name="Load",
        address=0x50,
        storage_type="uint8",
        endian="big",
        length=3,
        scaling=ScalingDef(units="%", expression="x", to_raw="x"),
        static_values=None,
        channel_key="calculated_load",
        mirrors=(0xA0,),
        description="Normalized engine load breakpoints (%).",
    )
    tbl = TableDef(
        id="dbw_qh0",
        type="3D",
        name="Requested Torque Conversion by QH0",
        category="Electronic Throttle Control",
        description="DBW torque-to-airflow table",
        address=0x20,
        storage_type="uint8",
        endian="big",
        size_x=3,
        size_y=3,
        scaling=ScalingDef(units="Nm", expression="x", to_raw="x"),
        x_axis=x_axis,
        y_axis=y_axis,
        mirrors=(0x80,),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="TESTM1",
            internal_id_address=0,
            internal_id_string="TESTM1",
            make="Generic",
            model="Bench",
            submodel="Synth",
            memmodel="SIM",
            file_size=len(buf),
        ),
        checksum_layout=None,
        tables=(tbl,),
    )
    rom_path = tmp_path / "mirrored_stock.bin"
    rom_path.write_bytes(bytes(buf))
    session = RomSession(rom_def, bytes(buf), source_path=rom_path)

    ctrl = DashboardController(settings_path=tmp_path / "settings_m.json")
    bridge = HeadlessWorkbenchBridge(
        ctrl,
        rom_session=session,
        rom_tracker=RomLiveTracker(session),
        artifacts_dir=tmp_path / "artifacts_m",
    )
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg_m"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )

    # Read tools surface mirrors, parity status, and axis descriptions.
    info = _tool_json(server, "get_rom_info", {})
    assert info["mirror_parity"] == {"in_sync": True, "mismatch_count": 0, "mismatches": []}

    listing = _tool_json(server, "list_rom_tables", {})
    assert listing["tables"][0]["has_mirrors"] is True
    assert listing["tables"][0]["copy_count"] == 2

    read_res = _tool_json(server, "read_rom_table", {"table_id": "dbw_qh0"})
    assert read_res["table"]["mirrors"] == ["0x80"]
    assert read_res["table"]["mirror_mismatches"] == []
    assert read_res["x_axis"]["description"] == "Engine speed breakpoints (RPM)."
    assert read_res["x_axis"]["mirrors"] == ["0x90"]
    assert read_res["y_axis"]["description"] == "Normalized engine load breakpoints (%)."
    assert read_res["y_axis"]["mirrors"] == ["0xA0"]

    # Diverge mirror byte: get_rom_info/read_rom_table report it; export_rom_bin fails validation.
    session.working[0x80] ^= 0xFF
    info_bad = _tool_json(server, "get_rom_info", {})
    assert info_bad["mirror_parity"]["in_sync"] is False
    assert info_bad["mirror_parity"]["mismatch_count"] == 1

    read_bad = _tool_json(server, "read_rom_table", {"table_id": "dbw_qh0"})
    assert len(read_bad["table"]["mirror_mismatches"]) == 1

    exp_err = _call_tool(
        server,
        "export_rom_bin",
        {"output_path": str(tmp_path / "blocked.bin")},
    )
    assert exp_err["isError"] is True
    assert "resync_mirrors" in exp_err["content"][0]["text"]
    assert not (tmp_path / "blocked.bin").exists()

    # resync_mirrors restores parity in one transaction, allowing clean export.
    resync = _tool_json(server, "rom_history_action", {"action": "resync_mirrors"})
    assert resync["changed"] is True
    assert resync["mirror_mismatches"] == 0

    exp_ok = _tool_json(
        server,
        "export_rom_bin",
        {"output_path": str(tmp_path / "synced.bin")},
    )
    assert exp_ok["exported"] is True
    assert (tmp_path / "synced.bin").is_file()


def test_mcp_round2_hardening_validation_json_and_paths(tmp_path):

    buf = bytearray(0x80)
    buf[0x10:0x14] = bytes([10, 20, 30, 100])
    buf[0x20:0x24] = bytes([1, 2, 3, 4])
    buf[0x30] = 0x81
    ax = AxisDef(
        kind="rom",
        name="X",
        address=0x10,
        storage_type="uint8",
        endian="big",
        length=4,
        scaling=ScalingDef(units="raw", expression="x", to_raw="x"),
        static_values=None,
    )
    ro_tbl = TableDef(
        id="ro_t",
        type="2D",
        name="ROTable",
        category="Test",
        description="",
        address=0x20,
        storage_type="uint8",
        endian="big",
        size_x=4,
        size_y=1,
        scaling=ScalingDef(units="deg", expression="x*0.5", to_raw="x", to_raw_defined=False),
        x_axis=ax,
    )
    bw_tbl = TableDef(
        id="bw_t",
        type="BitwiseSwitch",
        name="BW",
        category="Test",
        description="",
        address=0x30,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        bits=(BitDef(name="b0", position=0), BitDef(name="b7", position=7)),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="MCP2", internal_id_address=0, internal_id_string="", file_size=len(buf)
        ),
        checksum_layout=None,
        tables=(ro_tbl, bw_tbl),
    )
    rom_path = tmp_path / "mcp2.bin"
    rom_path.write_bytes(bytes(buf))
    session = RomSession(rom_def, bytes(buf), source_path=rom_path)
    ctrl = DashboardController(settings_path=tmp_path / "s2.json")
    bridge = HeadlessWorkbenchBridge(
        ctrl,
        rom_session=session,
        rom_tracker=RomLiveTracker(session),
        artifacts_dir=tmp_path / "a2",
    )
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "c2"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )

    # read_rom_table returns structured bits for BitwiseSwitch.
    bw_read = _tool_json(server, "read_rom_table", {"table_id": "bw_t"})
    assert bw_read["bits"] == {"b0": True, "b7": True}

    # dry_run rejects read-only scaling and negative interpolate_axis indices.
    ro_err = _call_tool(
        server,
        "edit_rom_cells",
        {
            "table_id": "ro_t",
            "op": "fill",
            "cells": [[0, 0]],
            "value": 5.0,
            "expected_revision": session.revision,
            "rationale": "test",
            "dry_run": True,
        },
    )
    assert ro_err["isError"] is True
    assert "read-only" in ro_err["content"][0]["text"].lower()

    neg_ax_err = _call_tool(
        server,
        "edit_rom_cells",
        {
            "table_id": "ro_t",
            "op": "interpolate_axis",
            "axis": "x",
            "indices": [-1, 1, 2],
            "expected_revision": session.revision,
            "rationale": "test",
            "dry_run": True,
        },
    )
    assert neg_ax_err["isError"] is True
    assert session.read_axis_values("ro_t", "x") == [10.0, 20.0, 30.0, 100.0]

    # export_rom_bin preserves dotted stem and rejects directory targets.
    dotted = _tool_json(server, "export_rom_bin", {"output_path": str(tmp_path / "my.tune.v2")})
    assert dotted["filename"] == "my.tune.v2.bin"
    dir_err = _call_tool(
        server, "export_rom_bin", {"output_path": str(tmp_path), "overwrite": True}
    )
    assert dir_err["isError"] is True

    # Unknown table_id in rom_history_action returns clean error (not internal_error).
    unk_err = _call_tool(
        server, "rom_history_action", {"action": "revert_table", "table_id": "nope"}
    )
    assert unk_err["isError"] is True
    assert "not_found" in unk_err["content"][0]["text"]


def test_mcp_round3_schema_gate_toctou_workspace_and_atomic_settings(tmp_path: Path) -> None:
    """Round-3 MCP hardening: schema/finite gate, TOCTOU check, workspace & settings atomicity."""
    from nulz.workspace import Workspace

    ctrl = DashboardController(settings_path=tmp_path / "settings_r3.json")
    try:
        ctrl.settings = replace(
            ctrl.settings, agent=replace(ctrl.settings.agent, rom_edit_policy="auto")
        )
        session = _make_synthetic_rom_session(tmp_path)
        bridge = HeadlessWorkbenchBridge(
            ctrl,
            rom_session=session,
            rom_tracker=RomLiveTracker(session),
            artifacts_dir=tmp_path / "artifacts",
        )
        server = DashboardMcpServer(
            bridge,
            auth=AuthStore(config_dir=tmp_path / "cfg_r3"),
            port=0,
            write_runtime_file=False,
            auto_register_repo_proxies=False,
        )

        # 1. Unknown watch/get_rom_tracker_state -> not_found, no tracker poisoning, unwatched=False
        w_err = _call_tool(
            server, "configure_rom_tracker", {"action": "watch", "table_id": "missing"}
        )
        assert w_err["isError"] is True and "not_found" in w_err["content"][0]["text"]
        tracker = bridge.rom_tracker()
        assert tracker is not None
        assert tracker.tracked_table_ids() == ()

        t_err = _call_tool(server, "get_rom_tracker_state", {"table_id": "missing"})
        assert t_err["isError"] is True and "not_found" in t_err["content"][0]["text"]

        unwatched = _tool_json(server, "get_rom_tracker_state", {"table_id": "ign_main"})
        assert unwatched["watched"] is False
        assert "ign_main" not in tracker._states

        # 2. read_rom_table supports structured delta_stock on BitwiseSwitch.
        bw_delta = _tool_json(
            server, "read_rom_table", {"table_id": "bw_flags", "mode": "delta_stock"}
        )
        assert bw_delta["mode"] == "delta_stock"
        assert bw_delta["changed"] is False
        assert bw_delta["changed_bits"] == []
        assert bw_delta["delta"]["against"] == "stock"
        assert bw_delta["delta"]["changed_count"] == 0

        # 3. Strict boolean enforcement on export_rom_bin and set_bitwise.
        exp_err = _call_tool(
            server,
            "export_rom_bin",
            {"output_path": str(tmp_path / "x.bin"), "overwrite": "false"},
        )
        assert exp_err["isError"] is True and "validation_error" in exp_err["content"][0]["text"]
        bw_err = _call_tool(
            server,
            "edit_rom_cells",
            {
                "table_id": "bw_flags",
                "op": "set_bitwise",
                "bit_name": "Bit0",
                "enabled": "false",
                "expected_revision": session.revision,
                "rationale": "test",
            },
        )
        assert bw_err["isError"] is True and "validation_error" in bw_err["content"][0]["text"]

        # 4. TOCTOU session swap during rom_edit_policy="confirm" must fail without mutating ROM.
        ctrl.settings = replace(
            ctrl.settings, agent=replace(ctrl.settings.agent, rom_edit_policy="confirm")
        )
        session2 = _make_synthetic_rom_session(tmp_path)
        assert session2.revision == 0

        def _swap_and_approve(_req: Any) -> bool:
            bridge.set_rom_session(session2)
            return True

        bridge.set_rom_edit_confirmer(_swap_and_approve)
        toctou_res = _call_tool(
            server,
            "edit_rom_cells",
            {
                "table_id": "ign_main",
                "op": "set_cells",
                "updates": [{"row": 0, "col": 0, "value": 42.0}],
                "expected_revision": 0,
                "rationale": "toctou test",
            },
        )
        assert toctou_res["isError"] is True
        assert session2.revision == 0
        assert session2.read_cell("ign_main", 0, 0) == session2.read_cell(
            "ign_main", 0, 0, source="stock"
        )
        bridge.set_rom_edit_confirmer(None)
        ctrl.settings = replace(
            ctrl.settings, agent=replace(ctrl.settings.agent, rom_edit_policy="auto")
        )

        # 5. manage_widgets rejects bogus widget type / zero dimensions without corrupting workspace
        bad_w = _call_tool(
            server,
            "manage_widgets",
            {"action": "add", "type": "bogus_type", "x": 0, "y": 0, "w": 0, "h": -1},
        )
        assert bad_w["isError"] is True and "validation_error" in bad_w["content"][0]["text"]
        Workspace.from_dict(bridge.workspace().to_dict())

        # 6. update_ui_settings is atomic: invalid agent key does not partially persist theme.
        orig_theme = ctrl.settings.theme
        bad_ui = _call_tool(
            server,
            "update_ui_settings",
            {"theme": "day" if orig_theme != "day" else "night", "agent": {"forbidden_key": True}},
        )
        assert bad_ui["isError"] is True and "validation_error" in bad_ui["content"][0]["text"]
        assert ctrl.settings.theme == orig_theme

        # 7. Schema-guided poison sweep across all registered tools: 0 internal_error hits.
        poison = [None, True, "bad", float("nan"), float("inf"), 10**400, [], {}]
        for spec in server.registry.list_specs():
            if spec.name in (
                "monitor_can_bus",
                "export_rom_bin",
                "export_replay_excerpt",
                "send_can_frames",
            ):
                continue
            props = spec.input_schema.get("properties", {})
            for pname in list(props.keys())[:4]:
                for pval in poison:
                    res = _call_tool(server, spec.name, {pname: pval})
                    if res.get("isError"):
                        assert '"internal_error"' not in res["content"][0]["text"], (
                            spec.name,
                            pname,
                            pval,
                            res,
                        )

        # 8. HTTP endpoint rejects non-standard JSON NaN constant.
        server.start()
        try:
            token = server.auth.token
            req = Request(
                f"http://127.0.0.1:{server.port}/mcp",
                data=(
                    b'{"jsonrpc":"2.0","id":1,"method":"tools/call",'
                    b'"params":{"name":"query_series","arguments":{"t_start":NaN}}}'
                ),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                method="POST",
            )
            with pytest.raises(HTTPError) as exc_info:
                urlopen(req, timeout=3.0)  # noqa: S310
            assert exc_info.value.code == 400
        finally:
            server.stop()
    finally:
        ctrl.close(timeout=5.0)


def test_mcp_step0a2_cross_rom_compare_and_xml_checksum_export(tmp_path):
    """Test MCP read_rom_table/get_rom_diff/export_rom_bin/get_rom_info with cross-ROM compare."""
    from nulz.rom.checksums import recalculate_rom_definition_checksums
    from nulz.rom.defs import XmlChecksumDef

    sc_deg = ScalingDef(units="deg", expression="x", to_raw="x")
    sc_rpm = ScalingDef(units="RPM", expression="x*100", to_raw="x/100")
    ax_a = AxisDef(
        kind="rom",
        name="RPM",
        length=2,
        address=0x18,
        storage_type="uint8",
        endian="big",
        scaling=sc_rpm,
        static_values=None,
    )
    ax_b = AxisDef(
        kind="rom",
        name="RPM",
        length=2,
        address=0x28,
        storage_type="uint8",
        endian="big",
        scaling=sc_rpm,
        static_values=None,
    )

    def_a = RomDefinition(
        rom_id=RomIdDef("NXMLA", 0, "NXMLA", file_size=0x40),
        checksum_layout=None,
        tables=(
            TableDef(
                id="ign_a",
                type="2D",
                name="Main Ign",
                category="Ign",
                description="",
                address=0x10,
                storage_type="uint8",
                endian="big",
                size_x=2,
                size_y=1,
                scaling=sc_deg,
                x_axis=ax_a,
            ),
            TableDef(
                id="sw_a",
                type="Switch",
                name="Flag",
                category="Sw",
                description="",
                address=0x1C,
                storage_type="uint8",
                endian="big",
                size_x=1,
                size_y=1,
                states=(SwitchStateDef("Off", b"\x00"), SwitchStateDef("On", b"\x01")),
            ),
        ),
        xml_checksums=(XmlChecksumDef(type="subarudbw", start=0x00, end=0x3F, sum_loc=0x3C),),
    )
    def_b = RomDefinition(
        rom_id=RomIdDef("NXMLB", 0, "NXMLB", file_size=0x40),
        checksum_layout=None,
        tables=(
            TableDef(
                id="ign_b",
                type="2D",
                name="Main Ign",
                category="Ign",
                description="",
                address=0x20,
                storage_type="uint8",
                endian="big",
                size_x=2,
                size_y=1,
                scaling=sc_deg,
                x_axis=ax_b,
            ),
            TableDef(
                id="sw_b",
                type="Switch",
                name="Flag",
                category="Sw",
                description="",
                address=0x2C,
                storage_type="uint8",
                endian="big",
                size_x=1,
                size_y=1,
                states=(SwitchStateDef("Disabled", b"\x00"), SwitchStateDef("Enabled", b"\x01")),
            ),
        ),
    )

    from nulz.rom.checksums import ChecksumRegistry, Subaru32BitDensoChecksumProvider

    sub_reg = ChecksumRegistry((Subaru32BitDensoChecksumProvider(),))
    buf_a = bytearray(0x40)
    buf_a[0:5] = b"NXMLA"
    buf_a[0x10:0x12] = bytes([10, 12])
    buf_a[0x18:0x1A] = bytes([10, 20])
    buf_a[0x1C] = 0x00
    buf_a = bytearray(recalculate_rom_definition_checksums(bytes(buf_a), def_a, registry=sub_reg))

    buf_b = bytearray(0x40)
    buf_b[0:5] = b"NXMLB"
    buf_b[0x20:0x22] = bytes([14, 18])
    buf_b[0x28:0x2A] = bytes([15, 25])
    buf_b[0x2C] = 0x01

    p_a = tmp_path / "nxmla.bin"
    p_a.write_bytes(bytes(buf_a))
    sess_a = RomSession(def_a, bytes(buf_a), source_path=p_a, checksum_registry=sub_reg)
    sess_b = RomSession(def_b, bytes(buf_b))
    sess_a.set_compare_session(sess_b, label="NXMLB")

    ctrl = DashboardController(settings_path=tmp_path / "s_0a2.json")
    bridge = HeadlessWorkbenchBridge(
        ctrl,
        rom_session=sess_a,
        rom_tracker=RomLiveTracker(sess_a),
        artifacts_dir=tmp_path / "a_0a2",
    )
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "c_0a2"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )

    # 1. read_rom_table(mode="compare") on 2D table with ROM-backed X axis returns B's values/axis.
    cmp_2d = _tool_json(server, "read_rom_table", {"table_id": "ign_a", "mode": "compare"})
    assert cmp_2d["values"] == [[14.0, 18.0]]
    assert cmp_2d["x_axis"]["values"] == [1500.0, 2500.0]

    # 2. read_rom_table(mode="compare") on Switch returns compare table's available_states!
    cmp_sw = _tool_json(server, "read_rom_table", {"table_id": "sw_a", "mode": "compare"})
    assert cmp_sw["state"] == "Enabled"
    assert cmp_sw["available_states"] == ["Disabled", "Enabled"]

    # 3. get_rom_diff(against="compare") works across different ROM IDs.
    diff_res = _tool_json(server, "get_rom_diff", {"against": "compare"})
    assert diff_res["changed_tables"] == 2

    # 4. export_rom_bin on XML checksum provider recalculates, verifies, reports, clears is_dirty.
    sess_a.write_table_cells("ign_a", {(0, 0): 11.0})
    assert sess_a.is_dirty
    exp = _tool_json(
        server,
        "export_rom_bin",
        {"output_path": str(p_a), "overwrite": True, "recalculate_checksums": True},
    )
    assert exp["exported"] is True
    assert exp["checksums_recalculated"] is True
    assert exp["checksums"] is not None
    assert exp["checksums"]["valid"] is True
    assert exp["checksums"]["provider"] == "subaru-32bit-denso"
    assert not sess_a.is_dirty
    assert sess_a.verify_checksums().valid  # type: ignore[union-attr]

    # 5. Undo after in-place save restores stock bytes and valid checksums.
    undo_res = _tool_json(server, "rom_history_action", {"action": "undo"})
    assert undo_res["changed"] is True
    assert sess_a.modified_byte_count() == 0
    assert sess_a.verify_checksums().valid  # type: ignore[union-attr]

    # 6. Protocol enforces additionalProperties: False, top-level required, and maximum bounds.
    bad_extra = _call_tool(server, "get_rom_info", {"__unknown_arg__": 1})
    assert bad_extra.get("isError") is True
    bad_req = _call_tool(server, "manage_presets", {})
    assert bad_req.get("isError") is True
    bad_max = _call_tool(server, "monitor_can_bus", {"mode": "wait", "timeout_s": 999})
    assert bad_max.get("isError") is True

    # 7. edit_axis dry_run reports exact axis point count (not 0).
    axis_dry = _tool_json(
        server,
        "edit_rom_cells",
        {
            "table_id": "ign_a",
            "expected_revision": sess_a.revision,
            "op": "edit_axis",
            "axis": "x",
            "updates": [{"index": 0, "value": 1100.0}, {"index": 1, "value": 2100.0}],
            "dry_run": True,
            "rationale": "check axis count",
        },
    )
    assert axis_dry["target_cells"] == 2

    # 8. Cross-ROM read_rom_table(mode="compare"): uint8 vs bloblist, shape mismatch, missing.
    import struct

    sw_blob = TableDef(
        id="sw_b2",
        type="Switch",
        name="Flag",
        category="Sw",
        description="",
        address=0x28,
        storage_type="bloblist",
        endian="big",
        size_x=1,
        size_y=1,
        states=(SwitchStateDef("Disabled", b"\x00"), SwitchStateDef("Enabled", b"\x01")),
    )
    ign_3 = TableDef(
        id="ign_b3",
        type="2D",
        name="Main Ign",
        category="Ign",
        description="",
        address=0x10,
        storage_type="uint8",
        endian="big",
        size_x=3,
        size_y=1,
        scaling=sc_deg,
        x_axis=AxisDef(
            kind="rom",
            name="RPM_B3",
            length=3,
            address=0x18,
            storage_type="uint16",
            endian="big",
            scaling=sc_rpm,
            static_values=(),
            scalings=(sc_rpm,),
        ),
    )
    def_c = RomDefinition(
        rom_id=RomIdDef("MCPC", 0, "MCPC", file_size=0x40),
        checksum_layout=None,
        tables=(ign_3, sw_blob),
    )
    buf_c = bytearray(0x40)
    buf_c[0x10:0x13] = bytes([14, 18, 22])
    struct.pack_into(">HHH", buf_c, 0x18, 12, 24, 36)
    buf_c[0x28] = 1
    sess_c = RomSession(def_c, bytes(buf_c))
    # Edit primary sess_a and compare sess_c (ign_b3[0,2]) to verify modified_cells uses meta_sess.
    sess_a.write_switch_state("sw_a", "On")
    sess_a.write_table_cells("ign_a", {(0, 0): 19.0})
    sess_c.write_table_cells("ign_b3", {(0, 2): 25.0})
    sess_a.set_compare_session(sess_c)
    cmp_sw2 = _tool_json(server, "read_rom_table", {"table_id": "sw_a", "mode": "compare"})
    assert cmp_sw2["state"] == "Enabled"
    assert cmp_sw2["compare_rom_id"] == "MCPC"
    assert cmp_sw2["modified_cells"] == []
    cmp_2d_3 = _tool_json(server, "read_rom_table", {"table_id": "ign_a", "mode": "compare"})
    assert cmp_2d_3["table"]["cols"] == 3
    assert len(cmp_2d_3["x_axis"]["values"]) == 3
    assert cmp_2d_3["x_axis"]["name"] == "RPM_B3"
    assert cmp_2d_3["modified_cells"] == [[0, 2]]

    # 9. Non-.bin source extension (.rom) exports in-place without appending .bin.
    p_rom = tmp_path / "custom.rom"
    p_rom.write_bytes(bytes(buf_a))
    sess_rom = RomSession(def_a, bytes(buf_a), source_path=p_rom)
    sess_rom.write_table_cells("ign_a", {(0, 0): 15.0})
    bridge_rom = HeadlessWorkbenchBridge(
        ctrl,
        rom_session=sess_rom,
        rom_tracker=RomLiveTracker(sess_rom),
        artifacts_dir=tmp_path / "a_rom",
    )
    server_rom = DashboardMcpServer(
        bridge_rom,
        auth=AuthStore(config_dir=tmp_path / "c_rom"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    exp_rom = _tool_json(
        server_rom,
        "export_rom_bin",
        {"output_path": str(p_rom), "overwrite": True, "recalculate_checksums": True},
    )
    assert Path(exp_rom["path"]).name == "custom.rom"
    assert not sess_rom.is_dirty
