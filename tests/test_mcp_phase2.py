"""Toolkit-free tests for Phase 2 MCP mutating tools, CAN TX gate, correlation, and repo proxies."""

from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

from nulz import PRODUCT_NAME
from nulz.controller import DashboardController
from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
    CanTxFrameSpec,
    HeadlessWorkbenchBridge,
    detect_dangerous_sids,
)
from nulz.mcp.grants import AuthStore
from nulz.mcp.protocol import McpProtocolHandler, ToolRegistry, ToolSpec
from nulz.mcp.server import DashboardMcpServer
from nulz.plugins import McpExtensionProvider, McpExtensionRegistry
from nulz.rom.tracker import RomLiveTracker
from nulz.workspace import TabSpec, Workspace
from tests._mcp_phase2_helpers import (
    _attach_fake_active_pcan,
    _call_tool,
    _make_synthetic_rom_session,
    _tool_json,
)


def test_can_tx_gate_denies_without_confirmer_and_enforces_dangerous_sids(tmp_path):
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=tmp_path / "artifacts")
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    mailbox = _attach_fake_active_pcan(ctrl, listen_only=False)

    # 1. Fail-closed when no confirmer is configured.
    res = _tool_json(
        server,
        "send_can_frames",
        {
            "frames": [{"can_id": "0x7E0", "data_hex": "02 22 01 00 00 00 00 00"}],
            "rationale": "Read DID 0x01",
        },
    )
    assert res["transmitted"] is False
    assert res["approved"] is False
    assert mailbox.empty()

    # 2. Approve once -> transmits, does NOT add session grant, next call prompts again.
    seen_requests: list[CanTxConfirmationRequest] = []

    def _approve_once(req: CanTxConfirmationRequest) -> CanTxApprovalDecision:
        seen_requests.append(req)
        return CanTxApprovalDecision(decision="approve_once")

    bridge.set_can_tx_confirmer(_approve_once)
    res2 = _tool_json(
        server,
        "send_can_frames",
        {
            "frames": [
                {
                    "can_id": "0x18DA10F1",
                    "data_hex": "02 22 10 00",
                    "is_extended_id": True,
                }
            ],
            "rationale": "Extended DID probe",
        },
    )
    assert res2["transmitted"] is True
    assert res2["used_session_grant"] is False
    queued = mailbox.get_nowait()
    assert queued.can_id == 0x18DA10F1
    assert queued.is_extended_id is True
    assert queued.payload == bytes.fromhex("02 22 10 00")
    assert len(seen_requests) == 1

    # 3. Approve session IDs -> second call on same ID skips confirmer!
    bridge.set_can_tx_confirmer(
        lambda req: (
            seen_requests.append(req) or CanTxApprovalDecision(decision="approve_session_ids")
        )
    )
    res3 = _tool_json(
        server,
        "send_can_frames",
        {
            "frames": [{"can_id": "0x7E0", "data_hex": "02 22 01 00 00 00 00 00"}],
            "rationale": "Read DID 0x01",
        },
    )
    assert res3["transmitted"] is True
    assert 0x7E0 in bridge.can_tx_gate().granted_tx_ids()
    mailbox.get_nowait()

    before_prompts = len(seen_requests)
    res4 = _tool_json(
        server,
        "send_can_frames",
        {
            "frames": [{"can_id": "0x7E0", "data_hex": "02 22 02 00 00 00 00 00"}],
            "rationale": "Read DID 0x02",
        },
    )
    assert res4["transmitted"] is True
    assert res4["used_session_grant"] is True
    assert len(seen_requests) == before_prompts
    mailbox.get_nowait()

    # 4. Dangerous UDS SID (0x27 SecurityAccess) on ALREADY-GRANTED 0x7E0 must STILL prompt
    #    and disallow session grant!
    res5 = _tool_json(
        server,
        "send_can_frames",
        {
            "frames": [{"can_id": "0x7E0", "data_hex": "02 27 01 00 00 00 00 00"}],
            "rationale": "Request security seed",
        },
    )
    assert len(seen_requests) == before_prompts + 1
    assert seen_requests[-1].allow_session_grant is False
    assert seen_requests[-1].dangerous_sids[0][1] == 0x27
    assert res5["used_session_grant"] is False
    mailbox.get_nowait()

    # 5. Disconnect revokes session grants without prompting.
    disc = _tool_json(server, "control_can_connection", {"action": "disconnect"})
    assert disc["connected"] is False
    assert "0x7E0" in disc["revoked_tx_grants"]
    assert bridge.can_tx_gate().granted_tx_ids() == ()


