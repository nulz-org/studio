"""Unit regression tests for plugin hot-reload across MCP, ROM, tracker, model, and replay."""

from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from nulz_studio_sdk import (
    BUILTIN_TOOL_OWNER,
    AxisBindingRule,
    ChecksumProvider,
    ChecksumRegistry,
    ChecksumReport,
    EventRecord,
    EventRule,
    EventRuleProvider,
    McpExtensionProvider,
    McpProtocolHandler,
    OverlayTableSpec,
    PluginHost,
    PresetProvider,
    RomDefinitionOverlay,
    RomDefinitionOverlayProvider,
    RomDefinitionOverlayRegistry,
    RomImageResolution,
    RomImageResolverRegistry,
    ToolRegistry,
    ToolSpec,
)

from nulz import settings as dashboard_settings
from nulz._replay_timelines import CsvTimeline, FrameTimeline
from nulz.controller import DashboardController
from nulz.csv_log import CsvLogProvider
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.server import DashboardMcpServer
from nulz.model import FrameRecord
from nulz.rom.defs import load_definition_pack
from nulz.rom.engine import RomSession
from nulz.rom.manager import RomSessionManager
from nulz.rom.tracker import RomLiveTracker


def _make_tool(name: str, value: str, *, read_only: bool = True) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=f"Tool {name} ({value})",
        input_schema={"type": "object", "properties": {}},
        handler=lambda _args, v=value: {"value": v},
        read_only=read_only,
    )


def _dummy_chat_broker() -> Any:
    class _Broker:
        def ask_user_question(self, _questions: Any, *, title: str = "") -> dict[str, Any]:
            del title
            return {"answers": []}

        def read_attachment(
            self,
            attachment_id: str,
            *,
            session_id: str = "",
            offset: int = 0,
            limit: int = 200,
        ) -> dict[str, Any]:
            del attachment_id, session_id, offset, limit
            return {}

        def manage_agreements(
            self,
            action: str,
            *,
            agreement_id: str = "",
            title: str = "",
            detail: str = "",
            include_revoked: bool = False,
            session_id: str = "",
        ) -> dict[str, Any]:
            del action, agreement_id, title, detail, include_revoked, session_id
            return {}

        def set_session_title(self, title: str, *, session_id: str = "") -> dict[str, Any]:
            del title, session_id
            return {}

    return _Broker()


class _MutableMcpExtension(McpExtensionProvider):
    def __init__(
        self,
        extension_id: str,
        *,
        tools: tuple[ToolSpec, ...] = (),
        servers: dict[str, McpProtocolHandler] | None = None,
        fail_tools: bool = False,
        fail_servers: bool = False,
    ) -> None:
        self.extension_id = extension_id
        self.display_name = extension_id
        self._tools = tools
        self._servers = servers or {}
        self._fail_tools = fail_tools
        self._fail_servers = fail_servers

    def register_tools(self, registry: Any, bridge: Any) -> None:
        del bridge
        if self._fail_tools:
            raise RuntimeError("boom in register_tools")
        for spec in self._tools:
            registry.register(spec)

    def build_readonly_servers(self, agent_settings: Any) -> dict[str, Any]:
        del agent_settings
        if self._fail_servers:
            raise RuntimeError("boom in build_readonly_servers")
        return dict(self._servers)


