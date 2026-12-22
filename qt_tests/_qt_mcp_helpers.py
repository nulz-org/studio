"""Shared synthetic ROM, MCP extension, and HTTP helpers for offscreen Qt MCP tests."""

from __future__ import annotations

import json
import struct
from typing import TYPE_CHECKING, Any
from urllib.request import Request, urlopen

from PySide6.QtWidgets import QApplication

from nulz.mcp.protocol import McpProtocolHandler, ToolRegistry, ToolSpec
from nulz.plugins.api import McpExtensionProvider

if TYPE_CHECKING:
    from pathlib import Path


def ensure_qt_app(name: str = "pytest-qt-mcp") -> QApplication:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([name])
    return app


def create_synthetic_rom_and_pack(tmp_path: Path, *, prefix: str = "syn") -> tuple[Path, Path]:
    """Create a compact synthetic ROM binary and nulz-json definition pack in ``tmp_path``."""
    rom_size = 0x1000
    pack_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYN01",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYN01",
                    "ecu_id": "SYN-ECU-01",
                    "make": "Generic",
                    "model": "BenchECU",
                    "submodel": "I4-2000",
                    "memmodel": "MCU32",
                    "endian": "big",
                    "file_size": rom_size,
                },
                "tables": [
                    {
                        "id": "tbl-ign-3d",
                        "type": "3D",
                        "name": "Main Ignition Timing",
                        "category": "Ignition",
                        "description": "Primary ignition timing advance table.",
                        "address": 0x0100,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "scaling": {
                            "units": "deg",
                            "expression": "x-20",
                            "to_raw": "x+20",
                            "format": "0.0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Engine Load",
                            "address": 0x0080,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_load_pct",
                            "scaling": {
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "Engine Speed",
                            "address": 0x0090,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_rpm",
                            "scaling": {
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "tbl-idle-2d",
                        "type": "2D",
                        "name": "Target Idle Speed",
                        "category": "Idle",
                        "description": "Target idle speed curve.",
                        "address": 0x0200,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "scaling": {
                            "units": "RPM",
                            "expression": "x*25",
                            "to_raw": "x/25",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Coolant Temp",
                            "address": 0x0210,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "coolant_temp_c",
                            "scaling": {
                                "units": "C",
                                "expression": "x-40",
                                "to_raw": "x+40",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "tbl-rev-1d",
                        "type": "1D",
                        "name": "Rev Limiter",
                        "category": "Limits",
                        "address": 0x0220,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {
                            "units": "RPM",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    },
                ],
            }
        ],
    }
    pack_path = tmp_path / f"{prefix}-rom-defs.json"
    pack_path.write_text(json.dumps(pack_doc, indent=2) + "\n", encoding="utf-8")

    buf = bytearray(rom_size)
    buf[0x0010:0x0015] = b"SYN01"
    buf[0x0080:0x0084] = bytes([20, 45, 70, 95])
    struct.pack_into(">4H", buf, 0x0090, 1200, 2400, 4200, 6200)
    buf[0x0100:0x0110] = bytes(range(25, 41))
    buf[0x0200:0x0204] = bytes([48, 38, 32, 28])
    buf[0x0210:0x0214] = bytes([40, 70, 110, 130])
    struct.pack_into(">H", buf, 0x0220, 7000)

    rom_path = tmp_path / f"{prefix}-syn01.bin"
    rom_path.write_bytes(bytes(buf))
    return pack_path, rom_path


class DynamicBenchMcpExtension(McpExtensionProvider):
    """Dynamic plugin MCP extension with a custom tool, read-only server, and prompt fragment."""

    extension_id = "test.bench_mcp"
    display_name = "Bench Knowledge MCP"

    def register_tools(self, registry: ToolRegistry, bridge) -> None:
        del bridge
        registry.register(
            ToolSpec(
                name="bench_ping",
                description="Return bench plugin status.",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                read_only=True,
                handler=lambda _args: {"ok": True, "source": "bench_plugin"},
            )
        )

    def build_readonly_servers(self, agent_settings):
        del agent_settings
        reg = ToolRegistry()
        reg.register(
            ToolSpec(
                name="bench_lookup",
                description="Lookup synthetic bench reference entry.",
                input_schema={
                    "type": "object",
                    "properties": {"topic": {"type": "string"}},
                    "additionalProperties": False,
                },
                read_only=True,
                handler=lambda args: {"topic": args.get("topic", ""), "note": "synthetic-kb-hit"},
            )
        )
        return {
            "bench_kb": McpProtocolHandler(
                reg,
                server_name="bench_kb",
                instructions="Synthetic read-only plugin knowledge server.",
            )
        }

    def system_prompt_fragment(self, agent_settings=None) -> str:
        del agent_settings
        return "Bench KB plugin active: use bench_kb/bench_lookup for synthetic references."


def post_mcp(
    base_url: str,
    token: str,
    payload: dict[str, Any],
    *,
    endpoint: str = "/mcp",
) -> dict[str, Any]:
    url = f"{base_url}{endpoint}"
    if not url.startswith(("http://127.0.0.1:", "http://localhost:")):
        raise ValueError(f"Unexpected non-loopback MCP URL: {url}")
    req = Request(  # noqa: S310
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urlopen(req, timeout=5.0) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))