def test_can_tx_rejects_listen_only_and_reassembles_isotp(tmp_path):
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    bridge = HeadlessWorkbenchBridge(
        ctrl,
        can_tx_confirmer=lambda _req: CanTxApprovalDecision(decision="approve_once"),
        artifacts_dir=tmp_path / "artifacts",
    )
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )

    # Listen-only connection must reject send_can_frames.
    _attach_fake_active_pcan(ctrl, listen_only=True)
    err = _call_tool(
        server,
        "send_can_frames",
        {
            "frames": [{"can_id": "0x7E0", "data_hex": "02 22 01 00 00 00 00 00"}],
            "rationale": "Should fail in listen-only",
        },
    )
    assert err["isError"] is True
    assert "listen-only" in err["content"][0]["text"].lower()

    # Active/ACK connection with ISO-TP multi-frame reassembly.
    mailbox = _attach_fake_active_pcan(ctrl, listen_only=False)

    def _ecu_simulator() -> None:
        # Wait for initial TX request on 0x7E0
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and mailbox.empty():
            time.sleep(0.005)
        req = mailbox.get_nowait()
        assert req.can_id == 0x7E0
        # Send ISO-TP First Frame: 10 0D (13 bytes payload: 62 12 34 + 10 bytes ASCII "SIM_ECU_OK")
        ctrl.raw_bus_monitor.record_raw(
            arbitration_id=0x7E8,
            data=bytes.fromhex("10 0D 62 12 34 53 49 4D"),
            timestamp=1.0,
            direction="rx",
        )
        # Wait for automatic Flow Control 30 00 00 ... on 0x7E0
        while time.monotonic() < deadline and mailbox.empty():
            time.sleep(0.005)
        fc = mailbox.get_nowait()
        assert fc.can_id == 0x7E0
        assert fc.payload[:3] == bytes.fromhex("30 00 00")
        # Send ISO-TP Consecutive Frame 21 with remaining 7 bytes: "_ECU_OK"
        ctrl.raw_bus_monitor.record_raw(
            arbitration_id=0x7E8,
            data=bytes.fromhex("21 5F 45 43 55 5F 4F 4B"),
            timestamp=1.01,
            direction="rx",
        )

    sim = threading.Thread(target=_ecu_simulator, daemon=True)
    sim.start()
    res = _tool_json(
        server,
        "send_can_frames",
        {
            "frames": [{"can_id": "0x7E0", "data_hex": "03 22 12 34 00 00 00 00"}],
            "rationale": "ISO-TP DID 0x1234 read",
            "expect_response": {
                "can_ids": ["0x7E8"],
                "timeout_ms": 1500,
                "isotp_reassemble": True,
            },
        },
    )
    sim.join(timeout=2.0)
    assert res["transmitted"] is True
    isotp = res["response"]["isotp"]
    assert isotp["complete"] is True
    assert isotp["flow_control_sent"] is True
    assert isotp["expected_length"] == 13
    assert bytes.fromhex(isotp["payload_hex"]) == b"\x62\x12\x34SIM_ECU_OK"


def test_dangerous_sid_detector_covers_all_modes():
    frames = [
        CanTxFrameSpec(0x7E0, bytes.fromhex("02 11 01 00 00 00 00 00")),  # SF ECUReset
        CanTxFrameSpec(0x7E0, bytes.fromhex("10 10 34 00 44 00 00 00")),  # FF RequestDownload
        CanTxFrameSpec(0x7E0, bytes.fromhex("A0 01 02 03 04 05 06 07")),  # Raw OEM
    ]
    hits = detect_dangerous_sids(frames)
    sids = {sid for _cid, sid, _name in hits}
    assert {0x11, 0x34, 0xA0}.issubset(sids)