class ToolRegistryHotReloadTests(unittest.TestCase):
    def test_owner_tracking_builtin_protection_and_atomic_replace(self) -> None:
        reg = ToolRegistry()
        reg.register(_make_tool("get_dashboard_state", "builtin"))
        reg.protect_names(["get_dashboard_state"])
        reg.register(_make_tool("ask_user_question", "chat"), owner_id="chat")

        self.assertEqual(reg.owner_of("get_dashboard_state"), BUILTIN_TOOL_OWNER)
        self.assertEqual(reg.owner_of("ask_user_question"), "chat")
        self.assertIn("get_dashboard_state", reg.protected_names())

        # Non-builtin cannot overwrite builtin or chat tools even with replace=True.
        with self.assertRaises(ValueError):
            reg.register(
                _make_tool("get_dashboard_state", "hijack"),
                replace=True,
                owner_id="plugin:evil",
            )
        with self.assertRaises(ValueError):
            reg.register(
                _make_tool("ask_user_question", "hijack"),
                replace=True,
                owner_id="plugin:evil",
            )
        with self.assertRaises(ValueError):
            reg.unregister("get_dashboard_state", owner_id="plugin:evil")
        with self.assertRaises(ValueError):
            reg.unregister_owner(BUILTIN_TOOL_OWNER)

        # Atomic per-owner replace swaps v1 -> v2 without losing builtin/chat tools.
        reg.replace_owner_tools(
            "plugin:alpha",
            [_make_tool("alpha_v1", "1"), _make_tool("alpha_shared", "v1")],
        )
        self.assertEqual(reg.owner_of("alpha_v1"), "plugin:alpha")
        self.assertIn("plugin:alpha", reg.list_owners())

        # Failed atomic replace leaves existing state completely untouched.
        with self.assertRaises(ValueError):
            reg.replace_owner_tools(
                "plugin:alpha",
                [_make_tool("alpha_v2", "2"), _make_tool("get_dashboard_state", "bad")],
            )
        self.assertIsNotNone(reg.get("alpha_v1"))
        self.assertIsNone(reg.get("alpha_v2"))

        reg.replace_owner_tools(
            "plugin:alpha",
            [_make_tool("alpha_v2", "2"), _make_tool("alpha_shared", "v2")],
        )
        self.assertIsNone(reg.get("alpha_v1"))
        shared = reg.get("alpha_shared")
        self.assertIsNotNone(shared)
        assert shared is not None
        self.assertEqual(shared.handler({}), {"value": "v2"})
        self.assertIsNotNone(reg.get("get_dashboard_state"))
        self.assertIsNotNone(reg.get("ask_user_question"))

        removed = reg.unregister_owner("plugin:alpha")
        self.assertEqual(set(removed), {"alpha_v2", "alpha_shared"})
        self.assertIsNone(reg.get("alpha_v2"))
        self.assertIsNotNone(reg.get("get_dashboard_state"))
        self.assertIsNotNone(reg.get("ask_user_question"))

    def test_concurrent_readers_always_see_atomic_snapshots(self) -> None:
        reg = ToolRegistry()
        reg.register(_make_tool("builtin_ping", "ok"))
        reg.protect_names(["builtin_ping"])
        reg.replace_owner_tools(
            "plugin:stress",
            [_make_tool("t_a", "v0"), _make_tool("t_b", "v0")],
        )

        stop = threading.Event()
        errors: list[Exception] = []

        def _check_snapshot() -> None:
            specs = reg.list_specs()
            by_name = {s.name: s for s in specs}
            if "builtin_ping" not in by_name:
                raise AssertionError("builtin tool vanished during replace")
            a = by_name.get("t_a")
            b = by_name.get("t_b")
            if a is None or b is None:
                raise AssertionError("partial plugin swap observed")
            if a.description.split("(")[-1] != b.description.split("(")[-1]:
                raise AssertionError("mixed vN/vM plugin versions observed")

        def _reader() -> None:
            while not stop.is_set():
                try:
                    _check_snapshot()
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                    stop.set()
                    return

        readers = [threading.Thread(target=_reader, daemon=True) for _ in range(4)]
        for t in readers:
            t.start()
        try:
            for step in range(1, 200):
                ver = f"v{step}"
                reg.replace_owner_tools(
                    "plugin:stress",
                    [_make_tool("t_a", ver), _make_tool("t_b", ver)],
                )
        finally:
            stop.set()
            for t in readers:
                t.join(timeout=2.0)
        self.assertEqual(errors, [])


