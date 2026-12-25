"""Qt-free unit and integration tests for Phase 1 dashboard MCP server and RawBusMonitor."""

from __future__ import annotations

import io
import json
import socket
import sys
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

if TYPE_CHECKING:
    from pathlib import Path

from nulz import cli
from nulz import settings as dashboard_settings
from nulz.controller import DashboardController
from nulz.mcp import (
    AGENT_CLIENTS,
    MCP_TOKEN_ENV,
    MCP_URL_ENV,
    AgentGrants,
    AuthStore,
    ConflictError,
    DashboardMcpServer,
    HeadlessWorkbenchBridge,
    ReadResults,
    ToolActivity,
    ToolSpec,
    UiFocusSnapshot,
    build_connect_snippet,
    effective_transport,
    resolve_stdio_target,
    serve_stdio_proxy,
)
from nulz.model import FrameRecord
from nulz.raw_bus import RawBusMonitor, parse_hex_bytes, query_replay_raw_bus
from nulz.rom import (
    AxisDef,
    RomDefinition,
    RomIdDef,
    RomLiveTracker,
    RomSession,
    ScalingDef,
    TableDef,
)
from nulz.rom.checksums import (
    ChecksumRegistry,
    Subaru32BitDensoChecksumProvider,
    recalculate_rom_definition_checksums,
)
from nulz.rom.defs import XmlChecksumDef
from nulz.virtuals import VirtualParam


def _make_synthetic_rom_session(tmp_path: Path) -> RomSession:
    sc_deg = ScalingDef(units="deg", expression="x*0.5", to_raw="x*2", format="0.0")
    tbl = TableDef(
        id="0x0040:Main Timing",
        type="3D",
        name="Main Timing",
        category="Ignition",
        description="Synthetic 4x4 timing table.",
        address=0x40,
        storage_type="uint8",
        endian="big",
        size_x=4,
        size_y=4,
        scaling=sc_deg,
        x_axis=AxisDef(
            kind="static",
            name="Load",
            address=None,
            storage_type="uint8",
            endian="big",
            length=4,
            scaling=ScalingDef(units="%", expression="x", to_raw="x"),
            static_values=(20.0, 40.0, 60.0, 80.0),
            channel_key="engine_load_pct",
        ),
        y_axis=AxisDef(
            kind="static",
            name="RPM",
            address=None,
            storage_type="uint8",
            endian="big",
            length=4,
            scaling=ScalingDef(units="RPM", expression="x", to_raw="x"),
            static_values=(1000.0, 2000.0, 3000.0, 4000.0),
            channel_key="engine_rpm",
        ),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="SYNTH01",
            internal_id_address=0x00,
            internal_id_string="SYNTH01",
            file_size=0x80,
        ),
        checksum_layout=None,
        tables=(tbl,),
        xml_checksums=(XmlChecksumDef(type="subarudbw", start=0x00, end=0x7F, sum_loc=0x7C),),
    )
    reg = ChecksumRegistry((Subaru32BitDensoChecksumProvider(),))
    buf = bytearray(0x80)
    buf[0:7] = b"SYNTH01"
    for idx in range(16):
        buf[0x40 + idx] = 20 + idx
    valid_bytes = recalculate_rom_definition_checksums(bytes(buf), rom_def, registry=reg)
    rom_path = tmp_path / "SYNTH01.bin"
    rom_path.write_bytes(valid_bytes)
    return RomSession(rom_def, valid_bytes, source_path=rom_path, checksum_registry=reg)


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: object | None = None,
) -> tuple[int, Any]:
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    raw = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=raw, method=method, headers=headers)  # noqa: S310
    try:
        with urlopen(req, timeout=5.0) as resp:  # noqa: S310
            data = resp.read()
            return resp.status, (json.loads(data.decode("utf-8")) if data.strip() else None)
    except HTTPError as error:
        data = error.read()
        parsed = None
        if data.strip():
            try:
                parsed = json.loads(data.decode("utf-8"))
            except ValueError:
                parsed = None
        return error.code, parsed


def _make_controller(tmp_path: Path) -> DashboardController:
    return DashboardController(
        settings_path=tmp_path / "settings.json",
    )