def test_rom_edits_history_confirm_policy_and_correlation(tmp_path):
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    session = _make_synthetic_rom_session(tmp_path)
    tracker = RomLiveTracker(session)
    bridge = HeadlessWorkbenchBridge(
        ctrl,
        rom_session=session,
        rom_tracker=tracker,
        artifacts_dir=tmp_path / "artifacts",
    )
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )

    # Confirm export_rom_bin is registered and atomically exports checksum-verified .bin images.
    tool_names = {spec.name for spec in server.registry.list_specs()}
    assert "export_rom_bin" in tool_names

    # Refuses to overwrite existing source ROM unless overwrite=True.
    src_overwrite_err = _call_tool(
        server,
        "export_rom_bin",
        {"output_path": str(session.source_path)},
    )
    assert src_overwrite_err["isError"] is True
    assert "overwrite=True" in src_overwrite_err["content"][0]["text"]

    # Exporting to a fresh path succeeds and writes exact bytes with hashes.
    exported_path = tmp_path / "exported_tune.bin"
    exp = _tool_json(
        server,
        "export_rom_bin",
        {
            "output_path": str(exported_path),
            "recalculate_checksums": True,
            "rationale": "Export test image",
        },
    )
    assert exp["exported"] is True
    assert Path(exp["path"]) == exported_path.resolve()
    assert exported_path.is_file()
    assert exp["size_bytes"] == len(session.working)
    assert len(exp["sha256"]) == 64 and len(exp["md5"]) == 32
    assert any(
        n.get("exported_path") == str(exported_path.resolve())
        for n in bridge.rom_edit_notifications
    )
    bridge.rom_edit_notifications.clear()

    # Read-only mode blocks export_rom_bin.
    ro_resp = server.protocol.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 9902,
            "method": "tools/call",
            "params": {"name": "export_rom_bin", "arguments": {}},
        },
        read_only=True,
    )
    assert isinstance(ro_resp, dict) and ro_resp["result"]["isError"] is True

    # Dry run does not bump revision or mutate working bytes.
    rev0 = session.revision
    dry = _tool_json(
        server,
        "edit_rom_cells",
        {
            "table_id": "ign_main",
            "op": "pclink_math",
            "expected_revision": rev0,
            "rationale": "Preview -2 deg knock trim",
            "cells": [[1, 1], [1, 2]],
            "expression": "-2",
            "dry_run": True,
        },
    )
    assert dry["dry_run"] is True
    assert dry["applied"] is False
    assert session.revision == rev0

    # Real in-memory edit applies and notifies UI bridge.
    applied = _tool_json(
        server,
        "edit_rom_cells",
        {
            "table_id": "ign_main",
            "op": "pclink_math",
            "expected_revision": rev0,
            "rationale": "Retard timing 2 deg at 2000-3000 RPM mid load",
            "cells": [[1, 1], [1, 2]],
            "expression": "-2",
        },
    )
    assert applied["applied"] is True
    assert applied["in_memory_only"] is True
    assert session.revision == rev0 + 1
    assert session.read_cell("ign_main", 1, 1) == 12.0  # was 14
    assert len(bridge.rom_edit_notifications) == 1

    # Stale expected_revision must fail.
    stale = _call_tool(
        server,
        "edit_rom_cells",
        {
            "table_id": "ign_main",
            "op": "fill",
            "expected_revision": rev0,
            "rationale": "Stale edit",
            "cells": [[0, 0]],
            "value": 5.0,
        },
    )
    assert stale["isError"] is True
    assert "revision conflict" in stale["content"][0]["text"].lower()

    # Switch and bitwise edits + undo/redo/revert_all.
    sw_res = _tool_json(
        server,
        "edit_rom_cells",
        {
            "table_id": "sw_limiter",
            "op": "set_switch",
            "expected_revision": session.revision,
            "rationale": "Disable speed limiter in memory",
            "state_name": "Disabled",
        },
    )
    assert sw_res["applied"] is True
    assert session.read_switch_state("sw_limiter")[0] == "Disabled"

    bw_res = _tool_json(
        server,
        "edit_rom_cells",
        {
            "table_id": "bw_flags",
            "op": "set_bitwise",
            "expected_revision": session.revision,
            "rationale": "Enable Bit1",
            "bit_name": "Bit1",
            "enabled": True,
        },
    )
    assert bw_res["applied"] is True
    assert session.read_bitwise_state("bw_flags")["Bit1"] is True

    undo_res = _tool_json(server, "rom_history_action", {"action": "undo"})
    assert undo_res["changed"] is True
    assert session.read_bitwise_state("bw_flags")["Bit1"] is False

    redo_res = _tool_json(server, "rom_history_action", {"action": "redo"})
    assert redo_res["changed"] is True
    assert session.read_bitwise_state("bw_flags")["Bit1"] is True

    # rom_edit_policy="confirm" blocks edit when confirmer returns False.
    try:
        ctrl.store_settings(agent=replace(ctrl.settings.agent, rom_edit_policy="confirm"))
        bridge.set_rom_edit_confirmer(lambda _req: False)
        denied_edit = _tool_json(
            server,
            "edit_rom_cells",
            {
                "table_id": "ign_main",
                "op": "set_cells",
                "expected_revision": session.revision,
                "rationale": "Denied by confirm policy",
                "updates": [{"row": 0, "col": 0, "value": 9.0}],
            },
        )
        assert denied_edit["applied"] is False
        assert denied_edit["approved"] is False

        # Correlate live history samples against ign_main with where filter.
        ctrl.history.append(
            1.0, {"rpm": 2000.0, "calculated_load": 50.0, "knock_timing_state": -2.0}
        )
        ctrl.history.append(
            2.0, {"rpm": 2050.0, "calculated_load": 52.0, "knock_timing_state": -4.0}
        )
        ctrl.history.append(
            3.0, {"rpm": 1000.0, "calculated_load": 20.0, "knock_timing_state": 0.0}
        )
        corr = _tool_json(
            server,
            "correlate_replay_with_rom_table",
            {
                "table_id": "ign_main",
                "target_channels": ["knock_timing_state"],
                "where": {"channel": "rpm", "op": ">=", "value": 1500.0},
            },
        )
        assert corr["samples_matched"] == 2
        assert corr["hits"][1][1] == 2
        assert corr["hits"][0][0] == 0
        assert corr["channels"]["knock_timing_state"]["mean"][1][1] == -3.0
        assert corr["channels"]["knock_timing_state"]["min"][1][1] == -4.0
        assert corr["channels"]["knock_timing_state"]["max"][1][1] == -2.0

        # Adversarial hardening checks:
        # 1. Numeric edits and revert_cells on Switch / BitwiseSwitch fail with ValidationError.
        bad_sw_num = _call_tool(
            server,
            "edit_rom_cells",
            {
                "table_id": "sw_limiter",
                "op": "set_cells",
                "expected_revision": session.revision,
                "rationale": "Should reject numeric write on Switch",
                "updates": [{"row": 0, "col": 0, "value": 99}],
            },
        )
        assert bad_sw_num["isError"] is True
        bad_sw_rev = _call_tool(
            server,
            "rom_history_action",
            {"action": "revert_cells", "table_id": "sw_limiter", "cells": [[0, 0]]},
        )
        assert bad_sw_rev["isError"] is True

        # 2. Unknown switch state and NaN fail validation on dry_run before confirmation.
        bad_state = _call_tool(
            server,
            "edit_rom_cells",
            {
                "table_id": "sw_limiter",
                "op": "set_switch",
                "expected_revision": session.revision,
                "rationale": "Bad state",
                "state_name": "NonExistent",
                "dry_run": True,
            },
        )
        assert bad_state["isError"] is True
        bad_nan = _call_tool(
            server,
            "edit_rom_cells",
            {
                "table_id": "ign_main",
                "op": "set_cells",
                "expected_revision": session.revision,
                "rationale": "Reject NaN",
                "updates": [{"row": 0, "col": 0, "value": float("nan")}],
                "dry_run": True,
            },
        )
        assert bad_nan["isError"] is True

        # 3. load_defs accepts a directory path containing definition files.
        defs_dir = tmp_path / "defs_dir"
        defs_dir.mkdir()
        (defs_dir / "one.xml").write_text(
            "<roms><rom><romid><xmlid>DIRROM</xmlid><internalidaddress>0</internalidaddress>"
            "<internalidstring>DIRR</internalidstring></romid>"
            '<table name="S" type="1D" storageaddress="0x10" storagetype="uint8"/></rom></roms>',
            encoding="utf-8",
        )
        dir_res = _tool_json(
            server, "open_rom_session", {"action": "load_defs", "path": str(defs_dir)}
        )
        assert dir_res["rom_count"] == 1

        # 4. read_rom_table emits strict JSON (allow_nan=False) even when float cells are NaN/Inf.
        nan_xml = tmp_path / "nan.xml"
        nan_xml.write_text(
            "<roms><rom><romid><xmlid>NANROM</xmlid><internalidaddress>0</internalidaddress>"
            "<internalidstring>NANR</internalidstring><filesize>64</filesize></romid>"
            '<table name="F2D" type="2D" storageaddress="0x10" storagetype="float"'
            ' endian="big" sizey="3">'
            '<scaling units="v" expression="x" to_byte="x" format="0.00"/>'
            '<table name="X" type="Y Axis" storageaddress="0x20" storagetype="float"'
            ' endian="big" sizey="3"/>'
            "</table></rom></roms>",
            encoding="utf-8",
        )
        import struct as _struct

        nan_bin = bytearray(64)
        nan_bin[0:4] = b"NANR"
        _struct.pack_into(">3f", nan_bin, 0x10, 1.0, float("nan"), float("inf"))
        _struct.pack_into(">3f", nan_bin, 0x20, 10.0, 20.0, 30.0)
        nan_bin_path = tmp_path / "nan.bin"
        nan_bin_path.write_bytes(bytes(nan_bin))
        _tool_json(
            server,
            "open_rom_session",
            {"action": "open", "path": str(nan_bin_path), "defs_path": str(nan_xml)},
        )
        nan_sess = bridge.rom_session()
        assert nan_sess is not None
        nan_tbl = nan_sess.definition.table_by_name("F2D")
        assert nan_tbl is not None
        nan_read = _tool_json(server, "read_rom_table", {"table_id": nan_tbl.id})
        json.dumps(nan_read, allow_nan=False)
        assert nan_read["values"] == [[1.0, None, None]]
    finally:
        ctrl.close()