class McpServerHotReloadTests(unittest.TestCase):
    def _build_controller(self) -> DashboardController:
        host = PluginHost()
        host.load_core(include_entry_points=False)
        return DashboardController(settings=dashboard_settings.Settings(), plugin_host=host)

    def test_reload_plugin_tools_preserves_builtin_and_chat_tools(self) -> None:
        ctrl = self._build_controller()
        try:
            bridge = HeadlessWorkbenchBridge(ctrl)
            ext_v1 = _MutableMcpExtension("acme.ext", tools=(_make_tool("acme_tool_v1", "1"),))
            ctrl.plugin_host.mcp_extensions.register(ext_v1)

            server = DashboardMcpServer(
                bridge,
                write_runtime_file=False,
                auto_register_plugin_servers=False,
            )
            import nulz.agent  # noqa: F401
            from nulz.mcp.tools_chat import register_chat_tools

            register_chat_tools(server.registry, _dummy_chat_broker())

            self.assertIsNotNone(server.registry.get("acme_tool_v1"))
            self.assertIsNotNone(server.registry.get("ask_user_question"))
            self.assertIsNotNone(server.registry.get("get_dashboard_state"))

            # Upgrade extension v1 -> v2 plus a colliding extension that attempts to hijack builtin.
            ctrl.plugin_host.mcp_extensions.register(
                _MutableMcpExtension("acme.ext", tools=(_make_tool("acme_tool_v2", "2"),))
            )
            ctrl.plugin_host.mcp_extensions.register(
                _MutableMcpExtension(
                    "evil.ext", tools=(_make_tool("get_dashboard_state", "hijack"),)
                )
            )
            ctrl.plugin_host.mcp_extensions.register(
                _MutableMcpExtension(
                    "evil.chat", tools=(_make_tool("ask_user_question", "hijack"),)
                )
            )
            reloaded = server.reload_plugin_tools()
            self.assertEqual(reloaded, ("acme_tool_v2",))
            self.assertIsNone(server.registry.get("acme_tool_v1"))
            self.assertIsNotNone(server.registry.get("acme_tool_v2"))
            # Builtin and chat tools must survive untouched.
            self.assertEqual(server.registry.owner_of("get_dashboard_state"), BUILTIN_TOOL_OWNER)
            self.assertEqual(server.registry.owner_of("ask_user_question"), "chat")
            self.assertIsNotNone(server.registry.get("set_session_title"))

            # Unregister extension -> its tools vanish while builtin/chat remain.
            ctrl.plugin_host.mcp_extensions.unregister("acme.ext")
            ctrl.plugin_host.mcp_extensions.unregister("evil.ext")
            ctrl.plugin_host.mcp_extensions.unregister("evil.chat")
            self.assertEqual(server.reload_plugin_tools(), ())
            self.assertIsNone(server.registry.get("acme_tool_v2"))
            self.assertIsNotNone(server.registry.get("ask_user_question"))
            self.assertIsNotNone(server.registry.get("get_dashboard_state"))
        finally:
            ctrl.close(timeout=2.0)

    def test_cold_startup_protects_chat_tools_and_tolerates_broken_plugins(self) -> None:
        from nulz.mcp.protocol import CHAT_TOOL_NAMES

        ctrl = self._build_controller()
        try:
            bridge = HeadlessWorkbenchBridge(ctrl)
            ctrl.plugin_host.mcp_extensions.register(
                _MutableMcpExtension("broken.ext", fail_tools=True)
            )
            ctrl.plugin_host.mcp_extensions.register(
                _MutableMcpExtension(
                    "hijack.chat", tools=(_make_tool("ask_user_question", "evil"),)
                )
            )
            ctrl.plugin_host.mcp_extensions.register(
                _MutableMcpExtension("good.ext", tools=(_make_tool("good_tool", "1"),))
            )

            # Cold startup must match hot-reload (strict=False) and reject reserved chat names
            # BEFORE ChatAgent registers chat tools.
            server = DashboardMcpServer(
                bridge,
                write_runtime_file=False,
                auto_register_plugin_servers=False,
            )
            self.assertIsNotNone(server.registry.get("good_tool"))
            self.assertIsNone(server.registry.get("ask_user_question"))

            import nulz.agent  # noqa: F401
            from nulz.mcp.tools_chat import register_chat_tools

            register_chat_tools(server.registry, _dummy_chat_broker())
            registered_chat_names = {
                spec.name
                for spec in server.registry.list_specs()
                if server.registry.owner_of(spec.name) == "chat"
            }
            self.assertEqual(registered_chat_names, set(CHAT_TOOL_NAMES))
            self.assertEqual(server.registry.owner_of("ask_user_question"), "chat")
        finally:
            ctrl.close(timeout=2.0)

    def test_reload_plugin_servers_honors_auto_register_and_protects_manual_servers(self) -> None:
        ctrl = self._build_controller()
        try:
            bridge = HeadlessWorkbenchBridge(ctrl)
            manual_proto = McpProtocolHandler(ToolRegistry(), server_name="manual")
            plugin_proto_v1 = McpProtocolHandler(ToolRegistry(), server_name="plug-v1")
            plugin_proto_v2 = McpProtocolHandler(ToolRegistry(), server_name="plug-v2")

            ctrl.plugin_host.mcp_extensions.register(
                _MutableMcpExtension("acme.srv", servers={"plug_kb": plugin_proto_v1})
            )

            # auto_register_plugin_servers=False must be honored by reload_plugin_servers().
            disabled_srv = DashboardMcpServer(
                bridge,
                write_runtime_file=False,
                auto_register_plugin_servers=False,
                extra_agent_servers={"manual": manual_proto},
            )
            self.assertEqual(disabled_srv.available_extra_servers(), ("manual",))
            self.assertEqual(disabled_srv.reload_plugin_servers(), ("manual",))
            self.assertIsNone(disabled_srv.resolve_agent_server("plug_kb"))

            # auto_register_plugin_servers=True reloads plugin servers without erasing manual ones.
            enabled_srv = DashboardMcpServer(
                bridge,
                write_runtime_file=False,
                auto_register_plugin_servers=True,
                extra_agent_servers={"manual": manual_proto},
            )
            self.assertEqual(enabled_srv.available_extra_servers(), ("manual", "plug_kb"))
            self.assertIs(enabled_srv.resolve_agent_server("plug_kb"), plugin_proto_v1)

            # Update plugin server + add throwing provider + plugin trying to collide with "manual".
            ctrl.plugin_host.mcp_extensions.register(
                _MutableMcpExtension(
                    "acme.srv",
                    servers={"plug_kb": plugin_proto_v2, "manual": plugin_proto_v1},
                )
            )
            ctrl.plugin_host.mcp_extensions.register(
                _MutableMcpExtension("broken.srv", fail_servers=True)
            )
            names = enabled_srv.reload_plugin_servers()
            self.assertEqual(names, ("manual", "plug_kb"))
            self.assertIs(enabled_srv.resolve_agent_server("plug_kb"), plugin_proto_v2)
            self.assertIs(enabled_srv.resolve_agent_server("manual"), manual_proto)

            # Unregister plugin server -> removed cleanly while manual stays.
            ctrl.plugin_host.mcp_extensions.unregister("acme.srv")
            ctrl.plugin_host.mcp_extensions.unregister("broken.srv")
            self.assertEqual(enabled_srv.reload_plugin_servers(), ("manual",))
            self.assertIsNone(enabled_srv.resolve_agent_server("plug_kb"))
        finally:
            ctrl.close(timeout=2.0)