def test_raw_bus_monitor_snapshot_summary_and_wait():
    mon = RawBusMonitor(capacity=64)
    mon.record_raw(
        arbitration_id=0x180, data=b"\x10\x20\x00\x00", timestamp=1.0, received_monotonic=1.0
    )
    mon.record_raw(
        arbitration_id=0x180, data=b"\x10\x25\x00\x01", timestamp=1.1, received_monotonic=1.1
    )
    mon.record_raw(
        arbitration_id=0x18DAF110,
        data=b"\x02\x22\x11",
        timestamp=1.2,
        received_monotonic=1.2,
        is_extended_id=True,
        direction="tx",
    )
    mon.record_raw(
        arbitration_id=0x001,
        data=b"\xff",
        timestamp=1.3,
        received_monotonic=1.3,
        is_error_frame=True,
    )

    snap = mon.snapshot_frames(can_ids=[0x180])
    assert snap["matched_count"] == 2
    assert [f["can_id_hex"] for f in snap["frames"]] == ["0x180", "0x180"]

    ext_snap = mon.snapshot_frames(
        extended=True, direction="tx", payload_prefix=parse_hex_bytes("02 22")
    )
    assert ext_snap["matched_count"] == 1
    assert ext_snap["frames"][0]["can_id_hex"] == "0x18DAF110"

    summary = mon.summarize()
    assert summary["error_frames"] == 1
    assert summary["distinct_ids"] == 2
    row_180 = next(r for r in summary["ids"] if r["can_id"] == 0x180)
    assert row_180["count"] == 2
    assert row_180["changed_byte_indices"] == [1, 3]
    assert row_180["changed_bytes_mask"] == "0x0A"
    assert row_180["rate_hz"] == pytest.approx(10.0, rel=1e-2)

    # Background producer wakes wait_frames immediately.
    since = mon.latest_seq()

    def _emit_later():
        time.sleep(0.05)
        mon.record_raw(arbitration_id=0x7E8, data=b"\x04\x62\x12\x34", timestamp=2.0)

    t = threading.Thread(target=_emit_later, daemon=True)
    t.start()
    waited = mon.wait_frames(can_ids=[0x7E8], since_seq=since, timeout_s=2.0)
    t.join(timeout=1.0)
    assert waited["timed_out"] is False
    assert waited["matched_count"] == 1
    assert waited["frames"][0]["data_hex"] == "04 62 12 34"


def test_raw_bus_monitor_replay_trc_support(tmp_path):
    trc = tmp_path / "sample.trc"
    trc.write_text(
        ";$FILEVERSION=1.1\n"
        ";$STARTTIME=45000.0\n"
        "     1)      10.0  Rx         0180  4  11 22 33 44\n"
        "     2)      20.0  Tx         07E0  8  02 09 04 00 00 00 00 00\n"
        "     3)      30.0  Rx         07E8  8  10 13 49 04 01 31 4A 4B\n",
        encoding="utf-8",
    )

    class _FakeTimeline:
        kind = "trc"
        path = trc

    res = query_replay_raw_bus(_FakeTimeline(), mode="frames", can_ids=[0x7E0, 0x7E8])
    assert res["source"] == "replay"
    assert res["matched_count"] == 2
    assert res["frames"][0]["dir"] == "tx"
    assert res["frames"][1]["can_id_hex"] == "0x7E8"

    summary = query_replay_raw_bus(_FakeTimeline(), mode="summary")
    assert summary["distinct_ids"] == 3


def test_read_results_pagination_and_revision_conflict():
    cache = ReadResults()
    payload = {"items": [f"item-{i:04d}" for i in range(60)]}
    page1 = cast(
        "dict[str, Any]",
        cache.read(
            lambda: payload,
            {"offset": 0, "limit": 200},
            tool="list_channels",
            args={"group": "Engine"},
        ),
    )
    assert page1["nextOffset"] == 200
    assert page1["next"]["arguments"]["expected_revision"] == page1["revision"]

    page2 = cast(
        "dict[str, Any]",
        cache.read(
            lambda: payload,
            {
                "offset": page1["nextOffset"],
                "limit": 200,
                "expected_revision": page1["revision"],
            },
            tool="list_channels",
            args={"group": "Engine"},
        ),
    )
    assert page2["revision"] == page1["revision"]
    assert page2["text"] != page1["text"]

    # Wrong expected_revision against fresh producer raises ConflictError.
    with pytest.raises(ConflictError):
        cache.read(
            lambda: {"items": ["changed"]},
            {"offset": 0, "limit": 200, "expected_revision": "stale-rev"},
            tool="list_channels",
            args={"group": "Engine"},
        )