def test_workspace_virtuals_settings_and_image_tools(tmp_path):
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    bridge = HeadlessWorkbenchBridge(
        ctrl,
        image_capturer=lambda target, wid, did, max_edge: (fake_png, 320, 200),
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
        # Virtual formula validation + CRUD.
        v_ok = _tool_json(server, "validate_virtual_formula", {"formula": "engine_rpm / 1000"})
        assert v_ok["ok"] is True
        assert "engine_rpm" in v_ok["dependencies"]

        v_bad = _tool_json(server, "validate_virtual_formula", {"formula": "nonexistent_sig + 1"})
        assert v_bad["ok"] is False

        created = _tool_json(
            server,
            "manage_virtual",
            {
                "action": "create",
                "name": "RPM k",
                "alias": "rpm_k",
                "formula": "engine_rpm / 1000",
                "unit": "krpm",
            },
        )
        assert created["key"] == "fx:rpm_k"
        assert any(vp.key == "fx:rpm_k" for vp in bridge.workspace().virtuals)

        deleted = _tool_json(server, "manage_virtual", {"action": "delete", "key": "fx:rpm_k"})
        assert deleted["action"] == "delete"
        assert not any(vp.key == "fx:rpm_k" for vp in bridge.workspace().virtuals)

        # Tabs, widgets, and presets.
        tab = _tool_json(server, "manage_tabs", {"action": "create", "name": "Knock Audit"})
        widget = _tool_json(
            server,
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab["tab_id"],
                "type": "instrument",
                "title": "RPM",
                "ids": ["rpm"],
            },
        )
        assert widget["type"] == "instrument"
        preset = _tool_json(server, "manage_presets", {"action": "save", "name": "My Knock Layout"})
        assert preset["name"] == "My Knock Layout"
        listed = _tool_json(server, "manage_presets", {"action": "list"})
        assert any(p["id"] == preset["preset_id"] for p in listed["presets"])

        # UI settings rejects forbidden CAN keys and accepts safe presentation keys.
        bad_settings = _call_tool(server, "update_ui_settings", {"can_id": "0x700"})
        assert bad_settings["isError"] is True
        good_settings = _tool_json(
            server,
            "update_ui_settings",
            {
                "theme": "day",
                "ui_rate": 30,
                "dock_visibility": {"channels": True},
                "agent": {"auto_compact": True},
            },
        )
        assert good_settings["updated"]["theme"] == "day"
        assert ctrl.settings.theme == "day"
        assert ctrl.settings.ui_rate == 30
        assert ctrl.settings.agent.auto_compact is True

        # capture_workbench_image returns MCP image content block.
        img_res = _call_tool(server, "capture_workbench_image", {"target": "window"})
        assert img_res["isError"] is False
        assert img_res["content"][0]["type"] == "image"
        assert img_res["content"][0]["mimeType"] == "image/png"
        assert base64.b64decode(img_res["content"][0]["data"]) == fake_png
    finally:
        ctrl.close()