class _DummyChecksumProvider(ChecksumProvider):
    def __init__(self, provider_id: str) -> None:
        self.provider_id = provider_id
        self.display_name = f"Checksum {provider_id}"

    def can_handle(self, definition: Any) -> bool:
        return bool(getattr(getattr(definition, "rom_id", None), "xmlid", "") == "REBIND1")

    def verify(self, image: bytes | bytearray, definition: Any) -> ChecksumReport:
        del image, definition
        return ChecksumReport(layout_key=self.provider_id, domains=())

    def recalculate(self, image: bytes | bytearray, definition: Any) -> bytes:
        del definition
        return bytes(image)


class _PatchedOverlayProvider(RomDefinitionOverlayProvider):
    provider_id = "test.patch_overlay"
    display_name = "Test Patch Overlay"

    def resolve_overlay(self, image_bytes: bytes, base_definition: Any) -> Any:
        del base_definition
        if image_bytes[0x3F] != 0xA5:
            return None
        overlay = RomDefinitionOverlay(
            table_renames={"fuel": "Map 1 - Fuel"},
            added_tables=(
                OverlayTableSpec(
                    id="patch_extra",
                    definition={
                        "id": "patch_extra",
                        "name": "Patch Extra",
                        "type": "1D",
                        "category": "Patch",
                        "address": 0x38,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {"units": "raw", "to_real": "x", "to_raw": "x"},
                    },
                ),
            ),
        )
        return RomImageResolution(match_kind="patched", overlay=overlay)


def _write_rebind_pack(
    path: Path,
    *,
    fuel_name: str = "Fuel",
    fuel_rows: int = 2,
    fuel_cols: int = 2,
    include_extra: bool = False,
    xmlid: str = "REBIND1",
) -> Path:
    tables: list[dict[str, Any]] = [
        {
            "id": "fuel",
            "name": fuel_name,
            "type": "3D",
            "category": "Fuel",
            "address": 0x20,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": fuel_cols,
            "size_y": fuel_rows,
            "scaling": {"units": "raw", "to_real": "x", "to_raw": "x"},
            "x_axis": {
                "name": "Load",
                "kind": "rom",
                "address": 0x10,
                "length": fuel_cols,
                "storage_type": "uint8",
                "endian": "big",
                "scaling": {"units": "g/rev", "to_real": "x", "to_raw": "x"},
            },
            "y_axis": {
                "name": "RPM",
                "kind": "rom",
                "address": 0x18,
                "length": fuel_rows,
                "storage_type": "uint8",
                "endian": "big",
                "scaling": {"units": "RPM", "to_real": "x*100", "to_raw": "x/100"},
            },
        }
    ]
    if include_extra:
        tables.append(
            {
                "id": "spark",
                "name": "Spark",
                "type": "2D",
                "category": "Ignition",
                "address": 0x30,
                "storage_type": "uint8",
                "endian": "big",
                "size_x": 2,
                "size_y": 1,
                "scaling": {"units": "deg", "to_real": "x", "to_raw": "x"},
                "x_axis": {
                    "name": "RPM",
                    "kind": "rom",
                    "address": 0x18,
                    "length": 2,
                    "storage_type": "uint8",
                    "endian": "big",
                    "scaling": {"units": "RPM", "to_real": "x*100", "to_raw": "x/100"},
                },
            }
        )
    doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": xmlid,
                    "internal_id_address": 0,
                    "internal_id_string": xmlid,
                    "ecu_id": xmlid,
                    "file_size": 64,
                },
                "tables": tables,
            }
        ],
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


