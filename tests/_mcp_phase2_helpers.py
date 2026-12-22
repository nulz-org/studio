"""Shared synthetic ROM and fake PCAN helpers for Phase 2 MCP tests."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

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
from nulz.sources import ControlMailbox

if TYPE_CHECKING:
    from pathlib import Path

    from nulz.controller import DashboardController
    from nulz.mcp.server import DashboardMcpServer


class _DummyAliveThread:
    def is_alive(self) -> bool:
        return True


def _make_synthetic_rom_session(tmp_path: Path) -> RomSession:
    buf = bytearray(0x200)
    # 3D 3x3 uint8 table at 0x20: values 10..18
    for i in range(9):
        buf[0x20 + i] = 10 + i
    # X axis (3 uint16 BE) at 0x40: 1000, 2000, 3000 RPM
    for idx, val in enumerate((1000, 2000, 3000)):
        buf[0x40 + idx * 2 : 0x40 + idx * 2 + 2] = val.to_bytes(2, "big")
    # Y axis (3 uint8) at 0x50: 20, 50, 80 load
    for idx, val in enumerate((20, 50, 80)):
        buf[0x50 + idx] = val
    # Switch at 0x60 (1 byte)
    buf[0x60] = 0x00
    # Bitwise at 0x70 (1 byte)
    buf[0x70] = 0x01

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
    )
    tbl_3d = TableDef(
        id="ign_main",
        type="3D",
        name="High-Octane Ignition Map",
        category="Ignition",
        description="Synthetic 3D ignition map",
        address=0x20,
        storage_type="uint8",
        endian="big",
        size_x=3,
        size_y=3,
        scaling=ScalingDef(units="deg", expression="x", to_raw="x"),
        x_axis=x_axis,
        y_axis=y_axis,
    )
    tbl_sw = TableDef(
        id="sw_limiter",
        type="Switch",
        name="Speed Limiter Switch",
        category="Switches",
        description="Synthetic switch",
        address=0x60,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        states=(
            SwitchStateDef(name="Stock", data=b"\x00"),
            SwitchStateDef(name="Disabled", data=b"\x01"),
        ),
    )
    tbl_bw = TableDef(
        id="bw_flags",
        type="BitwiseSwitch",
        name="Feature Flags",
        category="Switches",
        description="Synthetic bitwise switch",
        address=0x70,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        bits=(
            BitDef(name="Bit0", position=0),
            BitDef(name="Bit1", position=1),
        ),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="TEST01",
            internal_id_address=0,
            internal_id_string="TEST01",
            make="Generic",
            model="Bench",
            submodel="Synth",
            memmodel="SIM",
            file_size=len(buf),
        ),
        checksum_layout=None,
        tables=(tbl_3d, tbl_sw, tbl_bw),
    )
    rom_path = tmp_path / "test_stock.bin"
    rom_path.write_bytes(bytes(buf))
    return RomSession(rom_def, bytes(buf), source_path=rom_path)


def _call_tool(server: DashboardMcpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    resp = server.protocol.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        read_only=False,
    )
    assert isinstance(resp, dict)
    assert "result" in resp, resp
    return cast("dict[str, Any]", resp["result"])


def _tool_json(server: DashboardMcpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = _call_tool(server, name, arguments)
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


def _attach_fake_active_pcan(
    ctrl: DashboardController, *, listen_only: bool = False
) -> ControlMailbox:
    mailbox = ControlMailbox(capacity=32)
    ctrl.player = None
    ctrl.demo_source = False
    ctrl.worker = cast("Any", _DummyAliveThread())
    ctrl.control_requests = mailbox
    ctrl.control_active = not listen_only
    ctrl.pcan_channel = "PCAN_USBBUS1"
    ctrl.pcan_listen_only = listen_only
    return mailbox