def test_dynamic_plugin_mcp_servers_and_neutral_health_payload(tmp_path):
    class _PluginKbMcpExtension(McpExtensionProvider):
        extension_id = "acme.kb_mcp"
        display_name = "Acme KB MCP"

        def __init__(self) -> None:
            self.enabled_extra = True

        def register_tools(self, registry, bridge) -> None:
            del bridge
            registry.register(
                ToolSpec(
                    name="acme_ping",
                    description="Plugin-contributed read-only ping tool.",
                    input_schema={"type": "object", "properties": {}},
                    handler=lambda _a: {"pong": True},
                    read_only=True,
                )
            )

        def build_readonly_servers(self, agent_settings) -> dict[str, McpProtocolHandler]:
            del agent_settings
            if not self.enabled_extra:
                return {}
            reg = ToolRegistry()
            reg.register(
                ToolSpec(
                    name="lookup_did",
                    description="Lookup diagnostic DID metadata.",
                    input_schema={
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                    handler=lambda args: {"did": args.get("query", ""), "status": "ok"},
                    read_only=True,
                )
            )
            return {"acme_kb": McpProtocolHandler(reg)}

        def system_prompt_fragment(self, agent_settings=None) -> str:
            del agent_settings
            return "Acme plugin KB context available."

    ext = _PluginKbMcpExtension()
    mcp_exts = McpExtensionRegistry((ext,))
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=tmp_path / "artifacts")
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_plugin_servers=True,
        mcp_extensions=mcp_exts,
    )
    assert server.available_extra_servers() == ("acme_kb",)
    assert "acme_ping" in server.all_tool_names()
    assert "lookup_did" in server.all_tool_names()
    assert server.system_prompt_fragments() == ("Acme plugin KB context available.",)

    url = server.start(port=0)
    try:
        # Neutral health_payload() exposes PRODUCT_NAME, extraServers, and neutral_model=True.
        pub_health = server.health_payload(authenticated=False)
        assert pub_health["status"] == "ok"
        assert pub_health["product"] == PRODUCT_NAME
        assert "extraServers" not in pub_health

        auth_health = server.health_payload(authenticated=True)
        assert auth_health["product"] == PRODUCT_NAME
        assert auth_health["extraServers"] == ["acme_kb"]
        assert auth_health["dashboard"]["neutral_model"] is True

        # Serve dynamic plugin server over /agent-mcp/acme_kb with active turn grant.
        grant = server.grants.issue_connection("test-session")
        deactivate = grant.activate(read_only=True)
        try:
            req = Request(  # noqa: S310
                f"{url}/agent-mcp/acme_kb",
                data=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {"name": "lookup_did", "arguments": {"query": "0xF190"}},
                    }
                ).encode("utf-8"),
                method="POST",
                headers={
                    "Authorization": f"Bearer {grant.token}",
                    "Content-Type": "application/json",
                },
            )
            with urlopen(req, timeout=5.0) as resp:  # noqa: S310
                body = json.loads(resp.read().decode("utf-8"))
        finally:
            deactivate()
        assert body["result"]["isError"] is False
        parsed = json.loads(body["result"]["content"][0]["text"])
        assert parsed == {"did": "0xF190", "status": "ok"}

        # reload_plugin_servers() dynamically removes disabled plugin server.
        ext.enabled_extra = False
        assert server.reload_plugin_servers() == ()
        assert server.resolve_agent_server("acme_kb") is None
    finally:
        server.stop()
        ctrl.close()