def test_agent_settings_round_trip_and_no_secret_fields(tmp_path):
    path = tmp_path / "settings.json"
    saved = dashboard_settings.Settings(
        agent=dashboard_settings.AgentSettings(
            mcp_auto_start=False,
            mcp_port=48001,
            engine="codex",
            cli_paths={"codex": "/opt/homebrew/bin/codex"},
            model="gpt-5.4",
            effort="high",
            fast=True,
            mcp_scope="dashboard_only",
            cli_tool_policy="mcp_only",
            rom_edit_policy="confirm",
            auto_compact=True,
            repo_root=str(tmp_path / "repo"),
        )
    )
    dashboard_settings.save(path, saved)
    raw_doc = json.loads(path.read_text(encoding="utf-8"))
    assert "token" not in json.dumps(raw_doc).lower()
    loaded = dashboard_settings.load(path)
    assert loaded.agent == saved.agent


def test_http_mcp_server_auth_grants_and_all_phase1_tools(tmp_path):
    ctrl = _make_controller(tmp_path)
    try:
        # Populate live samples, raw CAN frames, virtual channel, ROM session, and tracker.
        ctrl.history.append(1.0, {"engine_rpm": 2000.0, "throttle_pct": 25.0, "afr": 14.7})
        ctrl.history.append(2.0, {"engine_rpm": 4500.0, "throttle_pct": 90.0, "afr": 12.6})
        ctrl.history.append(3.0, {"engine_rpm": 5500.0, "throttle_pct": 95.0, "afr": 12.4})
        ctrl.raw_bus_monitor.record_frame(
            FrameRecord(
                arbitration_id=0x180,
                data=b"\x20\x00\x00\x00\x00\x00\x00\x00",
                timestamp=1.0,
                received_monotonic=1.0,
            )
        )
        ws = replace(
            dashboard_settings.effective_workspace(ctrl.settings),
            virtuals=(
                VirtualParam(
                    id="v1",
                    name="RPM k",
                    alias="rpm_k",
                    formula="engine_rpm / 1000.0",
                    unit="krpm",
                ),
            ),
        )
        ctrl.settings = dashboard_settings.Settings(workspace=ws)
        ctrl.sync_workspace_runtime()

        rom_session = _make_synthetic_rom_session(tmp_path)
        tracker = RomLiveTracker()
        tracker.set_session(rom_session)
        first_3d = next(t for t in rom_session.definition.tables if t.type == "3D")
        tracker.watch_table(first_3d.id)

        bridge = HeadlessWorkbenchBridge(
            ctrl,
            workspace=ws,
            rom_session=rom_session,
            rom_tracker=tracker,
            ui_focus=UiFocusSnapshot(
                focused_widget_id="w-1",
                focused_widget_type="rom3d",
                active_rom_table_id=first_3d.id,
                selected_rom_cells=((1, 2), (1, 3)),
                visible_docks=("channels",),
            ),
        )
        auth = AuthStore(config_dir=tmp_path / "cfg")
        if sys.platform != "win32":
            assert (auth.auth_path.stat().st_mode & 0o777) == 0o600
        grants = AgentGrants()
        server = DashboardMcpServer(bridge, auth=auth, grants=grants, port=0)
        # Register a dummy mutating tool to verify read-only grant enforcement.
        server.registry.register(
            ToolSpec(
                name="_test_mutating",
                description="test mutating tool",
                input_schema={"type": "object", "properties": {}},
                handler=lambda _a: {"ok": True},
                read_only=False,
            )
        )
        base_url = server.start()
        try:
            # 1. /health public vs authenticated
            st, body = _http_json(f"{base_url}/health")
            assert st == 200 and body["status"] == "ok" and "mcpUrl" not in body
            st, body = _http_json(f"{base_url}/health", token=auth.token)
            assert st == 200 and body["mcpUrl"] == f"{base_url}/mcp"
            assert body["dashboard"]["rom"] == rom_session.definition.rom_id.xmlid

            # 2. /mcp rejects missing or invalid token
            st, _ = _http_json(
                f"{base_url}/mcp",
                method="POST",
                body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert st == 401

            # 3. initialize & tools/list
            st, init = _http_json(
                f"{base_url}/mcp",
                method="POST",
                token=auth.token,
                body={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                },
            )
            assert st == 200
            assert init["result"]["protocolVersion"] == "2025-06-18"

            st, listed = _http_json(
                f"{base_url}/mcp",
                method="POST",
                token=auth.token,
                body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            tool_names = {t["name"] for t in listed["result"]["tools"]}
            expected_phase1 = {
                "get_dashboard_state",
                "list_channels",
                "get_protocol_info",
                "get_live_snapshot",
                "query_series",
                "compute_channel_stats",
                "list_events",
                "get_acceleration_runs",
                "list_virtuals",
                "get_rom_info",
                "list_rom_tables",
                "read_rom_table",
                "get_rom_diff",
                "get_rom_tracker_state",
                "get_workspace",
                "monitor_can_bus",
            }
            assert expected_phase1.issubset(tool_names)

            def _call(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
                status, resp = _http_json(
                    f"{base_url}/mcp",
                    method="POST",
                    token=auth.token,
                    body={
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments or {}},
                    },
                )
                assert status == 200
                assert resp["result"]["isError"] is False, resp
                return json.loads(resp["result"]["content"][0]["text"])

            # 4. Exercise every Phase 1 read-only tool
            state = _call("get_dashboard_state", {"section": "ui"})
            assert state["ui"]["active_rom_table_id"] == first_3d.id
            assert state["ui"]["selected_rom_cells"] == [[1, 2], [1, 3]]

            assert "bitrate" in _call("get_protocol_info")
            assert _call("list_channels", {"search": "rpm"})["count"] >= 1
            assert "values" in _call("get_live_snapshot", {"channels": ["engine_rpm"]})
            series = _call(
                "query_series",
                {"channels": ["engine_rpm", "throttle_pct"], "t_start": 0.0, "t_end": 5.0},
            )
            assert series["raw_sample_count"] == 3
            stats = _call(
                "compute_channel_stats",
                {
                    "channels": ["afr"],
                    "t_start": 0.0,
                    "t_end": 5.0,
                    "where": [{"channel": "throttle_pct", "op": ">=", "value": 80}],
                },
            )
            assert stats["matched_samples"] == 2
            assert stats["stats"]["afr"]["min"] == pytest.approx(12.4)
            assert _call("list_events")["count"] == 0
            assert _call("get_acceleration_runs")["count"] >= 2
            assert _call("list_virtuals")["count"] == 1
            assert _call("get_rom_info")["checksums"]["all_ok"] is True
            assert _call("list_rom_tables", {"kind": "3D"})["count"] >= 1
            tbl_data = _call(
                "read_rom_table",
                {"table_id": first_3d.id, "row_range": [0, 2], "col_range": [0, 2]},
            )
            assert len(tbl_data["values"]) == 2 and len(tbl_data["values"][0]) == 2
            assert _call("get_rom_diff", {"against": "stock"})["changed_tables"] == 0
            assert _call("get_rom_tracker_state", {"table_id": first_3d.id})["watched"] is True
            assert "workspace" in _call("get_workspace")
            can_res = _call("monitor_can_bus", {"mode": "frames", "can_ids": ["0x180"]})
            assert can_res["matched_count"] == 1

            # 5. AgentGrants: 403 outside active turn, read-only enforcement & activity inside turn
            conn = grants.issue_connection("sess-1")
            st, _ = _http_json(
                f"{base_url}/agent-mcp/dashboard",
                method="POST",
                token=conn.token,
                body={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_dashboard_state", "arguments": {}},
                },
            )
            assert st == 403

            activities: list[ToolActivity] = []
            deactivate = conn.activate(on_activity=activities.append, read_only=True)
            try:
                st, ro_list = _http_json(
                    f"{base_url}/agent-mcp/dashboard",
                    method="POST",
                    token=conn.token,
                    body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                )
                assert st == 200
                ro_names = {t["name"] for t in ro_list["result"]["tools"]}
                assert "_test_mutating" not in ro_names

                st, denied = _http_json(
                    f"{base_url}/agent-mcp/dashboard",
                    method="POST",
                    token=conn.token,
                    body={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "_test_mutating", "arguments": {}},
                    },
                )
                assert st == 200 and denied["result"]["isError"] is True

                st, ok_resp = _http_json(
                    f"{base_url}/agent-mcp/dashboard",
                    method="POST",
                    token=conn.token,
                    body={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "get_dashboard_state",
                            "arguments": {"section": "summary"},
                        },
                    },
                )
                assert st == 200 and ok_resp["result"]["isError"] is False
                assert len(activities) == 1 and activities[0].tool == "get_dashboard_state"
            finally:
                deactivate()
                conn.revoke()

            # 6. --mcp-stdio proxy end-to-end via auto-discovered runtime + auth files
            endpoint, disc_token = resolve_stdio_target(environ={}, config_dir=tmp_path / "cfg")
            assert endpoint == f"{base_url}/mcp"
            assert disc_token == auth.token

            stdin_buf = io.StringIO(
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
                + "\n"
                + json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "get_protocol_info", "arguments": {}},
                    }
                )
                + "\n"
            )
            stdout_buf = io.StringIO()
            rc = serve_stdio_proxy(stdin_buf, stdout_buf, endpoint=endpoint, token=disc_token)
            assert rc == 0
            lines = [
                json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()
            ]
            assert len(lines) == 2
            assert lines[0]["result"] == {}
            assert lines[1]["result"]["isError"] is False
        finally:
            server.stop()
            assert not auth.runtime_path.exists()
    finally:
        ctrl.close()


