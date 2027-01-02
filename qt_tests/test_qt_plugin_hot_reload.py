"""Qt offscreen regression tests for complete plugin hot-reload (#153)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    OverlayTableSpec,
    PluginContext,
    PluginManifest,
    RomDefinitionOverlay,
    RomDefinitionOverlayProvider,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from nulz import cli
from nulz import settings as dashboard_settings
from nulz.qt_ui.agent.plugin import install_agent_plugin
from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog
from nulz.qt_ui.rom.dialogs import DefinitionManagerDialog
from nulz.qt_ui.rom.plugin import install_rom_plugin
from nulz.qt_ui.rom.widgets import Rom3DWidgetCard
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom.def_manager import DefinitionSourceEntry
from qt_tests._qt_rom_helpers import ensure_qapp


@pytest.fixture(scope="module")
def qt_app() -> Any:
    return ensure_qapp()


def _write_external_hot_reload_plugin(
    plugin_dir: Path,
    *,
    plugin_id: str = "acme.hot",
    version: str = "1.0.0",
    fuel_name: str = "Fuel V1",
    submodel: str = "Engine V1",
    tool_name: str = "acme_hot_tool_v1",
    extra_server_name: str = "acme_kb_v1",
    include_checksum: bool = True,
    include_axis_binding: bool = False,
) -> Path:
    defs_dir = plugin_dir / "data" / "rom-defs"
    defs_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.toml").write_text(
        f'[plugin]\nid = "{plugin_id}"\nname = "Acme Hot"\nversion = "{version}"\n'
        f'api_version = "{PLUGIN_API_VERSION}"\nentrypoint = "entry:create_plugin"\n',
        encoding="utf-8",
    )
    (plugin_dir / "data" / "pack.toml").write_text(
        f'[pack]\nid = "{plugin_id}"\nrom_defs = "rom-defs"\n',
        encoding="utf-8",
    )
    (defs_dir / "hot1.romdef.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": "HOT1",
                            "internal_id_address": 0,
                            "internal_id_string": "HOT1_MARK",
                            "ecu_id": "HOT1",
                            "submodel": submodel,
                            "memmodel": "SH7058",
                            "file_size": 64,
                        },
                        "tables": [
                            {
                                "id": "fuel",
                                "name": fuel_name,
                                "type": "3D",
                                "category": "Fuel",
                                "address": 0x20,
                                "storage_type": "uint8",
                                "endian": "big",
                                "size_x": 2,
                                "size_y": 2,
                                "scaling": {"units": "raw", "to_real": "x", "to_raw": "x"},
                                "x_axis": {
                                    "name": "Load",
                                    "kind": "rom",
                                    "address": 0x10,
                                    "length": 2,
                                    "storage_type": "uint8",
                                    "endian": "big",
                                    "scaling": {"units": "g/rev", "to_real": "x", "to_raw": "x"},
                                },
                                "y_axis": {
                                    "name": "RPM",
                                    "kind": "rom",
                                    "address": 0x18,
                                    "length": 2,
                                    "storage_type": "uint8",
                                    "endian": "big",
                                    "scaling": {
                                        "units": "RPM",
                                        "to_real": "x*100",
                                        "to_raw": "x/100",
                                    },
                                },
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (plugin_dir / "entry.py").write_text(
        f"""
from nulz_studio_sdk import (
    AxisBindingRule,
    ChecksumProvider,
    McpExtensionProvider,
    McpProtocolHandler,
    PluginManifest,
    ToolRegistry,
    ToolSpec,
)


class _Cs(ChecksumProvider):
    provider_id = "{plugin_id}.cs"
    display_name = "Hot Checksum {version}"

    def can_handle(self, rom_def):
        return getattr(getattr(rom_def, "rom_id", None), "xmlid", "") == "HOT1"

    def verify(self, data, rom_def):
        return ()

    def recalculate(self, data, rom_def):
        return ()