def test_workspace_mcp_uses_plugin_host_widget_registry(tmp_path):
    from nulz.extensions import WidgetTypeSpec, default_widget_registry
    from nulz.workspace import TabSpec, WidgetSpec, Workspace

    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    for spec in (
        WidgetTypeSpec(
            type_id="rom3d",
            label="ROM 3D",
            category="calibration",
            default_w=12,
            default_h=6,
            validate_options=lambda opts: {
                "table_id": str(opts.get("table_id", "")),
                "normalized": True,
            },
        ),
        WidgetTypeSpec(
            type_id="rom2d",
            label="ROM 2D",
            category="calibration",
            default_w=10,
            default_h=5,
        ),
        WidgetTypeSpec(
            type_id="romparams",
            label="ROM Params",
            category="calibration",
            default_w=8,
            default_h=6,
        ),
        WidgetTypeSpec(
            type_id="custom_plugin_gauge",
            label="Custom Plugin Gauge",
            category="telemetry",
            default_w=6,
            default_h=4,
            validate_options=lambda opts: {
                "unit": str(opts.get("unit", "psi")),
                "validated": True,
            },
        ),
    ):
        ctrl.plugin_host.widgets.register(spec, replace=True)

    # Confirm plugin widget types are isolated from default_widget_registry().
    default_reg = default_widget_registry()
    assert not default_reg.has("rom3d")
    assert not default_reg.has("rom2d")
    assert not default_reg.has("romparams")
    assert not default_reg.has("custom_plugin_gauge")

    starter_tab = TabSpec(
        id="tab-rom-tuning",
        name="ROM Tuning",
        widgets=(
            WidgetSpec(id="w-rom3d", type="rom3d", title="3D", ids=(), x=0, y=0, w=12, h=6),
            WidgetSpec(id="w-rom2d", type="rom2d", title="2D", ids=(), x=12, y=0, w=10, h=5),
            WidgetSpec(
                id="w-romparams",
                type="romparams",
                title="Params",
                ids=(),
                x=0,
                y=6,
                w=8,
                h=6,
            ),
        ),
    )
    starter_ws = Workspace(active_tab_id=starter_tab.id, tabs=(starter_tab,))
    bridge = HeadlessWorkbenchBridge(
        ctrl,
        workspace=starter_ws,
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
        tab = _tool_json(server, "manage_tabs", {"action": "create", "name": "Telemetry"})
        _tool_json(
            server,
            "manage_tabs",
            {"action": "rename", "tab_id": tab["tab_id"], "name": "Telemetry 2"},
        )
        dup_tab = _tool_json(
            server,
            "manage_tabs",
            {"action": "duplicate", "tab_id": "tab-rom-tuning", "name": "ROM Copy"},
        )
        assert dup_tab["name"] == "ROM Copy"

        added = _tool_json(
            server,
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab["tab_id"],
                "type": "rom3d",
                "title": "Ignition 3D",
                "options": {"table_id": "ign_main"},
            },
        )
        assert added["type"] == "rom3d"
        ws_after_add = bridge.workspace()
        tel_tab = next(t for t in ws_after_add.tabs if t.id == tab["tab_id"])
        added_spec = next(w for w in tel_tab.widgets if w.id == added["widget_id"])
        assert added_spec.options == {"table_id": "ign_main", "normalized": True}

        _tool_json(
            server,
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab["tab_id"],
                "widget_id": added["widget_id"],
                "title": "Ignition 3D Updated",
                "options": {"table_id": "fuel_main"},
            },
        )
        dup_w = _tool_json(
            server,
            "manage_widgets",
            {"action": "duplicate", "tab_id": "tab-rom-tuning", "widget_id": "w-rom2d"},
        )
        assert dup_w["action"] == "duplicate"

        batch = _tool_json(
            server,
            "manage_widgets",
            {
                "action": "batch",
                "tab_id": tab["tab_id"],
                "operations": [
                    {"action": "add", "type": "rom2d", "title": "Boost 2D"},
                    {"action": "add", "type": "custom_plugin_gauge", "title": "Batch Gauge"},
                    {"action": "update", "widget_id": added["widget_id"], "title": "Ign Final"},
                    {"action": "remove", "widget_id": added["widget_id"]},
                ],
            },
        )
        assert batch["count"] == 4

        # Custom plugin widget types outside core built-ins must work for add and update too.
        custom_added = _tool_json(
            server,
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab["tab_id"],
                "type": "custom_plugin_gauge",
                "title": "Boost Gauge",
                "options": {"unit": "bar"},
            },
        )
        assert custom_added["type"] == "custom_plugin_gauge"
        tel_tab_after_custom = next(t for t in bridge.workspace().tabs if t.id == tab["tab_id"])
        custom_spec = next(
            w for w in tel_tab_after_custom.widgets if w.id == custom_added["widget_id"]
        )
        assert custom_spec.options == {"unit": "bar", "validated": True}
        _tool_json(
            server,
            "manage_widgets",
            {
                "action": "update",
                "tab_id": tab["tab_id"],
                "widget_id": custom_added["widget_id"],
                "type": "custom_plugin_gauge",
                "title": "Boost Gauge Updated",
                "options": {"unit": "kPa"},
            },
        )
        dyno_added = _tool_json(
            server,
            "manage_widgets",
            {
                "action": "add",
                "tab_id": tab["tab_id"],
                "type": "road_dyno",
                "title": "Road Dyno",
            },
        )
        assert dyno_added["type"] == "road_dyno"

        preset = _tool_json(
            server,
            "manage_presets",
            {"action": "save", "name": "ROM Layout"},
        )
        _tool_json(server, "manage_tabs", {"action": "delete", "tab_id": dup_tab["tab_id"]})
        applied = _tool_json(
            server,
            "manage_presets",
            {"action": "apply", "preset_id": preset["preset_id"]},
        )
        assert applied["preset_id"] == preset["preset_id"]
        assert any(t.id == dup_tab["tab_id"] for t in bridge.workspace().tabs)

        # Truly unknown widget types must still be rejected by runtime widget registry validation.
        bad = _call_tool(
            server,
            "manage_widgets",
            {"action": "add", "tab_id": tab["tab_id"], "type": "nonexistent_widget"},
        )
        assert bad["isError"] is True
        assert "validation_error" in bad["content"][0]["text"]
        assert "unknown widget type" in bad["content"][0]["text"].lower()

        bad_batch = _call_tool(
            server,
            "manage_widgets",
            {
                "action": "batch",
                "tab_id": tab["tab_id"],
                "operations": [{"action": "add", "type": "nonexistent_widget"}],
            },
        )
        assert bad_batch["isError"] is True
        assert "unknown widget type" in bad_batch["content"][0]["text"].lower()

        import pytest

        from nulz.mcp.errors import ValidationError
        from nulz.mcp.tools_write_common import _validate_workspace_or_raise

        bad_ws = Workspace(
            active_tab_id="tab-bad",
            tabs=(
                TabSpec(
                    id="tab-bad",
                    name="Bad",
                    widgets=(
                        WidgetSpec(
                            id="w-bad",
                            type="nonexistent_widget",
                            title="Bad",
                            ids=(),
                            x=0,
                            y=0,
                            w=4,
                            h=4,
                        ),
                    ),
                ),
            ),
        )
        with pytest.raises(ValidationError, match="unknown widget type"):
            _validate_workspace_or_raise(bad_ws, registry=ctrl.plugin_host.widgets)

        # Controllers without plugin_host.widgets fall back to default_widget_registry().
        from types import SimpleNamespace
        from typing import Any, cast

        from nulz.mcp.tools_write_common import _widget_registry

        fallback_bridge = SimpleNamespace(controller=SimpleNamespace)
        fallback_reg = _widget_registry(cast("Any", fallback_bridge))
        assert fallback_reg.has("instrument")
        assert not fallback_reg.has("rom3d")
    finally:
        ctrl.close()