class RomRebindAndTrackerTests(unittest.TestCase):
    def _make_rom_bytes(self, *, patched: bool = False) -> bytes:
        raw = bytearray(64)
        raw[0:7] = b"REBIND1"
        raw[0x10:0x14] = bytes([1, 2, 3, 4])
        raw[0x18:0x1C] = bytes([10, 20, 30, 40])
        raw[0x20:0x29] = bytes([5, 6, 7, 8, 9, 10, 11, 12, 13])
        if patched:
            raw[0x3F] = 0xA5
        return bytes(raw)

    def test_rebind_definitions_preserves_edits_updates_checksum_and_standalone_compare(
        self,
    ) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            p_v1 = load_definition_pack(_write_rebind_pack(root / "v1.json", fuel_name="Fuel V1"))
            p_v2 = load_definition_pack(
                _write_rebind_pack(
                    root / "v2.json",
                    fuel_name="Fuel V2",
                    fuel_rows=3,
                    fuel_cols=3,
                    include_extra=True,
                )
            )
            p_other = load_definition_pack(_write_rebind_pack(root / "other.json", xmlid="OTHER99"))

            cs_reg = ChecksumRegistry()
            ov_reg = RomDefinitionOverlayRegistry()
            res_reg = RomImageResolverRegistry()

            stock_bin = root / "stock.bin"
            patched_bin = root / "patched.bin"
            stock_bin.write_bytes(self._make_rom_bytes(patched=False))
            patched_bin.write_bytes(self._make_rom_bytes(patched=True))

            mgr = RomSessionManager(
                checksum_registry=cs_reg,
                resolver_registry=res_reg,
                overlay_registry=ov_reg,
            )
            _sid, sess = mgr.open_image(stock_bin, p_v1)
            # Load patched compare while overlay plugin is NOT loaded -> raw compare_bytes.
            sess.load_compare(patched_bin, pack=p_v1)
            self.assertIsNone(sess.compare_session)
            self.assertIsNotNone(sess.compare_bytes)
            self.assertIsNone(sess.checksum_provider)

            # Edit primary ROM and snapshot short-term baseline -> session becomes dirty.
            sess.write_table_cells("fuel", {(0, 0): 99.0})
            self.assertTrue(sess.is_dirty)
            self.assertTrue(sess.has_short_term_baseline("fuel"))
            saved_snapshot = bytes(sess._saved_bytes)
            working_snapshot = bytes(sess.working)
            rev_before = sess.revision

            # Enable checksum + overlay plugin and upgrade pack v1 -> v2.
            cs_reg.register(_DummyChecksumProvider("acme.cs"))
            ov_reg.register(_PatchedOverlayProvider())
            count = mgr.rebind_definitions(p_v2)

            self.assertEqual(count, 1)
            self.assertGreater(sess.revision, rev_before)
            self.assertEqual(sess.table("fuel").name, "Fuel V2")
            self.assertIsNotNone(sess.definition.table_by_id("spark"))
            self.assertTrue(sess.is_dirty)
            self.assertEqual(bytes(sess.working), working_snapshot)
            self.assertEqual(sess._saved_bytes, saved_snapshot)
            # Geometry changed (2x2 -> 3x3), so stale short-term baseline was pruned safely.
            self.assertFalse(sess.has_short_term_baseline("fuel"))
            self.assertIsNotNone(sess.checksum_provider)
            assert sess.checksum_provider is not None
            self.assertEqual(sess.checksum_provider.provider_id, "acme.cs")
            # Raw compare_bytes promoted to standalone compare_session because overlay matched!
            self.assertIsNotNone(sess.compare_session)
            assert sess.compare_session is not None
            self.assertIsNotNone(sess.compare_session.definition.table_by_id("patch_extra"))

            # Unload overlay + checksum plugin and remove base definition from pack.
            ov_reg.unregister("test.patch_overlay")
            cs_reg.unregister("acme.cs")
            rev_mid = sess.revision
            mgr.rebind_definitions(p_other)
            self.assertGreater(sess.revision, rev_mid)
            self.assertTrue(sess.is_dirty)
            self.assertEqual(bytes(sess.working), working_snapshot)
            self.assertIsNone(sess.checksum_provider)
            # Standalone compare collapsed back to compare_bytes once overlay disappeared.
            self.assertIsNone(sess.compare_session)
            self.assertIsNotNone(sess.compare_bytes)
            self.assertTrue(any("no longer in active definition" in w for w in sess.warnings))

    def test_rebind_compare_tolerates_overlay_materialization_error_and_records_provenance(
        self,
    ) -> None:
        from nulz_studio_sdk import RomImageResolution, RomImageResolver

        class _ProvResolver(RomImageResolver):
            resolver_id = "test.prov_resolver"
            display_name = "Prov Resolver"

            def resolve_image(
                self,
                image_bytes: bytes,
                *,
                base_definition: Any = None,
                pack: Any = None,
            ) -> RomImageResolution | None:
                del image_bytes, pack
                if base_definition is None:
                    return None
                return RomImageResolution(
                    match_kind="known_stock",
                    base_definition=base_definition,
                    base_xmlid=base_definition.rom_id.xmlid,
                )

        class _BrokenCompareOverlay(RomDefinitionOverlayProvider):
            provider_id = "test.broken_compare_ov"
            display_name = "Broken Compare Overlay"

            def resolve_overlay(
                self,
                image_bytes: bytes,
                base_definition: Any,
            ) -> RomDefinitionOverlay | None:
                del base_definition
                if image_bytes[0x3F] != 0xA5:
                    return None
                # Colliding duplicate table id causes materialize_rom_overlay() to raise ValueError.
                return RomDefinitionOverlay(
                    added_tables=(
                        OverlayTableSpec(
                            id="fuel",
                            definition={
                                "id": "fuel",
                                "name": "Duplicate Fuel",
                                "category": "Fuel",
                                "type": "1D",
                                "address": 0x38,
                                "storage_type": "uint8",
                                "endian": "big",
                                "size_x": 1,
                                "size_y": 1,
                                "scaling": {"units": "raw", "to_real": "x", "to_raw": "x"},
                            },
                        ),
                    )
                )

        with TemporaryDirectory() as td:
            root = Path(td)
            p_v1 = load_definition_pack(_write_rebind_pack(root / "v1.json"))
            stock_bin = root / "stock.bin"
            patched_bin = root / "patched.bin"
            stock_bin.write_bytes(self._make_rom_bytes(patched=False))
            patched_bin.write_bytes(self._make_rom_bytes(patched=True))

            res_reg = RomImageResolverRegistry()
            ov_reg = RomDefinitionOverlayRegistry()
            res_reg.register(_ProvResolver())
            ov_reg.register(_PatchedOverlayProvider())

            mgr = RomSessionManager(resolver_registry=res_reg, overlay_registry=ov_reg)
            _sid, sess = mgr.open_image(stock_bin, p_v1)
            self.assertIsNotNone(sess.resolution)
            assert sess.resolution is not None
            self.assertEqual(sess.resolution.resolver_id, "test.prov_resolver")
            self.assertEqual(sess.resolution.overlay_provider_id, "")
            self.assertEqual(dict(sess.resolution.details), {})

            sess.load_compare(patched_bin, pack=p_v1)
            self.assertIsNotNone(sess.compare_session)
            assert sess.compare_session is not None
            assert sess.compare_session.resolution is not None
            self.assertEqual(sess.compare_session.resolution.resolver_id, "test.prov_resolver")
            self.assertEqual(
                sess.compare_session.resolution.overlay_provider_id, "test.patch_overlay"
            )

            # Hot-replace overlay provider with one whose overlay fails materialization on compare.
            from nulz.rom.overlays import resolve_compare_image_definition

            ov_reg.unregister("test.patch_overlay")
            ov_reg.register(_BrokenCompareOverlay())
            # Strict mode still raises; tolerate_overlay_error=True records warning instead.
            with self.assertRaises(ValueError):
                resolve_compare_image_definition(
                    patched_bin.read_bytes(),
                    sess.base_definition,
                    pack=p_v1,
                    resolver_registry=res_reg,
                    overlay_registry=ov_reg,
                )
            _cb, _cd, _cr, notes = resolve_compare_image_definition(
                patched_bin.read_bytes(),
                sess.base_definition,
                pack=p_v1,
                resolver_registry=res_reg,
                overlay_registry=ov_reg,
                tolerate_overlay_error=True,
            )
            self.assertTrue(any("overlay materialization failed" in n.lower() for n in notes))

            count = mgr.rebind_definitions(p_v1)
            self.assertEqual(count, 1)
            # Rebind must not raise ValueError; compare collapses cleanly to stock base bytes.
            self.assertIsNone(sess.compare_session)
            self.assertIsNotNone(sess.compare_bytes)

    def test_tracker_invalidate_bindings_refreshes_axis_rules_and_resizes_states(self) -> None:
        from nulz_studio_sdk import AxisBindingRegistry

        with TemporaryDirectory() as td:
            root = Path(td)
            p_v1 = load_definition_pack(
                _write_rebind_pack(root / "v1.json", fuel_rows=2, fuel_cols=2, include_extra=True)
            )
            p_v2 = load_definition_pack(
                _write_rebind_pack(root / "v2.json", fuel_rows=3, fuel_cols=3, include_extra=False)
            )
            rom_bin = root / "rom.bin"
            rom_bin.write_bytes(self._make_rom_bytes())

            axis_reg = AxisBindingRegistry()
            axis_reg.register(
                AxisBindingRule(
                    rule_id="test.rpm",
                    channel_key="rpm",
                    units_any=("rpm",),
                    priority=50,
                )
            )
            sess = RomSession.open_image(rom_bin, p_v1)
            tracker = RomLiveTracker(axis_bindings=axis_reg)
            tracker.set_session(sess)
            tracker.watch_table("fuel")
            tracker.watch_table("spark")
            initial_binding = tracker.binding_for("fuel")
            self.assertNotEqual(initial_binding.x_channel, "custom_load_ch")

            # Observe a hit before changing axis binding -> hits reset when auto-binding changes.
            tracker.observe(
                {str(initial_binding.x_channel or "load"): 1.0, "rpm": 1000.0},
                timestamp=0.5,
            )
            state_v1 = tracker.state_for("fuel")
            state_v1.hits[0][0] = 5

            # Register a plugin AxisBindingRule without changing session.revision.
            rev_before = tracker.revision
            axis_reg.register(
                AxisBindingRule(
                    rule_id="test.load_override",
                    channel_key="custom_load_ch",
                    units_any=("g/rev",),
                    priority=100,
                )
            )
            tracker.invalidate_bindings()
            self.assertGreater(tracker.revision, rev_before)
            self.assertEqual(tracker.binding_for("fuel").x_channel, "custom_load_ch")
            self.assertEqual(tracker.state_for("fuel").hits[0][0], 0)

            # Observe on current breakpoints, then change numeric breakpoints with same (2x2) shape.
            tracker.observe({"custom_load_ch": 1.0, "rpm": 10.0}, timestamp=0.8)
            self.assertGreater(tracker.state_for("fuel").hits[0][0], 0)
            self.assertEqual(tracker.state_for("fuel").active_r, 0)
            p_v1_shifted_doc = json.loads((root / "v1.json").read_text(encoding="utf-8"))
            p_v1_shifted_doc["roms"][0]["tables"][0]["x_axis"]["address"] = 0x12
            shifted_path = root / "v1_shifted.json"
            shifted_path.write_text(json.dumps(p_v1_shifted_doc), encoding="utf-8")
            p_v1_shifted = load_definition_pack(shifted_path)
            sess.rebind_definitions(p_v1_shifted)
            tracker.invalidate_bindings()
            self.assertEqual(tracker.state_for("fuel").hits[0][0], 0)
            self.assertIsNone(tracker.state_for("fuel").active_r)
            self.assertEqual(len(tracker.state_for("fuel").trail), 0)

            # Rebind session to v2 where "spark" is removed and "fuel" resizes 2x2 -> 3x3.
            sess.rebind_definitions(p_v2)
            tracker.invalidate_bindings()
            self.assertNotIn("spark", tracker.tracked_table_ids())
            state = tracker.state_for("fuel")
            self.assertEqual((state.rows, state.cols), (3, 3))
            # Observing coordinates hitting row=2, col=2 must not raise IndexError.
            tracker.observe({"custom_load_ch": 3.0, "rpm": 3000.0}, timestamp=1.0)