class _McpExt(McpExtensionProvider):
    extension_id = "{plugin_id}.mcp"
    display_name = "Acme Hot MCP {version}"

    def register_tools(self, registry, bridge):
        registry.register(
            ToolSpec(
                name="{tool_name}",
                description="Tool {version}",
                input_schema={{"type": "object", "properties": {{}}}},
                handler=lambda _args: {{"version": "{version}"}},
                read_only=True,
            )
        )

    def build_readonly_servers(self, agent_settings):
        reg = ToolRegistry()
        reg.register(
            ToolSpec(
                name="{extra_server_name}_ping",
                description="Ping {version}",
                input_schema={{"type": "object", "properties": {{}}}},
                handler=lambda _args: {{"server": "{extra_server_name}"}},
                read_only=True,
            )
        )
        return {{"{extra_server_name}": McpProtocolHandler(reg, server_name="{extra_server_name}")}}


class _Plugin:
    manifest = PluginManifest(
        plugin_id="{plugin_id}",
        name="Acme Hot",
        version="{version}",
        api_version="{PLUGIN_API_VERSION}",
    )

    def register_core(self, ctx):
        ctx.register_mcp_extension(_McpExt())
        if {include_checksum!r}:
            ctx.register_checksum(_Cs())
        if {include_axis_binding!r}:
            ctx.register_axis_binding(
                AxisBindingRule(
                    rule_id="{plugin_id}.load_rule",
                    channel_key="hot_load_ch",
                    units_any=("g/rev",),
                    priority=100,
                )
            )


def create_plugin():
    return _Plugin()