def test_manage_presets_parity_and_legacy_restore_default_removal(tmp_path):
    from nulz_studio_sdk import PLUGIN_API_VERSION, PluginContext, PluginManifest

    from nulz import presets as dashboard_presets
    from nulz.channels import ChannelSpec
    from nulz.controller import PrimarySource
    from nulz.plugins import create_plugin_host
    from nulz.plugins.api import CanFrameDecoderProvider, PresetProvider
    from nulz.workspace import SessionPreset, TabSpec, WidgetSpec, Workspace

    plugin_ws = Workspace(
        active_tab_id="acme-tab",
        tabs=(
            TabSpec(
                id="acme-tab",
                name="Acme Track",
                widgets=(
                    WidgetSpec(
                        id="w-acme-rpm",
                        type="instrument",
                        title="Acme RPM",
                        ids=("acme_can_rpm",),
                        x=0,
                        y=0,
                        w=4,
                        h=3,
                    ),
                ),
            ),
        ),
    )

    class _AcmeCanDecoder(CanFrameDecoderProvider):
        decoder_id = "acme.can"
        display_name = "Acme CAN"

        def channel_defs(self) -> tuple[ChannelSpec, ...]:
            return (
                ChannelSpec(
                    key="acme_can_rpm",
                    label="Acme CAN RPM",
                    group="Engine",
                    unit="RPM",
                    digits=0,
                    semantics=("engine_speed",),
                    semantic_priority=10,
                ),
            )

        def decode_frame(
            self,
            can_id: int,
            data: bytes,
            *,
            is_extended_id: bool = False,
            timestamp: float = 0.0,
        ) -> dict[str, float] | None:
            del can_id, data, is_extended_id, timestamp
            return None

    class _AcmePresetProvider(PresetProvider):
        provider_id = "acme.presets"
        display_name = "Acme Presets"

        def presets(self) -> tuple[SessionPreset, ...]:
            return (
                SessionPreset(
                    id="acme-track",
                    name="Acme Track",
                    workspace=plugin_ws,
                    description="Plugin track preset",
                    builtin=True,
                ),
            )

    class _AcmePackPlugin:
        manifest = PluginManifest(
            plugin_id="acme.pack",
            name="Acme Pack",
            version="1.0.0",
            api_version=PLUGIN_API_VERSION,
            capabilities=("can_decoder", "preset"),
        )

        def register_core(self, ctx: PluginContext) -> None:
            ctx.register_can_decoder(_AcmeCanDecoder())
            ctx.register_preset(_AcmePresetProvider())

    host = create_plugin_host(include_entry_points=False, plugin_dirs=())
    host.register_builtin(_AcmePackPlugin())
    host.load_core(include_entry_points=False)

    ctrl = DashboardController(
        plugin_host=host,
        settings_path=tmp_path / "settings.json",
    )
    bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=tmp_path / "artifacts")
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    try:
        # 1. Schema omits legacy restore_default, and calling restore_default fails validation.
        spec = next(s for s in server.registry.list_specs() if s.name == "manage_presets")
        action_enum = spec.input_schema["properties"]["action"]["enum"]
        assert "restore_default" not in action_enum
        assert set(action_enum) == {"list", "save", "apply", "delete"}

        legacy_err = _call_tool(server, "manage_presets", {"action": "restore_default"})
        assert legacy_err["isError"] is True
        assert "validation_error" in legacy_err["content"][0]["text"]

        # 2. Save a user preset and verify list reports accurate builtin flags for all three tiers.
        saved = _tool_json(
            server,
            "manage_presets",
            {"action": "save", "name": "User Street", "description": "Custom layout"},
        )
        user_id = saved["preset_id"]
        listed = _tool_json(server, "manage_presets", {"action": "list"})
        by_id = {p["id"]: p for p in listed["presets"]}
        assert by_id[dashboard_presets.BUILTIN_PRESET_ID]["name"] == "Demo Preset"
        assert by_id[dashboard_presets.BUILTIN_PRESET_ID]["builtin"] is True
        assert by_id[dashboard_presets.BUILTIN_PRESET_ID]["tabs"] == 8
        assert by_id["acme-track"]["name"] == "Acme Track"
        assert by_id["acme-track"]["builtin"] is True
        assert by_id["acme-track"]["tabs"] == 1
        assert by_id[user_id]["name"] == "User Street"
        assert by_id[user_id]["builtin"] is False

        # 3. Apply plugin preset updates workspace, active_preset_*, and primary catalog source.
        applied_plugin = _tool_json(
            server,
            "manage_presets",
            {"action": "apply", "preset_id": "acme-track"},
        )
        assert applied_plugin == {
            "action": "apply",
            "preset_id": "acme-track",
            "name": "Acme Track",
        }
        assert bridge.workspace() == plugin_ws
        assert ctrl.settings.active_preset_id == "acme-track"
        assert ctrl.settings.active_preset_name == "Acme Track"
        assert ctrl.primary_source() == PrimarySource("can_decoder", "plugin:acme.pack")
        assert ctrl.catalog is not None
        assert "acme_can_rpm" in ctrl.catalog
        assert "engine_rpm" not in ctrl.catalog

        # 4. Apply built-in Demo Preset by name restores builtin_demo primary catalog source.
        applied_builtin = _tool_json(
            server,
            "manage_presets",
            {"action": "apply", "name": "Demo Preset"},
        )
        assert applied_builtin == {
            "action": "apply",
            "preset_id": dashboard_presets.BUILTIN_PRESET_ID,
            "name": "Demo Preset",
        }
        assert len(bridge.workspace().tabs) == 8
        assert ctrl.settings.active_preset_id == dashboard_presets.BUILTIN_PRESET_ID
        assert ctrl.settings.active_preset_name == "Demo Preset"
        assert ctrl.primary_source() == PrimarySource("builtin_demo", "builtin_demo")
        assert ctrl.catalog is not None
        assert "engine_rpm" in ctrl.catalog
        assert "acme_can_rpm" not in ctrl.catalog

        # 5. Apply user preset updates active_preset_* and preserves current primary source.
        applied_user = _tool_json(
            server,
            "manage_presets",
            {"action": "apply", "preset_id": user_id},
        )
        assert applied_user == {"action": "apply", "preset_id": user_id, "name": "User Street"}
        assert ctrl.settings.active_preset_id == user_id
        assert ctrl.settings.active_preset_name == "User Street"
        assert ctrl.primary_source() == PrimarySource("builtin_demo", "builtin_demo")

        # 6. save rejects colliding built-in or plugin preset_id with ValidationError.
        for protected_id in (dashboard_presets.BUILTIN_PRESET_ID, "acme-track"):
            collide_err = _call_tool(
                server,
                "manage_presets",
                {"action": "save", "preset_id": protected_id, "name": "Overwrite Attempt"},
            )
            assert collide_err["isError"] is True
            assert "validation_error" in collide_err["content"][0]["text"]

        # 7. delete rejects built-in and plugin presets by ID or name with ValidationError.
        for delete_args in (
            {"action": "delete", "preset_id": dashboard_presets.BUILTIN_PRESET_ID},
            {"action": "delete", "name": "Demo Preset"},
            {"action": "delete", "preset_id": "acme-track"},
            {"action": "delete", "name": "Acme Track"},
        ):
            del_err = _call_tool(server, "manage_presets", delete_args)
            assert del_err["isError"] is True
            assert "validation_error" in del_err["content"][0]["text"]

        # 8. delete removes active user preset cleanly and clears active_preset_*.
        deleted = _tool_json(server, "manage_presets", {"action": "delete", "preset_id": user_id})
        assert deleted == {"action": "delete", "deleted_preset_id": user_id}
        assert ctrl.settings.active_preset_id == ""
        assert ctrl.settings.active_preset_name == ""
        listed_after = _tool_json(server, "manage_presets", {"action": "list"})
        ids_after = {p["id"] for p in listed_after["presets"]}
        assert user_id not in ids_after
        assert dashboard_presets.BUILTIN_PRESET_ID in ids_after
        assert "acme-track" in ids_after
    finally:
        ctrl.close()


