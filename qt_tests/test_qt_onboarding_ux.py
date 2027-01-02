"""Offscreen Qt UI tests for nulz-org/studio#194 onboarding, def priority, adapter, and ROM UX."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from PySide6.QtWidgets import QFileDialog, QMessageBox

from nulz import cli
from nulz.plugins.catalog import CatalogEntry
from nulz.qt_ui._shell_onboarding import (
    PLUGIN_CATALOG_ONBOARDING_TOAST_KEY,
    is_adapter_unconfigured,
)
from nulz.qt_ui.dialogs._flash_confirm_dialogs import build_confirm_dialog
from nulz.qt_ui.dialogs._flash_dialog_builder import (
    ConfirmRefreshState,
    apply_confirm_refresh_state,
)
from nulz.qt_ui.dialogs._settings_dialog_apply import apply_settings_dialog
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog
from nulz.qt_ui.dialogs.protocol_info_dialog import ProtocolInfoDialog
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
from nulz.qt_ui.rom.dialogs import DefinitionManagerDialog, RomInfoDialog
from nulz.qt_ui.rom.plugin import install_rom_plugin
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom.checksums import ChecksumRegistry
from nulz.rom.models import RomDefinition, RomIdDef
from nulz.transport import default_transport_registry
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


@pytest.fixture(scope="module")
def qt_app() -> Any:
    return ensure_qt_app()


def _sample_catalog_entry() -> CatalogEntry:
    return CatalogEntry(
        plugin_id="acme.platform",
        name="Acme Platform Pack",
        description="Official platform definitions, checksums, and flashing.",
        author="Acme",
        github_repo="acme-org/acme-platform",
        asset_prefix="acme-platform",
        capabilities=("rom_definition_source", "checksum", "flash"),
        tags=("platform",),
    )


def _write_xml_fallback(
    path: Path, *, shared_xmlid: str = "DEMO01", extra_xmlid: str = "XMLONLY"
) -> Path:
    path.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom>
    <romid>
      <xmlid>{shared_xmlid}</xmlid>
      <internalidaddress>0000</internalidaddress>
      <internalidstring>DEMO01</internalidstring>
      <filesize>128</filesize>
      <endian>big</endian>
    </romid>
    <table name="Fuel Map" type="1D" category="Fuel" storagetype="uint8" storageaddress="0x20">
      <scaling units="raw" expression="x" to_byte="x" format="0"/>
    </table>
  </rom>
  <rom>
    <romid>
      <xmlid>{extra_xmlid}</xmlid>
      <internalidaddress>0000</internalidaddress>
      <internalidstring>XMLONL</internalidstring>
      <filesize>128</filesize>
      <endian>big</endian>
    </romid>
  </rom>
</roms>
""",
        encoding="utf-8",
    )
    return path