def test_preferred_port_conflict_falls_back_to_ephemeral(tmp_path):
    ctrl = _make_controller(tmp_path)
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]
    try:
        bridge = HeadlessWorkbenchBridge(ctrl)
        auth = AuthStore(config_dir=tmp_path / "cfg")
        server = DashboardMcpServer(bridge, auth=auth, port=busy_port, write_runtime_file=False)
        url = server.start()
        try:
            assert server.port is not None
            assert server.port != busy_port
            assert url == f"http://127.0.0.1:{server.port}"
        finally:
            server.stop()
    finally:
        blocker.close()
        ctrl.close()


def test_loopback_bind_skips_reverse_dns_lookup(tmp_path, monkeypatch):
    def _forbid_dns(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("must not perform reverse DNS on loopback bind")

    monkeypatch.setattr(socket, "getfqdn", _forbid_dns)
    monkeypatch.setattr(socket, "gethostbyaddr", _forbid_dns)

    ctrl = _make_controller(tmp_path)
    try:
        bridge = HeadlessWorkbenchBridge(ctrl)
        auth = AuthStore(config_dir=tmp_path / "cfg")
        server = DashboardMcpServer(bridge, auth=auth, port=0, write_runtime_file=False)
        url = server.start()
        try:
            assert server.running is True
            assert server.port is not None and server.port > 0
            assert server._httpd is not None
            assert server._httpd.server_name == "127.0.0.1"
            assert server._httpd.server_port == server.port
            status, body = _http_json(f"{url}/health")
            assert status == 200
            assert body["status"] == "ok"
        finally:
            server.stop()
    finally:
        ctrl.close()


def test_cli_mcp_stdio_parsing_and_conflicts(tmp_path):
    plan = cli.parse_cli(["--mcp-stdio", "--settings", str(tmp_path / "settings.json")])
    assert isinstance(plan, cli.McpStdioProxy)
    assert plan.config_dir == tmp_path

    with pytest.raises(SystemExit):
        cli.parse_cli(["--mcp-stdio", "--demo"])


def test_connect_snippets_cover_all_six_clients():
    base = "http://127.0.0.1:47821"
    tok = "secret-token-value"
    assert effective_transport("claude", "desktop", "http") == "stdio"
    for client in AGENT_CLIENTS:
        for mode in ("cli", "desktop"):
            for transport in ("http", "stdio"):
                snippet = build_connect_snippet(
                    client,
                    base_url=base,
                    token=tok,
                    mode=mode,
                    transport=transport,
                    stdio_command=["/app/nulz", "--mcp-stdio"],
                )
                assert tok in snippet
                chosen = effective_transport(client, mode, transport)
                if chosen == "stdio":
                    assert "--mcp-stdio" in snippet
                    assert MCP_URL_ENV in snippet and MCP_TOKEN_ENV in snippet
                else:
                    assert f"{base}/mcp" in snippet


def test_mcp_list_recordings_open_loop_and_replay_markers(tmp_path):
    from nulz.mcp.protocol import ToolRegistry
    from nulz.mcp.tools_read import register_read_tools
    from nulz.mcp.tools_write import register_write_tools

    # Record a small real MLG file in tmp_path/logs.
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    mlg_path = logs_dir / "pull_20261206.mlg"
    ctrl = _make_controller(tmp_path)
    try:
        ctrl.store_settings(last_dirs={"logs": str(logs_dir)})
        ctrl.start_demo()
        ctrl.start_recording(mlg_path, force=True)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 0.8:
            ctrl.pump()
            time.sleep(0.01)
        ctrl.stop_recording()
        ctrl.stop_source()
        ctrl.drain_until_idle(timeout=5.0)
        assert mlg_path.is_file()

        bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=tmp_path / "art")
        reg = ToolRegistry()
        read_cache = ReadResults()
        register_read_tools(reg, bridge, read_cache)
        register_write_tools(reg, bridge)

        def _call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            spec = reg.get(name)
            assert spec is not None, f"missing tool {name}"
            return spec.handler(arguments)

        # 1. Discover recording via list_recordings.
        listed = _call("list_recordings", {"search": "pull"})
        assert listed["count"] >= 1
        assert listed["recordings"][0]["path"] == str(mlg_path.resolve())

        # 2. Open with atomic loop bounds and verify loop + seek.
        opened = _call(
            "control_replay",
            {
                "action": "open",
                "path": str(mlg_path),
                "loop_in": 0.1,
                "loop_out": 0.4,
                "paused": True,
            },
        )
        assert opened["loop"] is True
        assert opened["loop_in"] == pytest.approx(0.1)
        assert opened["loop_out"] <= opened["duration_s"]
        assert opened["position_s"] == pytest.approx(0.1, abs=0.05)

        # 3. Place batch markers in replay, rename, remove, and clear.
        added = _call(
            "manage_markers",
            {
                "action": "add",
                "markers": [
                    {"time_s": 0.15, "label": "WOT start"},
                    {"time_s": 0.3, "label": "Knock dip"},
                ],
            },
        )
        assert added["count"] == 2
        recs_with_sidecar = _call("list_recordings", {"directory": str(logs_dir)})
        assert recs_with_sidecar["recordings"][0]["has_markers_sidecar"] is True
        ev_list = _call("list_events", {"kinds": ["Manual"]})
        assert [e["label"] for e in ev_list["events"]] == ["WOT start", "Knock dip"]

        renamed = _call(
            "manage_markers",
            {"action": "rename", "time_s": 0.3, "label": "Knock dip", "new_label": "Knock event"},
        )
        assert renamed["marker"]["label"] == "Knock event"

        removed = _call("manage_markers", {"action": "remove", "time_s": 0.15})
        assert removed["marker"]["label"] == "WOT start"
        assert len(_call("list_events", {"kinds": ["Manual"]})["events"]) == 1

        cleared = _call("manage_markers", {"action": "clear"})
        assert cleared["removed_count"] == 1
        assert _call("list_events", {"kinds": ["Manual"]})["events"] == []
        recs_after_clear = _call("list_recordings", {"directory": str(logs_dir)})
        assert recs_after_clear["recordings"][0]["has_markers_sidecar"] is False
    finally:
        ctrl.close()