def test_manage_tabs_delete_selects_neighbor_and_reorder_skips_noop(tmp_path):
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    initial_tabs = tuple(TabSpec(id=f"tab-{idx}", name=f"Tab {idx}") for idx in range(4))
    ws = Workspace(active_tab_id="tab-2", tabs=initial_tabs)
    bridge = HeadlessWorkbenchBridge(ctrl, workspace=ws, artifacts_dir=tmp_path / "artifacts")
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    try:
        # Deleting an active middle tab selects its right neighbor, not tab-0.
        del_mid = _tool_json(server, "manage_tabs", {"action": "delete", "tab_id": "tab-2"})
        assert del_mid == {
            "action": "delete",
            "deleted_tab_id": "tab-2",
            "active_tab_id": "tab-3",
        }
        assert bridge.workspace().active_tab_id == "tab-3"

        # Deleting the active last tab selects its left neighbor.
        del_last = _tool_json(server, "manage_tabs", {"action": "delete", "tab_id": "tab-3"})
        assert del_last == {
            "action": "delete",
            "deleted_tab_id": "tab-3",
            "active_tab_id": "tab-1",
        }
        assert bridge.workspace().active_tab_id == "tab-1"

        # Deleting a tab when active_tab_id is dangling sanitizes it to a neighbor.
        bridge.commit_workspace(
            Workspace(
                active_tab_id="missing-tab",
                tabs=(
                    TabSpec(id="tab-a", name="A"),
                    TabSpec(id="tab-b", name="B"),
                    TabSpec(id="tab-c", name="C"),
                ),
            )
        )
        del_dangling = _tool_json(server, "manage_tabs", {"action": "delete", "tab_id": "tab-b"})
        assert del_dangling["active_tab_id"] == "tab-c"
        assert bridge.workspace().active_tab_id == "tab-c"

        # No-op reorder returns the clamped index without calling commit_workspace.
        with patch.object(bridge, "commit_workspace", wraps=bridge.commit_workspace) as mock_commit:
            noop_res = _tool_json(
                server,
                "manage_tabs",
                {"action": "reorder", "tab_id": "tab-c", "target_index": 99},
            )
            assert noop_res == {"action": "reorder", "tab_id": "tab-c", "index": 1}
            assert mock_commit.call_count == 0

            move_res = _tool_json(
                server,
                "manage_tabs",
                {"action": "reorder", "tab_id": "tab-c", "target_index": 0},
            )
            assert move_res == {"action": "reorder", "tab_id": "tab-c", "index": 0}
            assert mock_commit.call_count == 1
            assert [t.id for t in bridge.workspace().tabs] == ["tab-c", "tab-a"]
    finally:
        ctrl.close()