""",
        encoding="utf-8",
    )
    return defs_dir


def _write_local_pack(path: Path, *, xmlid: str = "LOCAL1", fuel_name: str = "Local Fuel") -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": xmlid,
                            "internal_id_address": 0,
                            "internal_id_string": xmlid,
                            "ecu_id": xmlid,
                            "submodel": f"Sub {fuel_name}",
                            "memmodel": "SH7058",
                            "file_size": 64,
                        },
                        "tables": [
                            {
                                "id": "fuel",
                                "name": fuel_name,
                                "type": "3D",
                                "category": "Fuel",
                                "address": 0x20,
                                "storage_type": "uint8",
                                "endian": "big",
                                "size_x": 2,
                                "size_y": 2,
                                "scaling": {"units": "raw", "to_real": "x", "to_raw": "x"},
                                "x_axis": {
                                    "name": "Load",
                                    "kind": "rom",
                                    "address": 0x10,
                                    "length": 2,
                                    "storage_type": "uint8",
                                    "endian": "big",
                                    "scaling": {"units": "g/rev", "to_real": "x", "to_raw": "x"},
                                },
                                "y_axis": {
                                    "name": "RPM",
                                    "kind": "rom",
                                    "address": 0x18,
                                    "length": 2,
                                    "storage_type": "uint8",
                                    "endian": "big",
                                    "scaling": {
                                        "units": "RPM",
                                        "to_real": "x*100",
                                        "to_raw": "x/100",
                                    },
                                },
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def _make_rom_bin(path: Path, marker: bytes) -> Path:
    raw = bytearray(64)
    raw[0 : len(marker)] = marker
    raw[0x10:0x12] = bytes([1, 2])
    raw[0x18:0x1A] = bytes([10, 20])
    raw[0x20:0x24] = bytes([5, 6, 7, 8])
    path.write_bytes(bytes(raw))
    return path


def test_qt_rom_definition_ownership_migration_and_live_rebind_with_mcp(
    qt_app: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    """Verify legacy plugin path migration, separated ownership, live rebind, and MCP hot-reload."""
    monkeypatch.delenv("NULZ_ROM_DEFS_PATH", raising=False)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    settings_path = tmp_path / "settings.json"
    local_pack = _write_local_pack(tmp_path / "local_pack.json", xmlid="LOCAL1")
    local_override_v2 = _write_local_pack(
        tmp_path / "local_override_v2.json", xmlid="LOCAL1", fuel_name="Local Fuel V2"
    )
    plugin_dir = plugins_dir / "acme_hot"
    plugin_defs_dir = _write_external_hot_reload_plugin(
        plugin_dir,
        version="1.0.0",
        fuel_name="Fuel V1",
        submodel="Engine V1",
        tool_name="acme_hot_tool_v1",
        extra_server_name="acme_kb_v1",
        include_axis_binding=False,
    )
    hot_bin = _make_rom_bin(tmp_path / "hot1.bin", b"HOT1_MARK")
    local_bin = _make_rom_bin(tmp_path / "local1.bin", b"LOCAL1")

    # Seed legacy settings.json with persisted plugin path + user local path.
    legacy_settings = dashboard_settings.Settings(
        definition_sources=(
            dashboard_settings.DefinitionSourceSetting(path=str(local_pack), enabled=True),
            dashboard_settings.DefinitionSourceSetting(path=str(plugin_defs_dir), enabled=True),
            dashboard_settings.DefinitionSourceSetting(
                path=str(plugins_dir / "removed_legacy" / "data" / "rom-defs"), enabled=True
            ),
        ),
        definition_sources_configured=True,
        last_defs_path=str(plugin_defs_dir),
    )
    dashboard_settings.save(settings_path, legacy_settings)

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
        rom_plugin = install_rom_plugin(window)
        agent_plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "agent_cfg",
            auto_start=False,
            write_runtime_file=False,
        )

        # 1) Legacy migration stripped plugin paths from persisted definition_sources
        #    while dynamically loading acme.hot's bundled rom-defs alongside local_pack.
        persisted = window.controller.settings.definition_sources
        assert [Path(s.path).resolve() for s in persisted] == [local_pack.resolve()]
        assert window.controller.settings.last_defs_path == str(local_pack)
        assert rom_plugin.pack is not None
        assert rom_plugin.pack.by_id("LOCAL1") is not None
        assert rom_plugin.pack.by_id("HOT1") is not None

        # Open HOT1 ROM, open a 3D card, and make a dirty edit.
        sess = rom_plugin.open_rom(hot_bin, persist=False, interactive=False)
        spec = rom_plugin.open_table_widget("fuel")
        assert spec is not None
        qt_app.processEvents()
        card = window.workspace_area.canvas._cards[spec.id]
        assert isinstance(card, Rom3DWidgetCard)
        sess.write_table_cells("fuel", {(0, 0): 77.0})
        assert sess.is_dirty
        working_before = bytes(sess.working)
        rev_before = sess.revision
        assert "Engine V1" in window.brand_label.text()

        # Verify v1 MCP plugin tool, extra server, and chat tools are registered.
        assert agent_plugin.server.registry.get("acme_hot_tool_v1") is not None
        assert agent_plugin.server.registry.get("ask_user_question") is not None
        assert "acme_kb_v1" in agent_plugin.server.available_extra_servers()

        # 2) Hot-update plugin v1 -> v2 in place (new table name, submodel, axis binding, MCP v2).
        window.plugin_host.unload_plugin("acme.hot")
        _write_external_hot_reload_plugin(
            plugin_dir,
            version="2.0.0",
            fuel_name="Fuel V2",
            submodel="Engine V2",
            tool_name="acme_hot_tool_v2",
            extra_server_name="acme_kb_v2",
            include_axis_binding=True,
        )
        window._reload_plugins_live((), ())
        qt_app.processEvents()

        assert sess.revision > rev_before
        assert sess.is_dirty
        assert bytes(sess.working) == working_before
        assert sess.table("fuel").name == "Fuel V2"
        assert "Engine V2" in window.brand_label.text()
        assert rom_plugin.tracker.binding_for("fuel").x_channel == "hot_load_ch"
        # Persisted settings still hold ONLY user local_pack.
        assert [Path(s.path).resolve() for s in window.controller.settings.definition_sources] == [
            local_pack.resolve()
        ]
        # MCP tools & extra servers updated atomically while keeping chat & builtin tools.
        assert agent_plugin.server.registry.get("acme_hot_tool_v1") is None
        assert agent_plugin.server.registry.get("acme_hot_tool_v2") is not None
        assert agent_plugin.server.registry.get("ask_user_question") is not None
        assert agent_plugin.server.registry.get("get_dashboard_state") is not None
        assert "acme_kb_v1" not in agent_plugin.server.available_extra_servers()
        assert "acme_kb_v2" in agent_plugin.server.available_extra_servers()

        # 3) apply_definition_sources() and load_definition_pack() also rebind open sessions.
        local_sess = rom_plugin.open_rom(local_bin, persist=False, interactive=False)
        assert local_sess.table("fuel").name == "Local Fuel"
        rom_plugin.apply_definition_sources(
            [DefinitionSourceEntry(path=str(local_override_v2), enabled=True)],
            persist=True,
        )
        assert local_sess.table("fuel").name == "Local Fuel V2"
        # Plugin defs stayed dynamically available even after user updated local sources.
        assert rom_plugin.pack is not None
        assert rom_plugin.pack.by_id("HOT1") is not None
        assert [Path(s.path).resolve() for s in window.controller.settings.definition_sources] == [
            local_override_v2.resolve()
        ]

        rom_plugin.load_definition_pack(local_pack, persist=True, replace_sources=True)
        assert local_sess.table("fuel").name == "Local Fuel"

        # 4) Disabling plugin removes bundled defs, MCP tools, and extra_servers live.
        window.plugin_host.unload_plugin("acme.hot")
        window._reload_plugins_live(("acme.hot",), ())
        assert rom_plugin.pack is not None
        assert rom_plugin.pack.by_id("HOT1") is None
        assert rom_plugin.pack.by_id("LOCAL1") is not None
        assert agent_plugin.server.registry.get("acme_hot_tool_v2") is None
        assert "acme_kb_v2" not in agent_plugin.server.available_extra_servers()
        assert sess.is_dirty
        assert bytes(sess.working) == working_before
        assert sess.checksum_provider is None
    finally:
        window.shutdown()


def test_qt_plugin_manager_safety_blockers_dirty_rom_and_remove_failure_callback(
    qt_app: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    """Verify PluginManagerDialog safety guards on toggle/remove, dirty ROMs, and rollback."""
    monkeypatch.delenv("NULZ_ROM_DEFS_PATH", raising=False)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    settings_path = tmp_path / "settings.json"
    _write_external_hot_reload_plugin(plugins_dir / "acme_hot", plugin_id="acme.hot")
    local_pack = _write_local_pack(tmp_path / "local.json", xmlid="LOCAL1")
    hot_bin = _make_rom_bin(tmp_path / "hot1.bin", b"HOT1_MARK")
    local_bin = _make_rom_bin(tmp_path / "local1.bin", b"LOCAL1")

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
        rom_plugin = install_rom_plugin(window)
        rom_plugin.load_definition_pack(local_pack, persist=True, replace_sources=False)
        hot_sess = rom_plugin.open_rom(hot_bin, persist=False, interactive=False)
        local_sess = rom_plugin.open_rom(local_bin, persist=False, interactive=False)

        reload_calls: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

        def _on_reload(disabled: tuple[str, ...], enabled: tuple[str, ...]) -> None:
            reload_calls.append((disabled, enabled))
            window._reload_plugins_live(disabled, enabled)

        dlg = PluginManagerDialog(
            window.plugin_host,
            plugins_dir=plugins_dir,
            plugin_dirs=window._plugin_dirs,
            on_reload_plugins=_on_reload,
            safety_check=window._plugin_update_safety_check,
            parent=window,
        )
        try:
            # 1) Clean HOT1 ROM + dirty LOCAL1 ROM does NOT block acme.hot disable.
            local_sess.write_table_cells("fuel", {(0, 0): 55.0})
            assert not hot_sess.is_dirty
            assert local_sess.is_dirty
            assert dlg._evaluate_safety_blockers(plugin_id="acme.hot", action="disable") == ""

            # 2) Dirty HOT1 ROM blocks disable AND remove of acme.hot!
            hot_sess.write_table_cells("fuel", {(0, 0): 88.0})
            assert hot_sess.is_dirty
            assert dlg.set_plugin_enabled("acme.hot", False) is False
            assert "unsaved ROM edits" in dlg.status_label.text()
            assert window.plugin_host.get_plugin("acme.hot") is not None

            assert dlg.remove_plugin("acme.hot") is False
            assert "unsaved ROM edits" in dlg.status_label.text()
            assert (plugins_dir / "acme_hot").exists()

            # Interactive _on_remove_selected warns without prompting confirmation question.
            warned: list[tuple[str, str]] = []
            questioned: list[str] = []
            monkeypatch.setattr(
                QMessageBox,
                "warning",
                lambda _p, title, text, *_a: warned.append((title, text)),
            )
            monkeypatch.setattr(
                QMessageBox,
                "question",
                lambda _p, title, *_a: questioned.append(title) or QMessageBox.StandardButton.Yes,
            )
            dlg.refresh(select_id="acme.hot")
            dlg._on_toggle_selected()
            assert len(warned) == 1
            assert "Toggle Blocked" in warned[0][0]
            dlg._on_remove_selected()
            assert len(warned) == 2
            assert "Uninstall Blocked" in warned[1][0]
            assert questioned == []

            # Active session blocker (flashing) blocks enabling/toggling any plugin too.
            window._flashing_active = True
            assert (
                "flashing"
                in dlg._evaluate_safety_blockers(plugin_id="acme.hot", action="enable").lower()
            )
            window._flashing_active = False

            # 3) Clear dirty state -> removal failure invokes _invoke_reload_callback(),
            #    NOT bare _reload_host().
            hot_sess.revert_all()
            assert not hot_sess.is_dirty
            reload_calls.clear()
            host_reload_called: list[bool] = []
            monkeypatch.setattr(dlg, "_reload_host", lambda: host_reload_called.append(True))

            import nulz.qt_ui.dialogs.plugins_dialog as pd_mod

            def _fail_uninstall(_src: Any, _root: Any) -> bool:
                raise OSError("permission denied")

            monkeypatch.setattr(pd_mod, "uninstall_plugin_package", _fail_uninstall)
            assert dlg.remove_plugin("acme.hot") is False
            assert len(reload_calls) == 1
            assert host_reload_called == []
            assert "Failed to remove plugin" in dlg.status_label.text()
        finally:
            dlg.close()
    finally:
        window.shutdown()


class _FakeTransportProvider(TransportProvider):
    provider_id = "acme.fake_transport"
    display_name = "Fake Transport"

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("fake_bus",)

    def default_config(self) -> TransportConfig:
        return TransportConfig(interface="fake_bus")

    def open(self, config: TransportConfig) -> TransportConnection:
        del config
        raise RuntimeError("unused in test")


class _FakeTransportPlugin:
    manifest = PluginManifest(
        plugin_id="acme.transport_plug",
        name="Fake Transport Plugin",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        builtin=True,
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_transport(_FakeTransportProvider())


def test_qt_transport_interface_resets_when_provider_plugin_disabled(
    qt_app: Any, tmp_path: Path
) -> None:
    """Disabling the plugin owning _transport_provider resets transport & syncs controller."""
    settings_path = tmp_path / "settings.json"
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(settings_path),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        window.plugin_host.register_builtin(_FakeTransportPlugin())
        window._reload_plugins_live((), ())
        window._transport_provider = "acme.fake_transport"
        window._transport_interface = "fake_bus"
        window._channel = "CH9"
        window._transport_options = {"custom": 1}
        window._sync_controller_adapter_config()
        assert window.controller.transport_provider == "acme.fake_transport"
        assert window.controller.transport_interface == "fake_bus"

        # Disable the transport plugin -> must fall back cleanly to an active provider.
        window.plugin_host.unload_plugin("acme.transport_plug")
        window._reload_plugins_live(("acme.transport_plug",), ())
        assert window._transport_provider != "acme.fake_transport"
        assert window._transport_interface != "fake_bus"
        assert window._channel == ""
        assert window._transport_options == {}
        assert window.controller.transport_provider == window._transport_provider
        assert window.controller.transport_interface == window._transport_interface
    finally:
        window.shutdown()
        # Avoid leaving synthetic module references if any were cached.
        sys.modules.pop("entry", None)


def test_qt_legacy_plugin_only_definition_sources_migrate_to_dynamic(
    qt_app: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    """Legacy settings containing ONLY plugin rom-defs migrate to dynamic ownership."""
    del qt_app
    monkeypatch.delenv("NULZ_ROM_DEFS_PATH", raising=False)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    settings_path = tmp_path / "settings.json"
    plugin_defs_dir = _write_external_hot_reload_plugin(
        plugins_dir / "acme_hot", plugin_id="acme.hot"
    )
    legacy = dashboard_settings.Settings(
        definition_sources=(
            dashboard_settings.DefinitionSourceSetting(path=str(plugin_defs_dir), enabled=True),
        ),
        definition_sources_configured=True,
        last_defs_path=str(plugin_defs_dir),
    )
    dashboard_settings.save(settings_path, legacy)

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
        rom_plugin = install_rom_plugin(window)
        assert window.controller.settings.definition_sources == ()
        assert window.controller.settings.definition_sources_configured is False
        assert window.controller.settings.last_defs_path == ""
        assert rom_plugin.pack is not None
        assert rom_plugin.pack.by_id("HOT1") is not None
    finally:
        window.shutdown()
        sys.modules.pop("entry", None)


def test_qt_definition_manager_plugin_rows_readonly_and_load_pack_after_clear(
    qt_app: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    """Plugin-managed rows are read-only in DefinitionManagerDialog; load_definition_pack
    after clear stays consistent with _include_plugin_bundled_defs and checks target status."""
    del qt_app
    monkeypatch.delenv("NULZ_ROM_DEFS_PATH", raising=False)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    settings_path = tmp_path / "settings.json"
    _write_external_hot_reload_plugin(plugins_dir / "acme_hot", plugin_id="acme.hot")
    local_pack = _write_local_pack(tmp_path / "local.json", xmlid="LOCAL1")
    broken_plugin_file = plugins_dir / "acme_hot" / "data" / "broken.json"
    broken_plugin_file.write_text("{not-json", encoding="utf-8")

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
        rom_plugin = install_rom_plugin(window)
        # Clear all sources, then load local_pack with replace_sources=False, persist=True:
        # plugin-bundled defs must be active immediately (matching _include_plugin_bundled_defs).
        rom_plugin.apply_definition_sources((), persist=True)
        assert rom_plugin.pack is None
        pack = rom_plugin.load_definition_pack(local_pack, persist=True, replace_sources=False)
        assert pack.by_id("LOCAL1") is not None
        assert pack.by_id("HOT1") is not None

        # Loading a corrupt plugin-owned file behind valid user sources must raise ValueError
        # on the target file status (not falsely pass via statuses[0]).
        with pytest.raises(ValueError):
            rom_plugin.load_definition_pack(broken_plugin_file, persist=True, replace_sources=False)

        # In DefinitionManagerDialog: row 0 = user local_pack, row 1 = plugin-managed acme.hot.
        dlg = DefinitionManagerDialog(
            rom_plugin.def_manager,
            default_packs_provider=rom_plugin._default_definition_candidates,
            parent=window,
        )
        try:
            assert dlg.table.rowCount() == 2
            user_prio = dlg.table.item(0, 0)
            plug_prio = dlg.table.item(1, 0)
            assert user_prio is not None and plug_prio is not None
            assert bool(user_prio.flags() & Qt.ItemFlag.ItemIsUserCheckable)
            assert not bool(plug_prio.flags() & Qt.ItemFlag.ItemIsUserCheckable)

            # Selecting plugin row keeps check/remove locked, while allowing priority reordering.
            dlg.table.selectRow(1)
            assert dlg.move_up_btn.isEnabled()
            assert not dlg.move_down_btn.isEnabled()
            assert not dlg.remove_btn.isEnabled()
            assert "Plugin Manager" in dlg.remove_btn.toolTip()
            assert dlg.set_row_enabled(1, False) is False
            assert dlg.remove_selected() is False
            assert dlg.move_selected(-1) is True
            assert dlg.table.currentRow() == 0

            # Moving the plugin row back down restores row 0 = user, row 1 = plugin.
            assert dlg.move_selected(1) is True
            assert dlg.table.currentRow() == 1

            # Selecting user row above plugin row allows moving user below plugin row too.
            dlg.table.selectRow(0)
            assert dlg.move_down_btn.isEnabled()
            assert dlg.remove_btn.isEnabled()
            assert dlg.move_selected(1) is True
            assert dlg.table.currentRow() == 1
            assert dlg.move_selected(-1) is True
            assert dlg.set_row_enabled(0, False) is True
        finally:
            dlg.close()
    finally:
        window.shutdown()
        sys.modules.pop("entry", None)


class _MutableIfaceTransportProvider(TransportProvider):
    provider_id = "acme.mutable_iface"
    display_name = "Mutable Iface Transport"

    def __init__(self, interfaces: tuple[str, ...]) -> None:
        self._interfaces = interfaces

    def supported_interfaces(self) -> tuple[str, ...]:
        return self._interfaces

    def default_config(self) -> TransportConfig:
        return TransportConfig(interface=self._interfaces[0])

    def open(self, config: TransportConfig) -> TransportConnection:
        del config
        raise RuntimeError("unused in test")


class _OverlayOnlyProvider(RomDefinitionOverlayProvider):
    provider_id = "acme.overlay_guard"
    display_name = "Overlay Guard"

    def resolve_overlay(
        self, image_bytes: bytes, base_definition: Any
    ) -> RomDefinitionOverlay | None:
        del base_definition
        if image_bytes[:6] != b"LOCAL1":
            return None
        return RomDefinitionOverlay(
            added_tables=(
                OverlayTableSpec(
                    id="ov_extra",
                    definition={
                        "id": "ov_extra",
                        "name": "Overlay Extra",
                        "category": "Patch",
                        "type": "1D",
                        "address": 0x30,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {"units": "raw", "to_real": "x", "to_raw": "x"},
                    },
                ),
            )
        )


class _OverlayOnlyPlugin:
    manifest = PluginManifest(
        plugin_id="acme.overlay_only",
        name="Overlay Only",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        builtin=True,
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_rom_overlay_provider(_OverlayOnlyProvider())


def test_qt_overlay_blocker_toggle_rollback_and_removed_iface_channel_clear(
    qt_app: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    """Verify overlay-owned dirty ROM blocking, toggle rollback on reload error, and
    _channel/_transport_options clearing when a transport interface is removed."""
    del qt_app
    monkeypatch.delenv("NULZ_ROM_DEFS_PATH", raising=False)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    settings_path = tmp_path / "settings.json"
    _write_external_hot_reload_plugin(plugins_dir / "acme_hot", plugin_id="acme.hot")
    local_pack = _write_local_pack(tmp_path / "local.json", xmlid="LOCAL1")
    local_bin = tmp_path / "local1.bin"
    raw = bytearray(64)
    raw[0:6] = b"LOCAL1"
    local_bin.write_bytes(bytes(raw))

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
        # 1) Dirty ROM backed only by a plugin's RomDefinitionOverlayProvider blocks disable.
        window.plugin_host.register_builtin(_OverlayOnlyPlugin())
        window._reload_plugins_live((), ())
        rom_plugin = install_rom_plugin(window)
        rom_plugin.load_definition_pack(local_pack, persist=True, replace_sources=False)
        sess = rom_plugin.open_rom(local_bin, persist=False, interactive=False)
        assert sess.resolution is not None
        assert sess.resolution.overlay_provider_id == "acme.overlay_guard"
        sess.write_table_cells("fuel", {(0, 0): 77.0})
        assert sess.is_dirty
        blockers = window._plugin_update_safety_check(
            plugin_id="acme.overlay_only", action="disable"
        )
        assert any("unsaved ROM edits" in b for b in blockers)
        sess.revert_all()

        # 2) Removed interface on active transport provider clears _channel and _transport_options.
        provider_v1 = _MutableIfaceTransportProvider(("bus_old", "bus_new"))
        window.controller.transport_registry.register(provider_v1)
        window._transport_provider = "acme.mutable_iface"
        window._transport_interface = "bus_old"
        window._channel = "COM7"
        window._transport_options = {"baudrate": 500000}
        window.controller.transport_registry.register(_MutableIfaceTransportProvider(("bus_new",)))
        from nulz.qt_ui._shell_plugins_reload import reset_stale_transport_on_plugin_reload

        reset_stale_transport_on_plugin_reload(window)
        assert window._transport_interface == "bus_new"
        assert window._channel == ""
        assert window._transport_options == {}

        # 3) set_plugin_enabled(True) rolls back _disabled/_enabled when reload callback raises,
        #    and _reload_plugins_live keeps previous _enabled_plugins_cache on failure.
        prev_cache = window._enabled_plugins_cache

        def _boom_load_ui(_win: Any) -> None:
            raise RuntimeError("simulated ui reload failure")

        monkeypatch.setattr(window.plugin_host, "load_ui", _boom_load_ui)
        with pytest.raises(RuntimeError, match="simulated ui reload failure"):
            window._reload_plugins_live((), ("acme.hot",))
        assert window._enabled_plugins_cache == prev_cache

        dlg = PluginManagerDialog(
            window.plugin_host,
            plugins_dir=plugins_dir,
            plugin_dirs=window._plugin_dirs,
            disabled_plugins=("acme.hot",),
            enabled_plugins=(),
            on_reload_plugins=lambda _d, _e: (_ for _ in ()).throw(RuntimeError("reload boom")),
            parent=window,
        )
        try:
            assert dlg.set_plugin_enabled("acme.hot", True) is False
            assert "acme.hot" in dlg._disabled
            assert "acme.hot" not in dlg._enabled
            assert "Failed to enable plugin" in dlg.status_label.text()
        finally:
            dlg.close()
    finally:
        window.shutdown()
        sys.modules.pop("entry", None)