def _write_native_plugin_with_checksum(plugin_dir: Path, *, xmlid: str = "DEMO01") -> Path:
    defs_dir = plugin_dir / "data" / "rom-defs"
    defs_dir.mkdir(parents=True)
    (plugin_dir / "plugin.toml").write_text(
        '[plugin]\nid = "acme.native"\nname = "Acme Native"\nversion = "1.0.0"\n'
        'api_version = "1.0"\nentrypoint = "native_entry:create_plugin"\n'
        'capabilities = ["rom_definition_source", "checksum"]\n',
        encoding="utf-8",
    )
    (plugin_dir / "native_entry.py").write_text(
        "from nulz_studio_sdk import PluginManifest\n"
        "from nulz_studio_sdk.rom import ChecksumDomainStatus, ChecksumReport\n"
        "class _Cs:\n"
        "    provider_id = 'acme.native.cs'\n"
        "    def can_handle(self, rom_def):\n"
        "        return rom_def.format_id == 'nulz-json' and rom_def.rom_id.xmlid == "
        f"{xmlid!r}\n"
        "    def verify(self, data, rom_def):\n"
        "        return ChecksumReport(layout_key='acme-cs', domains=(\n"
        "            ChecksumDomainStatus(key='main', label='Main', field=0x70, "
        "stored=0, calculated=0, valid=True),\n"
        "        ))\n"
        "    def recalculate(self, data, rom_def):\n"
        "        return bytes(data), self.verify(data, rom_def)\n"
        "class _P:\n"
        "    manifest = PluginManifest(\n"
        "        plugin_id='acme.native', name='Acme Native', version='1.0.0',\n"
        "        capabilities=('rom_definition_source', 'checksum'),\n"
        "    )\n"
        "    def register_core(self, ctx):\n"
        "        ctx.register_checksum(_Cs())\n"
        "def create_plugin():\n"
        "    return _P()\n",
        encoding="utf-8",
    )
    (plugin_dir / "data" / "pack.toml").write_text(
        '[pack]\nid = "acme.native"\nrom_defs = "rom-defs"\n',
        encoding="utf-8",
    )
    (defs_dir / "demo01.romdef.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": xmlid,
                            "internal_id_address": 0,
                            "internal_id_string": "DEMO01",
                            "ecu_id": xmlid,
                            "file_size": 128,
                        },
                        "tables": [
                            {
                                "id": "fuel_native",
                                "name": "Native Fuel Map",
                                "category": "Fuel",
                                "type": "1D",
                                "address": 0x20,
                                "storage_type": "uint8",
                                "endian": "big",
                                "rows": 1,
                                "cols": 1,
                                "scaling": {
                                    "name": "raw",
                                    "units": "raw",
                                    "expr": "x",
                                    "to_byte": "x",
                                    "fmt": "0",
                                },
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return defs_dir


def _make_rom_image(path: Path, marker: bytes = b"DEMO01") -> Path:
    buf = bytearray(128)
    buf[0 : len(marker)] = marker
    path.write_bytes(bytes(buf))
    return path


def test_plugin_manager_defaults_to_catalog_and_first_run_hint(qt_app: Any, tmp_path: Path) -> None:
    cat = (_sample_catalog_entry(),)
    settings_path = tmp_path / "settings.json"
    win = DashboardMainWindow(make_plan(settings_path))
    try:
        with mock.patch.object(win, "_load_catalog_entries_local_safe", return_value=cat):
            win._sync_menu_states(force=True)
            assert "1 available" in win._menu_actions["tools.plugins"].text()

            # PluginManagerDialog selects Catalog tab automatically when no external plugins exist.
            dlg = PluginManagerDialog(
                win.plugin_host,
                plugins_dir=win._plugins_dir,
                plugin_dirs=win._plugin_dirs,
                catalog_entries=cat,
                parent=win,
            )
            try:
                assert dlg.tabs.currentIndex() == 1
                assert "1 official available in Catalog" in dlg.summary_label.text()
            finally:
                dlg.close()

            # Explicit initial_tab overrides auto-selection.
            dlg_inst = PluginManagerDialog(
                win.plugin_host,
                plugins_dir=win._plugins_dir,
                plugin_dirs=win._plugin_dirs,
                catalog_entries=cat,
                initial_tab="installed",
                parent=win,
            )
            try:
                assert dlg_inst.tabs.currentIndex() == 0
            finally:
                dlg_inst.close()

            # Offscreen platform skips auto-toast; desktop platform surfaces it once.
            assert win._maybe_show_first_run_plugin_hint(qpa_platform="offscreen") is False
            assert win._maybe_show_first_run_plugin_hint(qpa_platform="windows") is True
            assert win.toasts.has_toast(PLUGIN_CATALOG_ONBOARDING_TOAST_KEY)
            # Closing the toast persists dismissal so it does not nag again.
            entry = next(
                e
                for e in win.toasts._entries
                if e[0].property("toast_key") == PLUGIN_CATALOG_ONBOARDING_TOAST_KEY
            )
            # Core UI toast must remain strictly platform-neutral (no specific plugin name leak).
            assert "Acme Platform Pack" not in entry[1].text()
            assert "acme.platform" not in entry[1].text()
            assert "Plugin Catalog" in entry[1].text()
            assert entry[3] is not None
            entry[3].click()
            qt_app.processEvents()
            assert not win.toasts.has_toast(PLUGIN_CATALOG_ONBOARDING_TOAST_KEY)
            assert win.controller.settings.plugin_catalog_hint_dismissed is True
            assert win._maybe_show_first_run_plugin_hint(qpa_platform="windows") is False
    finally:
        win.shutdown()


def test_prompt_open_rom_surfaces_official_plugins_before_raw_xml(
    qt_app: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    del qt_app
    monkeypatch.delenv("NULZ_ROM_DEFS_PATH", raising=False)
    settings_path = tmp_path / "settings.json"
    win = DashboardMainWindow(make_plan(settings_path))
    try:
        rom_plugin = install_rom_plugin(win)
        assert rom_plugin.pack is None
        opened_tabs: list[str | None] = []
        file_dialog_calls: list[str] = []

        with (
            mock.patch.object(
                win, "_load_catalog_entries_local_safe", return_value=(_sample_catalog_entry(),)
            ),
            mock.patch.object(
                win,
                "open_plugins_dialog",
                side_effect=lambda **kw: opened_tabs.append(kw.get("initial_tab")),
            ),
            mock.patch.object(
                rom_plugin,
                "prompt_load_defs",
                side_effect=lambda: file_dialog_calls.append("load_defs"),
            ),
            mock.patch(
                "nulz.qt_ui._shell_onboarding.prompt_missing_rom_definitions_choice",
                return_value="catalog",
            ),
        ):
            rom_plugin.prompt_open_rom()
        assert opened_tabs == ["catalog"]
        assert file_dialog_calls == []

        # Dismissing the catalog-hint Open ROM Error dialog must NOT open a second QMessageBox.
        xml_path = _write_xml_fallback(tmp_path / "other.xml", shared_xmlid="OTHER1")
        rom_plugin.load_definition_pack(xml_path, persist=False, replace_sources=True)
        fake_rom = tmp_path / "unknown.bin"
        fake_rom.write_bytes(bytes(128))
        warn_calls: list[str] = []
        with (
            mock.patch.object(
                win, "_load_catalog_entries_local_safe", return_value=(_sample_catalog_entry(),)
            ),
            mock.patch.object(QFileDialog, "getOpenFileName", return_value=(str(fake_rom), "")),
            mock.patch.object(
                QMessageBox, "exec", return_value=int(QMessageBox.StandardButton.Close)
            ),
            mock.patch.object(QMessageBox, "clickedButton", return_value=None),
            mock.patch.object(
                QMessageBox, "warning", side_effect=lambda *_a, **_kw: warn_calls.append("warn")
            ),
        ):
            rom_plugin.prompt_open_rom()
        assert warn_calls == []

        # OSError during open_rom shows QMessageBox.warning directly without catalog prompt.
        with (
            mock.patch.object(
                win, "_load_catalog_entries_local_safe", return_value=(_sample_catalog_entry(),)
            ),
            mock.patch.object(QFileDialog, "getOpenFileName", return_value=(str(fake_rom), "")),
            mock.patch.object(rom_plugin, "open_rom", side_effect=OSError("disk read error")),
            mock.patch.object(
                QMessageBox, "warning", side_effect=lambda *_a, **_kw: warn_calls.append("io")
            ),
        ):
            rom_plugin.prompt_open_rom()
        assert warn_calls == ["io"]
    finally:
        win.shutdown()


def test_xml_to_native_plugin_priority_and_explicit_reorder_persistence(
    qt_app: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv("NULZ_ROM_DEFS_PATH", raising=False)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    settings_path = tmp_path / "settings.json"
    xml_path = _write_xml_fallback(tmp_path / "fallback.xml")
    rom_bin = _make_rom_image(tmp_path / "demo01.bin")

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

    win = DashboardMainWindow(plan)
    try:
        rom_plugin = install_rom_plugin(win)
        # 1) User loads RomRaider XML before installing any plugin and opens the ROM.
        rom_plugin.load_definition_pack(xml_path, persist=True, replace_sources=False)
        sess = rom_plugin.open_rom(rom_bin, persist=False, interactive=False)
        assert sess.definition.format_id == "romraider-xml"
        assert sess.has_checksum_provider is False
        assert "WARN" not in rom_plugin.status_pill.text()
        assert not rom_plugin.status_pill.icon().isNull()
        # Warning indicator tooltip must explain the warning instead of omitting session.warnings.
        assert "Warnings:" in rom_plugin.status_pill.toolTip()
        assert "checksum" in rom_plugin.status_pill.toolTip().lower()

        # 2) User installs an official plugin providing native nulz-json + ChecksumProvider.
        plugin_defs_dir = _write_native_plugin_with_checksum(plugins_dir / "acme_native")
        win._reload_plugins_live((), ())
        qt_app.processEvents()
        rec = win.plugin_host.status("acme.native")
        assert rec is not None and rec.state == "loaded"

        # DefinitionManager.load_all() automatically prefers native nulz-json with checksums
        # over RomRaider XML without mutating the source list order behind the user's back.
        entries = rom_plugin.def_manager.entries()
        assert Path(entries[0].path).resolve() == xml_path.resolve()
        assert Path(entries[1].path).resolve() == plugin_defs_dir.resolve()
        assert sess.definition.format_id == "nulz-json"
        assert sess.has_checksum_provider is True
        assert "WARN" not in rom_plugin.status_pill.text()
        assert rom_plugin.status_pill.icon().isNull()
        # XML-only ROM definitions remain accessible alongside the plugin.
        assert rom_plugin.pack is not None
        assert rom_plugin.pack.by_id("XMLONLY") is not None

        # 3) In DefinitionManagerDialog, XML row reports shadowing and plugin row can be moved up.
        dlg = DefinitionManagerDialog(
            rom_plugin.def_manager,
            default_packs_provider=rom_plugin._default_definition_candidates,
            parent=win,
        )
        try:
            xml_status = dlg.table.item(0, 5)
            assert xml_status is not None
            assert "shadowed" in xml_status.text().lower()
            dlg.table.selectRow(1)
            assert dlg.move_up_btn.isEnabled()
            assert dlg.move_selected(-1) is True
            rom_plugin.apply_definition_sources(dlg.result_entries(), persist=True)
        finally:
            dlg.close()

        # Explicit user reorder (plugin above XML) persists without leaking plugin path.
        assert [Path(s.path).resolve() for s in win.controller.settings.definition_sources] == [
            xml_path.resolve()
        ]
        assert win.controller.settings.definition_plugin_priority == 0
        assert sess.definition.format_id == "nulz-json"
        win.controller.wait_background(2.0)
    finally:
        win.shutdown()
        sys.modules.pop("native_entry", None)

    # 4) Restart preserves explicit order, and moving plugin back down persists cleanly.
    win2 = DashboardMainWindow(plan)
    try:
        rom_plugin2 = install_rom_plugin(win2)
        entries2 = rom_plugin2.def_manager.entries()
        assert Path(entries2[0].path).resolve() == plugin_defs_dir.resolve()
        assert Path(entries2[1].path).resolve() == xml_path.resolve()
        dlg2 = DefinitionManagerDialog(
            rom_plugin2.def_manager,
            default_packs_provider=rom_plugin2._default_definition_candidates,
            parent=win2,
        )
        try:
            dlg2.table.selectRow(0)
            assert dlg2.move_down_btn.isEnabled()
            assert dlg2.move_selected(1) is True
            rom_plugin2.apply_definition_sources(dlg2.result_entries(), persist=True)
        finally:
            dlg2.close()
        assert win2.controller.settings.definition_plugin_priority == 1
        assert rom_plugin2.def_manager.prefer_native_with_checksum is False
        first_entry = Path(rom_plugin2.def_manager.entries()[0].path).resolve()
        assert first_entry == xml_path.resolve()
        assert rom_plugin2.pack is not None
        demo_manual = rom_plugin2.pack.by_id("DEMO01")
        assert demo_manual is not None
        assert demo_manual.format_id == "romraider-xml"
    finally:
        win2.shutdown()
        sys.modules.pop("native_entry", None)


def test_windows_unconfigured_adapter_target_ui_and_connect_flow(
    qt_app: Any, tmp_path: Path
) -> None:
    settings_path = tmp_path / "win_settings.json"
    plan = cli.parse_cli(
        ["--no-auto-connect", "--no-log-file", "--settings", str(settings_path)],
        platform="win32",
    )
    assert isinstance(plan, cli.LaunchDashboard)

    win = DashboardMainWindow(plan)
    try:
        win._sync_menu_states(force=True)
        win._paint_tick()
        qt_app.processEvents()

        assert win._transport_provider == ""
        assert win._channel == ""
        assert win.live_can_mode_selected is False
        assert win.hardware_listen_only_supported is False
        assert is_adapter_unconfigured("python-can", "") is True
        assert not hasattr(win, "adapter_target_btn")
        assert "Disconnected" in win.footer.meta_label.text()
        assert not win.footer.adapter_label.isHidden()
        assert "No adapter" in win.footer.adapter_label.text()
        assert "No adapter" in win.act_connect.toolTip()

        # Clicking status-bar adapter text or Connect opens Connection Settings.
        opened_sections: list[object] = []
        with (
            mock.patch.object(
                win,
                "open_settings_dialog",
                side_effect=lambda **kw: opened_sections.append(kw.get("section")),
            ),
            mock.patch.object(win.controller, "start_pcan") as start_pcan_mock,
        ):
            win.footer.adapter_label.clicked.emit()
            win.toggle_connect()
        assert opened_sections == ["connection", "connection"]
        start_pcan_mock.assert_not_called()

        # Plugin hot-reload keeps unconfigured Windows adapter intact (does not flip to python-can).
        win._reload_plugins_live((), ())
        assert win._transport_provider == ""
        assert win._channel == ""

        # ProtocolInfoDialog formats unconfigured adapter cleanly without stray dot/bitrate.
        info_dlg = ProtocolInfoDialog(win.controller, channel=win._channel, ack=True, parent=win)
        try:
            values = [
                it.text()
                for r in range(info_dlg.table.rowCount())
                if (it := info_dlg.table.item(r, 1)) is not None
            ]
            assert any("Not configured" in txt for txt in values)
        finally:
            info_dlg.close()

        # SettingsDialog editing Appearance keeps connection_updated=False when unconfigured.
        sdlg = SettingsDialog(
            theme="dark",
            channel="",
            ack=True,
            demo=False,
            record_trc=False,
            provider_id="",
            interface="",
            transport_registry=default_transport_registry(),
            initial_section="appearance",
            parent=win,
        )
        try:
            sdlg.fps_check.setChecked(True)
            apply_settings_dialog(sdlg)
            assert sdlg.result_value is not None
            assert sdlg.result_value.connection_updated is False
            assert sdlg.result_value.provider_id == ""
        finally:
            sdlg.close()

        # Toggling Demo on Telemetry preserves unconfigured adapter while applying Demo.
        sdlg_demo = SettingsDialog(
            theme="dark",
            channel="",
            ack=True,
            demo=False,
            record_trc=False,
            provider_id="",
            interface="",
            transport_registry=default_transport_registry(),
            initial_section="telemetry",
            parent=win,
        )
        try:
            sdlg_demo.demo_check.setChecked(True)
            apply_settings_dialog(sdlg_demo)
            assert sdlg_demo.result_value is not None
            assert sdlg_demo.result_value.connection_updated is True
            assert sdlg_demo.result_value.demo is True
            assert sdlg_demo.result_value.provider_id == ""
            assert sdlg_demo.result_value.channel == ""
        finally:
            sdlg_demo.close()

        # Visiting Connection without choosing an adapter never fabricates python-can/PCAN.
        sdlg_conn = SettingsDialog(
            theme="dark",
            channel="",
            ack=True,
            demo=False,
            record_trc=False,
            provider_id="",
            interface="",
            transport_registry=default_transport_registry(),
            initial_section="connection",
            parent=win,
        )
        try:
            apply_settings_dialog(sdlg_conn)
            assert sdlg_conn.result_value is not None
            assert sdlg_conn.result_value.connection_updated is False
            assert sdlg_conn.result_value.provider_id == ""
        finally:
            sdlg_conn.close()

        # Configuring an adapter updates both status bar adapter link and Connect tooltip.
        win._transport_provider = "j2534"
        win._transport_interface = "can"
        win._channel = r"C:\Drivers\openport20.dll"
        win._sync_menu_states(force=True)
        win._paint_tick()
        assert not win.footer.adapter_label.isHidden()
        assert "J2534" in win.footer.adapter_label.text()
        assert "openport20.dll" in win.footer.adapter_label.text()
        assert "CAN Bus Stream" in win.act_connect.toolTip()
        assert "openport20.dll" in win.act_connect.toolTip()
    finally:
        win.shutdown()


def test_rom_tree_save_ctrl_s_and_flash_in_memory_wording(
    qt_app: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv("NULZ_ROM_DEFS_PATH", raising=False)
    settings_path = tmp_path / "settings.json"
    xml_path = _write_xml_fallback(tmp_path / "fallback.xml")
    rom_bin = _make_rom_image(tmp_path / "demo01.bin")

    win = DashboardMainWindow(make_plan(settings_path))
    try:
        rom_plugin = install_rom_plugin(win)
        assert rom_plugin.tree_dock.save_btn.isEnabled() is False
        save_session_tip = win._menu_actions["file.save_session"].toolTip().lower()
        assert "workbench session" in save_session_tip
        assert "does not save rom" in save_session_tip

        rom_plugin.load_definition_pack(xml_path, persist=True, replace_sources=False)
        sess = rom_plugin.open_rom(rom_bin, persist=False, interactive=False)
        assert rom_plugin.tree_dock.save_btn.isEnabled() is True
        assert rom_plugin.tree_dock.save_btn.text() == "Save"

        # Edit a cell -> Save button reflects dirty state and Ctrl+S toast clarifies ROM unsaved.
        tbl_id = sess.definition.tables[0].id
        sess.write_table_cells(tbl_id, {(0, 0): 42.0})
        rom_plugin._on_rom_edited()
        assert rom_plugin.tree_dock.save_btn.text() == "Save*"

        # Save a workspace session while ROM is dirty -> toast clarifies ROM edits remain unsaved.
        preset = win._persist_user_preset("Bench Session", win._workspace)
        assert preset is not None
        assert win.save_current_session() is True
        assert any(
            "rom .bin edits remain unsaved" in e[1].text().lower() for e in win.toasts._entries
        )

        # RomInfoDialog clarifies Manual Override wording while keeping "manual override".
        info_dlg = RomInfoDialog(sess, parent=win)
        try:
            assert "manual override" in info_dlg.cs_status.text().lower()
            assert "offline .bin save allowed" in info_dlg.cs_status.text().lower()
        finally:
            info_dlg.close()

        # FlashDialog clarifies in-memory ROM Editor buffer and neutral checksum badges/tooltips.
        ctx = win._collect_active_rom_flash_context()
        assert ctx.active_label == "DEMO01 \u00b7 In-memory ROM Editor"
        fdlg = FlashDialog(
            win.plugin_host.flash_providers,
            checksum_registry=ChecksumRegistry(()),
            active_rom_bytes=ctx.active_bytes,
            active_rom_definition=ctx.active_def,
            active_rom_session=ctx.active_session,
            active_rom_label=ctx.active_label,
            active_rom_dirty=ctx.active_dirty,
            parent=win,
        )
        try:
            assert "in-memory, unsaved edits" in fdlg.rom_status_label.text()
            assert fdlg.check_checksum_badge.text() == "Checksums: unsupported"
            assert "RomRaider XML" in fdlg.check_checksum_badge.toolTip()
            assert not hasattr(fdlg, "checksum_guidance_row")
            cdlg = build_confirm_dialog(fdlg, "write")
            try:
                assert (
                    "Flashing in-memory ROM edits directly (file on disk is unchanged)."
                    in cdlg.warnings_label.text()
                )
                cs_blocker_lines = [
                    ln
                    for ln in cdlg.blockers_label.text().splitlines()
                    if "checksums" in ln.lower()
                ]
                assert len(cs_blocker_lines) == 1
                assert "platform plugin" in cs_blocker_lines[0].lower()
                long_note = (
                    "Full flash write is required because custom patch windows overlap the "
                    "calibration region and cross-flash rules apply across all blocks."
                )
                apply_confirm_refresh_state(
                    cdlg,
                    ConfirmRefreshState(
                        warnings=[],
                        blockers=[],
                        write_mode_options=[("Full flash", "full")],
                        write_mode_note=long_note,
                        lock_write_mode=True,
                    ),
                )
                assert cdlg.write_mode_note_label is not None
                req_h = cdlg.write_mode_note_label.heightForWidth(
                    max(200, max(cdlg.width(), cdlg.minimumWidth()) - 130)
                )
                assert cdlg.write_mode_note_label.height() >= req_h
            finally:
                cdlg.deleteLater()

            # Non-XML definition without ChecksumProvider shows neutral "Checksums: unsupported".
            json_def = RomDefinition(
                rom_id=RomIdDef(
                    xmlid="JSON_NOCS",
                    internal_id_address=0,
                    internal_id_string="DEMO01",
                    file_size=128,
                ),
                checksum_layout=None,
                tables=(),
                format_id="nulz-json",
            )
            fdlg.set_target_image(
                ctx.active_bytes or bytes(128),
                rom_definition=json_def,
                label="json_nocs.bin",
                active_rom_session=None,
            )
            assert fdlg.check_checksum_badge.text() == "Checksums: unsupported"
            assert "checksum provider" in fdlg.check_checksum_badge.toolTip().lower()

            # Unrecognized image without ROM definition shows "Checksums: no ROM definition".
            fdlg.set_target_image(
                ctx.active_bytes or bytes(128),
                rom_definition=None,
                label="unknown.bin",
                active_rom_session=None,
            )
            assert fdlg.check_checksum_badge.text() == "Checksums: no ROM definition"
        finally:
            fdlg.cleanup_signals()
            fdlg.close()

        # Clicking ROM Tree Save triggers direct save_rom() (confirming manual-override dialog).
        clicked_ref: list[object] = []

        def _accept_manual_override(box_self: QMessageBox) -> int:
            for btn in box_self.buttons():
                if box_self.buttonRole(btn) == QMessageBox.ButtonRole.AcceptRole:
                    clicked_ref.clear()
                    clicked_ref.append(btn)
                    return int(QMessageBox.StandardButton.Ok)
            return int(QMessageBox.StandardButton.Cancel)

        def _clicked_btn(_box_self: QMessageBox) -> object:
            return clicked_ref[0] if clicked_ref else None

        with (
            mock.patch.object(QMessageBox, "exec", _accept_manual_override),
            mock.patch.object(QMessageBox, "clickedButton", _clicked_btn),
        ):
            rom_plugin.tree_dock.save_btn.click()
            qt_app.processEvents()
        assert sess.is_dirty is False
        assert rom_plugin.tree_dock.save_btn.text() == "Save"
    finally:
        win.shutdown()