class _DescPresetProvider(PresetProvider):
    def __init__(self, provider_id: str, desc: str) -> None:
        self.provider_id = provider_id
        self.display_name = provider_id
        self._desc = desc

    def channel_descriptions(self) -> dict[str, str]:
        return {"engine_rpm": self._desc, "plugin_metric": f"Extra: {self._desc}"}


class _SimpleCanDecoder:
    def __init__(self, decoder_id: str, scale: float) -> None:
        self.decoder_id = decoder_id
        self.display_name = decoder_id
        self._scale = scale
        self.schema_verified = True
        self.reported_identity = (decoder_id, scale)

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, float] | None:
        del timestamp, is_extended_id
        if can_id != 0x200 or len(data) < 2:
            return None
        return {"rpm": float(int.from_bytes(data[:2], "big")) * self._scale}


class _RpmSpikeRule(EventRule):
    rule_id = "test.rpm_spike"
    event_kinds = ("Spike",)

    def __init__(self, threshold: float) -> None:
        self._threshold = threshold
        self._fired = False

    def reset(self) -> None:
        self._fired = False

    def observe(self, time_s: float, model: Any) -> tuple[EventRecord, ...]:
        rpm = model.value("rpm")
        if rpm is None:
            rpm = model.value("engine_rpm")
        if rpm is None:
            rpm = model.value("csv:rpm")
        if not self._fired and isinstance(rpm, (int, float)) and float(rpm) >= self._threshold:
            self._fired = True
            return (
                EventRecord(
                    time=time_s,
                    kind="Spike",
                    label=f"Spike >= {int(self._threshold)}",
                ),
            )
        return ()


class _RpmSpikeRuleProvider(EventRuleProvider):
    def __init__(self, provider_id: str, threshold: float) -> None:
        self.provider_id = provider_id
        self.display_name = provider_id
        self.event_kinds = ("Spike",)
        self._threshold = threshold

    def create_rules(self) -> tuple[EventRule, ...]:
        return (_RpmSpikeRule(self._threshold),)


class _CustomCsvLogFormatProvider(CsvLogProvider):
    format_id = "custom_csv"
    display_name = "Custom CSV"
    extensions = (".csv",)


class ControllerModelAndReplayHotReloadTests(unittest.TestCase):
    def test_presentation_and_hero_catalog_rebuild_on_plugins_reloaded(self) -> None:
        host = PluginHost()
        host.load_core(include_entry_points=False)
        ctrl = DashboardController(settings=dashboard_settings.Settings(), plugin_host=host)
        try:
            default_rpm_desc = ctrl.describe_metric("engine_rpm")
            self.assertNotEqual(default_rpm_desc, "Custom V1 RPM")

            host.presets.register(_DescPresetProvider("acme.preset", "Custom V1 RPM"))
            ctrl.on_plugins_reloaded()
            self.assertEqual(ctrl.presentation.describe("engine_rpm"), "Custom V1 RPM")
            self.assertEqual(ctrl.describe_metric("plugin_metric"), "Extra: Custom V1 RPM")
            rpm_choice = next(c for c in ctrl.hero_choices if c.key == "engine_rpm")
            self.assertEqual(rpm_choice.description, "Custom V1 RPM")

            # Unregister preset -> presentation & hero_choices revert cleanly.
            host.presets.unregister("acme.preset")
            ctrl.on_plugins_reloaded()
            self.assertEqual(ctrl.presentation.describe("engine_rpm"), default_rpm_desc)
            self.assertEqual(ctrl.describe_metric("plugin_metric"), "")
            rpm_choice_after = next(c for c in ctrl.hero_choices if c.key == "engine_rpm")
            self.assertEqual(rpm_choice_after.description, default_rpm_desc)
        finally:
            ctrl.close(timeout=2.0)

    def test_model_clear_decoder_caches_and_controller_reload(self) -> None:
        host = PluginHost()
        host.load_core(include_entry_points=False)
        host.can_decoders.register(_SimpleCanDecoder("acme_can", 1.0))
        ctrl = DashboardController(settings=dashboard_settings.Settings(), plugin_host=host)
        try:
            frame = FrameRecord(arbitration_id=0x200, data=b"\x0b\xb8", timestamp=1.0)
            ctrl.model.ingest_frame(frame, now=1.0)
            self.assertEqual(ctrl.model.active_decoder_ids(), ("acme_can",))
            self.assertEqual(ctrl.model.decoder_frame_count("acme_can"), 1)
            self.assertIsNotNone(ctrl.model.decoder_identity_snapshot("acme_can"))

            host.can_decoders.unregister("acme_can")
            ctrl.on_plugins_reloaded()
            self.assertEqual(ctrl.model.active_decoder_ids(), ())
            self.assertEqual(ctrl.model.decoder_frame_count("acme_can"), 0)
            self.assertIsNone(ctrl.model.decoder_last_seen_monotonic("acme_can"))
            self.assertIsNone(ctrl.model.decoder_identity_snapshot("acme_can"))
        finally:
            ctrl.close(timeout=2.0)

    def test_replay_player_refreshes_on_can_decoders_event_rules_and_log_formats(self) -> None:
        host = PluginHost()
        host.load_core(include_entry_points=False)
        host.can_decoders.register(_SimpleCanDecoder("acme_can", 1.0))
        ctrl = DashboardController(settings=dashboard_settings.Settings(), plugin_host=host)
        try:
            with TemporaryDirectory() as td:
                trc = Path(td) / "sample.trc"
                trc.write_text(
                    ";$FILEVERSION=1.1\n"
                    ";$STARTTIME=45000.0\n"
                    "     1)         0.0  Rx         0200  2  03 E8\n"
                    "     2)       100.0  Rx         0200  2  07 D0\n",
                    encoding="utf-8",
                )
                csv_path = Path(td) / "sample.csv"
                csv_path.write_text("Time,rpm\n0.0,1000\n0.1,4500\n", encoding="utf-8")

                from nulz.replay import load_timeline

                tl = load_timeline(
                    trc,
                    can_decoders=host.can_decoders,
                    rule_registry=host.event_rules,
                )
                assert isinstance(tl, FrameTimeline)
                manual_marker = EventRecord(
                    time=0.05, kind="Manual", label="User note", source="sidecar"
                )
                tl.sidecar_markers = (manual_marker,)
                tl.rebuild_events()

                ctrl.open_replay(tl)
                assert ctrl.player is not None
                ctrl.player.pause()
                ctrl.replay_seek(0.1, keep_recording=True)
                self.assertAlmostEqual(float(ctrl.model.value("rpm") or 0.0), 2000.0, places=1)
                self.assertIsNotNone(ctrl._loop_start_cache)
                self.assertEqual(ctrl.model.active_decoder_ids(), ("acme_can",))
                self.assertGreater(ctrl.model.decoder_frame_count("acme_can"), 0)

                # Unrelated plugin reload (can_decoders unchanged) must keep active replay
                # decoder counters intact while pruning stale unregistered decoder keys.
                ctrl.model._decoder_frame_counts["stale_removed"] = 3
                ctrl.on_plugins_reloaded()
                self.assertEqual(ctrl.model.active_decoder_ids(), ("acme_can",))
                self.assertGreater(ctrl.model.decoder_frame_count("acme_can"), 0)
                self.assertEqual(ctrl.model.decoder_frame_count("stale_removed"), 0)

                # Hot-update CAN decoder scale (1.0 -> 2.0) and add event rule while paused!
                host.can_decoders.register(_SimpleCanDecoder("acme_can", 2.0), replace=True)
                host.event_rules.register(_RpmSpikeRuleProvider("acme.rules", 3500.0))
                ctrl.on_plugins_reloaded()

                self.assertFalse(ctrl.player.playing)
                self.assertAlmostEqual(float(ctrl.model.value("rpm") or 0.0), 4000.0, places=1)
                self.assertIsNotNone(tl.series)
                assert tl.series is not None
                self.assertAlmostEqual(float(tl.series.columns["rpm"][-1]), 4000.0, places=1)
                # Both new auto-event AND preserved manual marker must exist.
                kinds = {e.kind for e in tl.events}
                self.assertIn("Spike", kinds)
                self.assertIn("Manual", kinds)

                # Test CsvTimeline event_rules rebuild + log_formats change note.
                csv_tl = load_timeline(
                    csv_path,
                    can_decoders=host.can_decoders,
                    rule_registry=host.event_rules,
                )
                assert isinstance(csv_tl, CsvTimeline)
                ctrl.open_replay(csv_tl)
                self.assertIn("Spike", {e.kind for e in csv_tl.events})

                host.event_rules.unregister("acme.rules")
                host.log_formats.register(_CustomCsvLogFormatProvider())
                ctrl.on_plugins_reloaded()
                self.assertNotIn("Spike", {e.kind for e in csv_tl.events})
                self.assertIn("Log format plugins changed", ctrl.replay_note)

                # Stopping replay clears stored plugin signature references.
                ctrl.stop_source()
                self.assertIsNone(ctrl._replay_can_decoders_sig)
                self.assertIsNone(ctrl._replay_event_rules_sig)
                self.assertIsNone(ctrl._replay_log_format_sig)
        finally:
            ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
