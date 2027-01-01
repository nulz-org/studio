"""Offscreen PySide6 tests for PluginManagerDialog, catalog install/update, and isolation."""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

from PySide6.QtWidgets import QLabel

from nulz import settings as dash_settings
from nulz.plugins.api import PluginManifest
from nulz.plugins.catalog import (
    CatalogEntry,
    PluginInstallMeta,
    PluginUpdateInfo,
    VerifiedPluginPackage,
    write_install_meta,
)
from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog
from nulz.qt_ui.services import DefaultPluginCatalogService
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.ui_ids import UI_ID_PROPERTY
from nulz.workspace import TabSpec, WidgetSpec, Workspace
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class QtWorkbenchPluginManagerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_phase4e_plugin_manager_ui_persistence_and_isolation(self) -> None:
        # Phase 4E Plugin Manager UI: Installed + Catalog tabs, opt-in subaru toggle
        # (enabled_plugins / disabled_plugins persistence + live reload), mocked 1-click
        # Catalog install & plugin update, local starter install, contract verification,
        # and broken/incompatible plugin isolation.
        def _wait_until(predicate: Any, timeout_s: float = 4.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                self.app.processEvents()
                if predicate():
                    return
                time.sleep(0.01)
            self.fail("timed out waiting for async PluginManagerDialog operation")

        def _plugin_state(host: Any, pid: str) -> str:
            status = host.status(pid)
            assert status is not None
            return str(status.state)

        def _pill_text(win_obj: DashboardMainWindow, pill_id: str) -> str:
            pill = win_obj._mounted_plugin_pills[pill_id]
            assert isinstance(pill, QLabel)
            return pill.text()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pm_settings = root / "pm_env" / "settings.json"
            pm_plugins_dir = pm_settings.parent / "plugins"
            pm_plugins_dir.mkdir(parents=True, exist_ok=True)
            # Place one broken plugin and one API-2.0 incompatible plugin before startup.
            broken_dir = pm_plugins_dir / "broken_ext"
            broken_dir.mkdir()
            (broken_dir / "plugin.toml").write_text(
                '[plugin]\nid = "acme.broken"\nname = "Broken"\nversion = "1.0.0"\n'
                'api_version = "1.0"\nentrypoint = "missing_mod:create_plugin"\n',
                encoding="utf-8",
            )
            incompat_dir = pm_plugins_dir / "incompat_ext"
            incompat_dir.mkdir()
            (incompat_dir / "plugin.toml").write_text(
                '[plugin]\nid = "acme.future"\nname = "Future"\nversion = "1.0.0"\n'
                'api_version = "2.0"\nentrypoint = "mod:create_plugin"\n',
                encoding="utf-8",
            )
            bad_upper_dir = pm_plugins_dir / "BadUpper"
            bad_upper_dir.mkdir()
            (bad_upper_dir / "plugin.toml").write_text("invalid toml [[[", encoding="utf-8")

            cat_entry = CatalogEntry(
                plugin_id="acme.catalog_demo",
                name="Acme Catalog Demo",
                description="Mocked catalog plugin for 1-click install and update tests.",
                author="Acme",
                github_repo="acme-org/nulz-catalog-demo",
                asset_prefix="acme-catalog-demo",
                capabilities=("status_pill",),
                tags=("demo", "catalog"),
            )

            pm_win = DashboardMainWindow(make_plan(pm_settings))
            try:
                self.app.processEvents()
                self.assertIn("tools.plugins", pm_win._menu_actions)
                self.assertIn("dbc.load_file", pm_win._menu_actions)
                self.assertEqual(_plugin_state(pm_win.plugin_host, "acme.broken"), "failed")
                self.assertEqual(_plugin_state(pm_win.plugin_host, "acme.future"), "incompatible")
                self.assertEqual(_plugin_state(pm_win.plugin_host, "dir:BadUpper"), "failed")
                # Built-in opt-in subaru plugin starts disabled by default.
                self.assertEqual(_plugin_state(pm_win.plugin_host, "subaru"), "disabled")
                self.assertIsNone(pm_win.plugin_host.dyno_presets.get("subaru_wrx_5mt"))

                # Load a DBC file via DbcCanPlugin tap and verify unloading clears channels.
                dbc_plugin = pm_win.plugin_host.get_plugin("dbc_can")
                assert dbc_plugin is not None
                dbc_plugin.protocol.add_dbc_text(
                    'BO_ 256 TEST_MSG: 8 ECU\n SG_ SigA : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                )
                dbc_plugin._attach_live_tap(pm_win)
                assert pm_win.controller.catalog is not None
                self.assertIn("dbc:test_msg.siga", pm_win.controller.catalog)

                dlg = PluginManagerDialog(
                    pm_win.plugin_host,
                    plugins_dir=pm_win._plugins_dir,
                    plugin_dirs=pm_win._plugin_dirs,
                    disabled_plugins=pm_win.controller.settings.disabled_plugins,
                    enabled_plugins=pm_win.controller.settings.enabled_plugins,
                    cli_disabled_plugins=("acme.cli_locked",),
                    on_toggle_state_changed=pm_win._store_plugin_toggle_state,
                    on_reload_plugins=pm_win._reload_plugins_live,
                    on_apply_verified_plugin=pm_win.apply_verified_plugin_live,
                    catalog_entries=(cat_entry,),
                    parent=pm_win,
                )
                try:
                    # Both Installed and Catalog tabs are populated.
                    self.assertEqual(dlg.tabs.count(), 2)
                    self.assertIn("Installed", dlg.tabs.tabText(0))
                    self.assertIn("Catalog", dlg.tabs.tabText(1))
                    self.assertEqual(dlg.catalog_table.rowCount(), 1)
                    cat_item = dlg.catalog_table.item(0, 1)
                    assert cat_item is not None
                    self.assertEqual(cat_item.text(), "acme.catalog_demo")
                    self.assertTrue(dlg.install_catalog_btn.isEnabled())

                    # Install starter template directory live via Plugin Manager.
                    starter_dir = (
                        Path(__file__).resolve().parents[1]
                        / "nulz"
                        / "plugins"
                        / "starter_template"
                    )
                    ok, _msg = dlg.install_from_path(starter_dir)
                    self.assertTrue(ok)
                    self.assertEqual(_plugin_state(pm_win.plugin_host, "example.starter"), "loaded")
                    self.assertIn("example.starter.pill", pm_win._mounted_plugin_pills)

                    # Manual UI contract verification button/flow is removed (SDK/CI-only).
                    self.assertFalse(hasattr(dlg, "verify_btn"))
                    self.assertFalse(hasattr(dlg, "verify_selected_plugin"))

                    # Remove uppercase broken plugin cleanly via Plugin Manager.
                    self.assertTrue(dlg.remove_plugin("dir:BadUpper"))
                    self.assertIsNone(pm_win.plugin_host.status("dir:BadUpper"))
                    self.assertFalse(bad_upper_dir.exists())

                    # CLI-disabled plugin cannot be re-enabled in UI.
                    self.assertFalse(dlg.set_plugin_enabled("acme.cli_locked", True))
                    self.assertIn("--disable-plugin", dlg.status_label.text())

                    # Installing an external plugin with a reserved built-in ID must be rejected
                    # without unloading the live built-in or wiping its loaded DBC state.
                    spoof_dbc = root / "spoof_dbc"
                    spoof_dbc.mkdir()
                    (spoof_dbc / "plugin.toml").write_text(
                        '[plugin]\nid = "dbc_can"\nname = "Spoof DBC"\nversion = "1.0.0"\n'
                        'api_version = "1.0"\nentrypoint = "p:create_plugin"\n',
                        encoding="utf-8",
                    )
                    (spoof_dbc / "p.py").write_text("x = 1\n", encoding="utf-8")
                    ok_spoof, msg_spoof = dlg.install_from_path(spoof_dbc)
                    self.assertFalse(ok_spoof)
                    self.assertIn("reserved", msg_spoof.lower())
                    assert pm_win.controller.catalog is not None
                    self.assertIn("dbc:test_msg.siga", pm_win.controller.catalog)

                    # Failing to enable a broken plugin rolls back disabled_plugins cleanly.
                    dlg._disabled.add("acme.broken")
                    self.assertFalse(dlg.set_plugin_enabled("acme.broken", True))
                    self.assertIn("acme.broken", dlg.disabled_plugins)
                    dlg._disabled.discard("acme.broken")

                    # Toggle opt-in subaru plugin ON -> registers SSM2, checksums, dyno preset.
                    self.assertTrue(dlg.set_plugin_enabled("subaru", True))
                    self.assertEqual(_plugin_state(pm_win.plugin_host, "subaru"), "loaded")
                    self.assertIn("subaru", pm_win.controller.settings.enabled_plugins)
                    self.assertIsNotNone(pm_win.plugin_host.protocols.get("ssm"))
                    self.assertIsNotNone(pm_win.plugin_host.dyno_presets.get("subaru_wrx_5mt"))

                    # Mocked 1-click Catalog install -> v1.0.0, reloads live, Installed tab.
                    def _build_verified_catalog_pkg(ver: str) -> VerifiedPluginPackage:
                        zpath = root / f"acme-catalog-demo-v{ver}.zip"
                        with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                            zf.writestr(
                                "plugin.toml",
                                f'[plugin]\nid = "acme.catalog_demo"\nname = "Acme Catalog Demo"\n'
                                f'version = "{ver}"\napi_version = "1.0"\n'
                                'entrypoint = "mod:create_plugin"\n'
                                'capabilities = ["status_pill"]\n',
                            )
                            zf.writestr(
                                "mod.py",
                                "from nulz_studio_sdk import PluginManifest, StatusPillSpec\n"
                                f"VER = {ver!r}\n"
                                "class _P:\n"
                                "    manifest = PluginManifest(\n"
                                "        plugin_id='acme.catalog_demo', name='Acme Catalog Demo',\n"
                                "        version=VER, capabilities=('status_pill',),\n"
                                "    )\n"
                                "    def register_core(self, ctx): pass\n"
                                "    def register_ui(self, ctx):\n"
                                "        from PySide6.QtWidgets import QLabel\n"
                                "        ctx.register_status_pill(StatusPillSpec(\n"
                                "            pill_id='acme.catalog_demo.pill', label='Catalog',\n"
                                "            factory=lambda w, v=VER: QLabel(f'cat-{v}', w),\n"
                                "        ))\n"
                                "def create_plugin(): return _P()\n",
                            )
                        importlib.invalidate_caches()
                        sha = hashlib.sha256(zpath.read_bytes()).hexdigest()
                        meta = PluginInstallMeta(
                            plugin_id="acme.catalog_demo",
                            version=ver,
                            github_repo=cat_entry.github_repo,
                            release_tag=f"v{ver}",
                            asset_name=zpath.name,
                            sha256=sha,
                            source="catalog",
                        )
                        man = PluginManifest(
                            plugin_id="acme.catalog_demo",
                            name="Acme Catalog Demo",
                            version=ver,
                            capabilities=("status_pill",),
                        )
                        return VerifiedPluginPackage(
                            plugin_id="acme.catalog_demo",
                            version=ver,
                            package_path=zpath,
                            sha256=sha,
                            manifest=man,
                            meta=meta,
                        )

                    def _mock_download_v1(
                        _entry: CatalogEntry, **kwargs: Any
                    ) -> VerifiedPluginPackage:
                        cb = kwargs.get("progress_cb")
                        if cb is not None:
                            cb("download", 512, 512)
                        return _build_verified_catalog_pkg("1.0.0")

                    dlg.tabs.setCurrentIndex(1)
                    dlg.catalog_table.selectRow(0)
                    with mock.patch(
                        "nulz.qt_ui.dialogs.plugins_dialog.download_and_verify_plugin",
                        side_effect=_mock_download_v1,
                    ):
                        dlg.install_catalog_btn.click()
                        _wait_until(
                            lambda: (
                                (not dlg._busy)
                                and pm_win.plugin_host.status("acme.catalog_demo") is not None
                            )
                        )
                    self.assertEqual(dlg.tabs.currentIndex(), 0)
                    self.assertEqual(
                        _plugin_state(pm_win.plugin_host, "acme.catalog_demo"), "loaded"
                    )
                    self.assertEqual(_pill_text(pm_win, "acme.catalog_demo.pill"), "cat-1.0.0")
                    self.assertEqual(dlg.catalog_table.rowCount(), 0)

                    # Mocked plugin update check + Update Selected -> upgrades v1.0.0 -> v1.1.0!
                    def _mock_check_updates(
                        _plugins_dir: Path, _catalog: Any, **_kwargs: Any
                    ) -> list[PluginUpdateInfo]:
                        return [
                            PluginUpdateInfo(
                                plugin_id="acme.catalog_demo",
                                installed_version="1.0.0",
                                latest_version="1.1.0",
                                status="update_available",
                                github_repo=cat_entry.github_repo,
                            )
                        ]

                    def _mock_download_v11(
                        _entry: CatalogEntry, **kwargs: Any
                    ) -> VerifiedPluginPackage:
                        cb = kwargs.get("progress_cb")
                        if cb is not None:
                            cb("download", 100, 100)
                        return _build_verified_catalog_pkg("1.1.0")

                    with mock.patch(
                        "nulz.qt_ui.dialogs.plugins_dialog.check_plugin_updates",
                        side_effect=_mock_check_updates,
                    ):
                        dlg.check_updates_btn.click()
                        _wait_until(lambda: (not dlg._busy) and dlg.update_all_btn.isEnabled())
                    self.assertIn("1.1.0", dlg.status_label.text())
                    # Select acme.catalog_demo row so Update Selected button is enabled.
                    cat_row = next(
                        r
                        for r in range(dlg.table.rowCount())
                        if (it := dlg.table.item(r, 1)) is not None
                        and it.text() == "acme.catalog_demo"
                    )
                    dlg.table.selectRow(cat_row)
                    self.assertTrue(dlg.update_selected_btn.isEnabled())

                    with mock.patch(
                        "nulz.qt_ui.dialogs.plugins_dialog.download_and_verify_plugin",
                        side_effect=_mock_download_v11,
                    ):
                        dlg.update_selected_btn.click()
                        _wait_until(
                            lambda: (
                                (not dlg._busy)
                                and _pill_text(pm_win, "acme.catalog_demo.pill") == "cat-1.1.0"
                            )
                        )
                    self.assertFalse(dlg.update_all_btn.isEnabled())
                    self.assertIn("1.1.0", dlg.status_label.text())

                    # Disable dbc_can live: menu unmounted, DBC channels cleaned up, persisted.
                    self.assertTrue(dlg.set_plugin_enabled("dbc_can", False))
                    self.assertEqual(_plugin_state(pm_win.plugin_host, "dbc_can"), "disabled")
                    self.assertNotIn("dbc.load_file", pm_win._menu_actions)
                    assert pm_win.controller.catalog is not None
                    self.assertNotIn("dbc:test_msg.siga", pm_win.controller.catalog)
                    self.assertIn("dbc_can", pm_win.controller.settings.disabled_plugins)

                    # Persist non-empty hero; relaunch must keep hero + toggle state.
                    pm_win.controller.store_settings(hero=("engine_rpm", "coolant_temp_c"))

                    # Core plugin cannot be disabled.
                    self.assertFalse(dlg.set_plugin_enabled("core.workbench", False))

                    # Remove installed starter & catalog plugins cleanly.
                    self.assertTrue(dlg.remove_plugin("example.starter"))
                    self.assertIsNone(pm_win.plugin_host.status("example.starter"))
                    self.assertNotIn("example.starter.pill", pm_win._mounted_plugin_pills)
                    self.assertTrue(dlg.remove_plugin("acme.catalog_demo"))
                    self.assertIsNone(pm_win.plugin_host.status("acme.catalog_demo"))
                finally:
                    dlg.deleteLater()
                pm_win.controller.flush_settings(timeout=2.0)
            finally:
                pm_win.shutdown()
                pm_win.deleteLater()
                self.app.processEvents()

            # Relaunch with persisted settings: subaru stays enabled, dbc_can stays disabled.
            pm_win2 = DashboardMainWindow(make_plan(pm_settings))
            try:
                self.app.processEvents()
                self.assertEqual(_plugin_state(pm_win2.plugin_host, "subaru"), "loaded")
                self.assertEqual(_plugin_state(pm_win2.plugin_host, "dbc_can"), "disabled")
                self.assertIn("subaru", pm_win2.controller.settings.enabled_plugins)
                self.assertIn("dbc_can", pm_win2.controller.settings.disabled_plugins)
                self.assertIsNotNone(pm_win2.plugin_host.dyno_presets.get("subaru_wrx_5mt"))
                self.assertEqual(pm_win2.controller.settings.hero, ("engine_rpm", "coolant_temp_c"))
                self.assertNotIn("dbc.load_file", pm_win2._menu_actions)
                self.assertEqual(_plugin_state(pm_win2.plugin_host, "acme.broken"), "failed")
                self.assertEqual(_plugin_state(pm_win2.plugin_host, "acme.future"), "incompatible")

                # Toggle subaru back OFF live -> unregistered and persisted in disabled_plugins.
                dlg_off = PluginManagerDialog(
                    pm_win2.plugin_host,
                    plugins_dir=pm_win2._plugins_dir,
                    plugin_dirs=pm_win2._plugin_dirs,
                    disabled_plugins=pm_win2.controller.settings.disabled_plugins,
                    enabled_plugins=pm_win2.controller.settings.enabled_plugins,
                    on_toggle_state_changed=pm_win2._store_plugin_toggle_state,
                    on_reload_plugins=pm_win2._reload_plugins_live,
                    parent=pm_win2,
                )
                try:
                    self.assertTrue(dlg_off.set_plugin_enabled("subaru", False))
                    self.assertEqual(_plugin_state(pm_win2.plugin_host, "subaru"), "disabled")
                    self.assertNotIn("subaru", pm_win2.controller.settings.enabled_plugins)
                    self.assertIn("subaru", pm_win2.controller.settings.disabled_plugins)
                    self.assertIsNone(pm_win2.plugin_host.dyno_presets.get("subaru_wrx_5mt"))
                finally:
                    dlg_off.deleteLater()
            finally:
                pm_win2.shutdown()
                pm_win2.deleteLater()
                self.app.processEvents()

            # Round-3 Qt regressions:
            # 1) Live upgrade (v1 -> v2) remounts pills, toolbar items, docks, cards, and menus.
            # 2) Failed remove without on_reload_plugins restores the plugin.
            live_settings = root / "live_upgrade_env" / "settings.json"
            live_plugins_dir = live_settings.parent / "plugins"
            live_plugins_dir.mkdir(parents=True, exist_ok=True)
            v1_src = root / "acme_live_v1"
            v2_src = root / "acme_live_v2"
            for src_dir, ver in ((v1_src, "1.0.0"), (v2_src, "2.0.0")):
                src_dir.mkdir()
                (src_dir / "plugin.toml").write_text(
                    f'[plugin]\nid = "acme.live"\nname = "Live {ver}"\nversion = "{ver}"\n'
                    'api_version = "1.0"\nentrypoint = "mod:create_plugin"\n'
                    'capabilities = ["status_pill", "menu", "widget"]\n',
                    encoding="utf-8",
                )
                (src_dir / "mod.py").write_text(
                    "from nulz_studio_sdk import (\n"
                    "    MenuContribution, MenuItemSpec, PluginManifest, StatusPillSpec,\n"
                    "    WidgetTypeSpec,\n"
                    ")\n"
                    f"VER = {ver!r}\n"
                    "class _Plugin:\n"
                    "    manifest = PluginManifest(\n"
                    "        plugin_id='acme.live', name='Live', version=VER,\n"
                    "        capabilities=('status_pill', 'menu', 'widget'),\n"
                    "    )\n"
                    "    def register_core(self, ctx): pass\n"
                    "    def register_ui(self, ctx):\n"
                    "        from PySide6.QtWidgets import QLabel\n"
                    "        from nulz.qt_ui.card_base import WidgetCardBase\n"
                    "        class _Card(WidgetCardBase):\n"
                    "            def __init__(self, spec, parent=None):\n"
                    "                super().__init__(spec, parent)\n"
                    "                self.plugin_ver = VER\n"
                    "        win = ctx.window\n"
                    "        ctx.register_status_pill(StatusPillSpec(\n"
                    "            pill_id='acme.live.pill', label='Live',\n"
                    "            factory=lambda w, v=VER: QLabel(f'v{v}', w),\n"
                    "        ))\n"
                    "        ctx.register_widget(WidgetTypeSpec(\n"
                    "            type_id='acme.live_card', label='Live Card',\n"
                    "            default_w=6, default_h=4,\n"
                    "            factory=lambda spec, parent=None: _Card(spec, parent),\n"
                    "        ))\n"
                    "        ctx.register_menu(MenuContribution(\n"
                    "            menu_id='tools', title='Tools',\n"
                    "            items=(MenuItemSpec(\n"
                    "                item_id='acme.live.ping', action_id='acme.live.ping',\n"
                    "                label=f'Ping {VER}',\n"
                    "                handler=lambda w=win, v=VER:\n"
                    "                    setattr(w, '_last_live_ping', v),\n"
                    "            ),),\n"
                    "        ))\n"
                    "def create_plugin(): return _Plugin()\n",
                    encoding="utf-8",
                )

            ui_ws = Workspace(
                active_tab_id="tab-live",
                tabs=(
                    TabSpec(
                        id="tab-live",
                        name="Live Tab",
                        widgets=(
                            WidgetSpec(
                                id="w-live",
                                type="acme.live_card",
                                title="Live Card",
                                ids=("rpm",),
                                x=0,
                                y=0,
                                w=6,
                                h=4,
                            ),
                        ),
                    ),
                ),
            )
            dash_settings.save(live_settings, dash_settings.Settings(workspace=ui_ws))

            live_win = DashboardMainWindow(make_plan(live_settings))
            try:
                self.app.processEvents()
                # Workspace with UI-only plugin widget survived load before plugin was installed!
                self.assertEqual(live_win._workspace.tabs[0].widgets[0].type, "acme.live_card")

                def _store_disabled(ids: tuple[str, ...]) -> None:
                    live_win.controller.store_settings(disabled_plugins=ids)

                dlg2 = PluginManagerDialog(
                    live_win.plugin_host,
                    plugins_dir=live_win._plugins_dir,
                    plugin_dirs=live_win._plugin_dirs,
                    disabled_plugins=live_win.controller.settings.disabled_plugins,
                    on_disabled_changed=_store_disabled,
                    on_reload_plugins=live_win._reload_plugins_live,
                    parent=live_win,
                )
                try:
                    ok1, _ = dlg2.install_from_path(v1_src)
                    self.assertTrue(ok1)
                    self.app.processEvents()
                    self.assertEqual(_pill_text(live_win, "acme.live.pill"), "v1.0.0")
                    live_win._menu_actions["acme.live.ping"].trigger()
                    self.assertEqual(getattr(live_win, "_last_live_ping", None), "1.0.0")
                    card_v1 = live_win.workspace_area.canvas._cards["w-live"]
                    self.assertEqual(getattr(card_v1, "plugin_ver", None), "1.0.0")

                    # Live overwrite upgrade v1 -> v2 must remount pill, menu handler, and card.
                    ok2, _ = dlg2.install_from_path(v2_src, overwrite=True)
                    self.assertTrue(ok2)
                    self.app.processEvents()
                    self.assertEqual(_pill_text(live_win, "acme.live.pill"), "v2.0.0")
                    live_win._menu_actions["acme.live.ping"].trigger()
                    self.assertEqual(getattr(live_win, "_last_live_ping", None), "2.0.0")
                    card_v2 = live_win.workspace_area.canvas._cards["w-live"]
                    self.assertEqual(getattr(card_v2, "plugin_ver", None), "2.0.0")

                    # Failed remove without on_reload_plugins restores plugin via fallback load.
                    dlg_no_cb = PluginManagerDialog(
                        live_win.plugin_host,
                        plugins_dir=live_win._plugins_dir,
                        plugin_dirs=live_win._plugin_dirs,
                        parent=live_win,
                    )
                    try:
                        with mock.patch(
                            "nulz.qt_ui.dialogs.plugins_dialog.uninstall_plugin_package",
                            side_effect=PermissionError("busy"),
                        ):
                            self.assertFalse(dlg_no_cb.remove_plugin("acme.live"))
                        self.assertEqual(_plugin_state(live_win.plugin_host, "acme.live"), "loaded")
                    finally:
                        dlg_no_cb.deleteLater()
                finally:
                    dlg2.deleteLater()
            finally:
                live_win.shutdown()
                live_win.deleteLater()
                self.app.processEvents()

    def test_open_plugins_dialog_ui_ids_and_service_forwarding(self) -> None:
        def _wait_until(predicate: Any, timeout_s: float = 4.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                self.app.processEvents()
                if predicate():
                    return
                time.sleep(0.01)
            self.fail("timed out waiting for async PluginManagerDialog operation")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            plugins_dir = root / "plugins"
            ext_dir = plugins_dir / "acme.catalog_demo"
            ext_dir.mkdir(parents=True)
            (ext_dir / "plugin.toml").write_text(
                '[plugin]\nid = "acme.catalog_demo"\nname = "Acme Catalog Demo"\n'
                'version = "1.0.0"\napi_version = "1.0"\nentrypoint = "mod:create_plugin"\n',
                encoding="utf-8",
            )
            (ext_dir / "mod.py").write_text(
                "from nulz_studio_sdk import PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(\n"
                "        plugin_id='acme.catalog_demo', name='Acme Catalog Demo', version='1.0.0'\n"
                "    )\n"
                "    def register_core(self, ctx): pass\n"
                "def create_plugin(): return _P()\n",
                encoding="utf-8",
            )
            cat_entry = CatalogEntry(
                plugin_id="acme.catalog_demo",
                name="Acme Catalog Demo",
                github_repo="acme-org/nulz-catalog-demo",
                asset_prefix="acme-catalog-demo",
            )
            default_entry = CatalogEntry(
                plugin_id="acme.default_demo",
                name="Acme Default Demo",
                github_repo="acme-org/nulz-default-demo",
                asset_prefix="acme-default-demo",
            )
            write_install_meta(
                ext_dir,
                PluginInstallMeta(
                    plugin_id="acme.catalog_demo",
                    version="1.0.0",
                    github_repo=cat_entry.github_repo,
                    release_tag="v1.0.0",
                    asset_name="acme-catalog-demo-1.0.0.zip",
                    sha256="a" * 64,
                    source="catalog",
                ),
            )

            win = DashboardMainWindow(make_plan(settings_path))
            try:
                self.app.processEvents()
                self.assertEqual(win.property(UI_ID_PROPERTY), "shell.window")
                self.assertEqual(win.menuBar().property(UI_ID_PROPERTY), "menu.bar")

                def _default_urlopen(_req: Any, **_kwargs: Any) -> io.BytesIO:
                    return io.BytesIO(b"[]")

                def _override_urlopen(_req: Any, **_kwargs: Any) -> io.BytesIO:
                    return io.BytesIO(b"[]")

                captured_calls: list[dict[str, Any]] = []

                class _FakeDialog:
                    def __init__(self, *_args: Any, **kwargs: Any) -> None:
                        captured_calls.append(kwargs)

                    def exec(self) -> int:
                        return 0

                    def deleteLater(self) -> None:
                        pass

                with mock.patch(
                    "nulz.qt_ui.dialogs.plugins_dialog.PluginManagerDialog",
                    side_effect=_FakeDialog,
                ):
                    # Explicit keyword arguments are forwarded directly.
                    win.open_plugins_dialog(
                        catalog_entries=(cat_entry,),
                        urlopen_fn=_override_urlopen,
                    )
                    self.assertEqual(len(captured_calls), 1)
                    self.assertEqual(captured_calls[-1]["catalog_entries"], (cat_entry,))
                    self.assertIs(captured_calls[-1]["urlopen_fn"], _override_urlopen)

                    # Configured WorkbenchServices.plugin_catalog is used by default and via menu.
                    win.configure_services(
                        win.base_services.with_overrides(
                            plugin_catalog=DefaultPluginCatalogService(
                                catalog_entries=(default_entry,),
                                urlopen_fn=_default_urlopen,
                            )
                        )
                    )
                    win.open_plugins_dialog()
                    self.assertEqual(captured_calls[-1]["catalog_entries"], (default_entry,))
                    self.assertIs(captured_calls[-1]["urlopen_fn"], _default_urlopen)
                    self.assertIs(captured_calls[-1]["dialogs"], win.services.dialogs)

                    win._menu_actions["tools.plugins"].trigger()
                    self.assertEqual(len(captured_calls), 3)
                    self.assertEqual(captured_calls[-1]["catalog_entries"], (default_entry,))
                    self.assertIs(captured_calls[-1]["urlopen_fn"], _default_urlopen)
                    self.assertIs(captured_calls[-1]["dialogs"], win.services.dialogs)

                    # Explicit kwargs override window defaults.
                    win.open_plugins_dialog(
                        catalog_entries=(cat_entry,),
                        urlopen_fn=_override_urlopen,
                    )
                    self.assertEqual(captured_calls[-1]["catalog_entries"], (cat_entry,))
                    self.assertIs(captured_calls[-1]["urlopen_fn"], _override_urlopen)

                requested_urls: list[str] = []
                release_payload = [
                    {
                        "tag_name": "v1.1.0",
                        "draft": False,
                        "prerelease": False,
                        "assets": [
                            {
                                "name": "acme-catalog-demo-1.1.0.zip",
                                "browser_download_url": (
                                    "https://github.com/acme-org/nulz-catalog-demo/"
                                    "releases/download/v1.1.0/acme-catalog-demo-1.1.0.zip"
                                ),
                                "size": 128,
                            },
                            {
                                "name": "SHA256SUMS.txt",
                                "browser_download_url": (
                                    "https://github.com/acme-org/nulz-catalog-demo/"
                                    "releases/download/v1.1.0/SHA256SUMS.txt"
                                ),
                                "size": 96,
                            },
                        ],
                    }
                ]

                def _stub_urlopen(req: Any, timeout: float = 0.0) -> io.BytesIO:
                    _ = timeout
                    requested_urls.append(str(req.full_url))
                    return io.BytesIO(json.dumps(release_payload).encode("utf-8"))

                dlg = PluginManagerDialog(
                    win.plugin_host,
                    plugins_dir=plugins_dir,
                    plugin_dirs=(plugins_dir,),
                    catalog_entries=(cat_entry, default_entry),
                    urlopen_fn=_stub_urlopen,
                    parent=win,
                )
                try:
                    expected_ids = {
                        dlg: "dialog.plugins",
                        dlg.tabs: "dialog.plugins.tabs",
                        dlg.table: "dialog.plugins.table",
                        dlg.details_box: "dialog.plugins.details",
                        dlg.toggle_btn: "dialog.plugins.toggle_btn",
                        dlg.check_updates_btn: "dialog.plugins.check_updates_btn",
                        dlg.update_selected_btn: "dialog.plugins.update_selected_btn",
                        dlg.update_all_btn: "dialog.plugins.update_all_btn",
                        dlg.open_updates_btn: "dialog.plugins.open_updates_btn",
                        dlg.install_zip_btn: "dialog.plugins.install_zip_btn",
                        dlg.install_dir_btn: "dialog.plugins.install_dir_btn",
                        dlg.remove_btn: "dialog.plugins.remove_btn",
                        dlg.catalog_table: "dialog.plugins.catalog_table",
                        dlg.catalog_details_box: "dialog.plugins.catalog_details",
                        dlg.install_catalog_btn: "dialog.plugins.install_catalog_btn",
                        dlg.progress_bar: "dialog.plugins.progress",
                        dlg.status_label: "dialog.plugins.status",
                        dlg.cancel_btn: "dialog.plugins.cancel_btn",
                        dlg.close_box: "dialog.plugins.close_box",
                    }
                    self.assertFalse(hasattr(dlg, "verify_btn"))
                    for widget, expected_id in expected_ids.items():
                        self.assertEqual(widget.property(UI_ID_PROPERTY), expected_id)

                    # End-to-end check_plugin_updates uses the injected urlopen_fn.
                    self.assertTrue(dlg.start_check_updates())
                    _wait_until(lambda: (not dlg._busy) and dlg.update_all_btn.isEnabled())
                    self.assertEqual(
                        requested_urls,
                        [
                            "https://api.github.com/repos/acme-org/nulz-catalog-demo/releases?per_page=30"
                        ],
                    )
                    self.assertIn("1.1.0", dlg.status_label.text())

                    # download_and_verify_plugin receives urlopen_fn during catalog install.
                    install_urlopen_seen: list[Any] = []

                    def _capture_install(*_args: Any, **kwargs: Any) -> VerifiedPluginPackage:
                        install_urlopen_seen.append(kwargs.get("urlopen_fn"))
                        raise RuntimeError("stop after capture")

                    with (
                        mock.patch(
                            "nulz.qt_ui.dialogs.plugins_dialog.download_and_verify_plugin",
                            side_effect=_capture_install,
                        ),
                        mock.patch("nulz.qt_ui.dialogs.plugins_dialog.QMessageBox.warning"),
                    ):
                        self.assertTrue(dlg.start_catalog_install(default_entry))
                        _wait_until(lambda: not dlg._busy)
                    self.assertEqual(len(install_urlopen_seen), 1)
                    self.assertIs(install_urlopen_seen[0], _stub_urlopen)

                    # download_and_verify_plugin receives urlopen_fn during plugin update.
                    update_urlopen_seen: list[Any] = []

                    def _capture_update(*_args: Any, **kwargs: Any) -> VerifiedPluginPackage:
                        update_urlopen_seen.append(kwargs.get("urlopen_fn"))
                        raise RuntimeError("stop after capture")

                    with (
                        mock.patch(
                            "nulz.qt_ui.dialogs.plugins_dialog.download_and_verify_plugin",
                            side_effect=_capture_update,
                        ),
                        mock.patch("nulz.qt_ui.dialogs.plugins_dialog.QMessageBox.warning"),
                    ):
                        self.assertTrue(dlg.start_update_plugins(["acme.catalog_demo"]))
                        _wait_until(lambda: not dlg._busy)
                    self.assertEqual(len(update_urlopen_seen), 1)
                    self.assertIs(update_urlopen_seen[0], _stub_urlopen)
                finally:
                    dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_live_installed_status_pill_is_visible_on_already_shown_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win = DashboardMainWindow(make_plan(root / "settings.json"))
            try:
                win.show()
                self.app.processEvents()

                dlg = PluginManagerDialog(
                    win.plugin_host,
                    plugins_dir=win._plugins_dir,
                    plugin_dirs=win._plugin_dirs,
                    disabled_plugins=win.controller.settings.disabled_plugins,
                    enabled_plugins=win.controller.settings.enabled_plugins,
                    on_disabled_changed=win._store_plugin_toggle_state,
                    on_toggle_state_changed=win._store_plugin_toggle_state,
                    on_reload_plugins=win._reload_plugins_live,
                    on_apply_verified_plugin=win.apply_verified_plugin_live,
                    catalog_entries=(),
                    parent=win,
                )
                try:
                    starter_dir = (
                        Path(__file__).resolve().parents[1]
                        / "nulz"
                        / "plugins"
                        / "starter_template"
                    )
                    ok, _msg = dlg.install_from_path(starter_dir)
                    self.assertTrue(ok)
                    self.app.processEvents()

                    pill = win._mounted_plugin_pills.get("example.starter.pill")
                    self.assertIsInstance(pill, QLabel)
                    assert isinstance(pill, QLabel)
                    act = win._topbar_widget_actions.get(pill)
                    self.assertIsNotNone(act)
                    assert act is not None
                    self.assertTrue(act.isVisible())
                    self.assertTrue(pill.isVisible())
                    self.assertTrue(win.ext_bar.isVisible())

                    # An explicitly hidden topbar widget must still stay hidden on live mount.
                    hidden_lbl = QLabel("HIDDEN_PILL", win)
                    hidden_lbl.hide()
                    win.add_topbar_extension_widget(hidden_lbl)
                    self.app.processEvents()
                    hidden_act = win._topbar_widget_actions[hidden_lbl]
                    self.assertFalse(hidden_act.isVisible())
                    self.assertFalse(hidden_lbl.isVisible())
                finally:
                    dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_plugin_action_analytics_labels_for_catalog_and_local_install_and_update(self) -> None:
        from dataclasses import replace

        from nulz import analytics as dashboard_analytics
        from nulz.plugins.catalog_apply import prepare_local_plugin_package

        starter_dir = Path(__file__).resolve().parents[1] / "nulz" / "plugins" / "starter_template"
        events: list[tuple[str, dict[str, Any]]] = []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win = DashboardMainWindow(make_plan(root / "settings.json"))
            try:
                self.app.processEvents()
                dlg = PluginManagerDialog(
                    win.plugin_host,
                    plugins_dir=win._plugins_dir,
                    plugin_dirs=win._plugin_dirs,
                    disabled_plugins=win.controller.settings.disabled_plugins,
                    enabled_plugins=win.controller.settings.enabled_plugins,
                    on_disabled_changed=win._store_plugin_toggle_state,
                    on_toggle_state_changed=win._store_plugin_toggle_state,
                    on_reload_plugins=win._reload_plugins_live,
                    on_apply_verified_plugin=win.apply_verified_plugin_live,
                    catalog_entries=(),
                    parent=win,
                )
                try:
                    with mock.patch.object(
                        dashboard_analytics,
                        "track",
                        side_effect=lambda n, p=None: events.append((n, dict(p or {}))),
                    ):
                        # 1) Fresh local directory install -> action="install", source="local".
                        ok, _msg = dlg.install_from_path(starter_dir, overwrite=False)
                        self.assertTrue(ok)
                        plugin_evs = [p for n, p in events if n == "plugin_action"]
                        self.assertEqual(len(plugin_evs), 1)
                        self.assertEqual(plugin_evs[0]["action"], "install")
                        self.assertEqual(plugin_evs[0]["source"], "local")
                        self.assertEqual(plugin_evs[0]["outcome"], "ok")

                        # 2) Overwrite local directory install -> action="update", source="local".
                        events.clear()
                        ok2, _msg2 = dlg.install_from_path(starter_dir, overwrite=True)
                        self.assertTrue(ok2)
                        plugin_evs2 = [p for n, p in events if n == "plugin_action"]
                        self.assertEqual(len(plugin_evs2), 1)
                        self.assertEqual(plugin_evs2[0]["action"], "update")
                        self.assertEqual(plugin_evs2[0]["source"], "local")
                        self.assertEqual(plugin_evs2[0]["outcome"], "ok")
                finally:
                    dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

        # 3) Fresh catalog install via on_catalog_download_finished -> install/catalog,
        #    followed by catalog update -> update/catalog.
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win = DashboardMainWindow(make_plan(root / "settings.json"))
            try:
                self.app.processEvents()
                zip_path = root / "starter.zip"
                with zipfile.ZipFile(zip_path, "w") as zf:
                    for item in sorted(starter_dir.rglob("*")):
                        if item.is_file():
                            zf.write(item, item.relative_to(starter_dir))
                local_zip_pkg = prepare_local_plugin_package(
                    zip_path, host_api_version=win.plugin_host.api_version
                )
                catalog_pkg = replace(local_zip_pkg, source_kind="catalog")
                dlg = PluginManagerDialog(
                    win.plugin_host,
                    plugins_dir=win._plugins_dir,
                    plugin_dirs=win._plugin_dirs,
                    disabled_plugins=win.controller.settings.disabled_plugins,
                    enabled_plugins=win.controller.settings.enabled_plugins,
                    on_disabled_changed=win._store_plugin_toggle_state,
                    on_toggle_state_changed=win._store_plugin_toggle_state,
                    on_reload_plugins=win._reload_plugins_live,
                    on_apply_verified_plugin=win.apply_verified_plugin_live,
                    catalog_entries=(),
                    parent=win,
                )
                try:
                    events.clear()
                    with (
                        mock.patch("nulz.qt_ui.dialogs.plugins_dialog.QMessageBox.warning"),
                        mock.patch.object(
                            dashboard_analytics,
                            "track",
                            side_effect=lambda n, p=None: events.append((n, dict(p or {}))),
                        ),
                    ):
                        dlg._op_seq = 1
                        dlg._on_catalog_download_finished(1, catalog_pkg, "")
                        cat_install_evs = [p for n, p in events if n == "plugin_action"]
                        self.assertEqual(len(cat_install_evs), 1)
                        self.assertEqual(cat_install_evs[0]["action"], "install")
                        self.assertEqual(cat_install_evs[0]["source"], "catalog")
                        self.assertEqual(cat_install_evs[0]["outcome"], "ok")

                        events.clear()
                        ok_upd, _res_upd, _err_upd = win.apply_verified_plugin_live(
                            catalog_pkg, overwrite=True, enable_on_fresh=False
                        )
                        self.assertTrue(ok_upd)
                        cat_update_evs = [p for n, p in events if n == "plugin_action"]
                        self.assertEqual(len(cat_update_evs), 1)
                        self.assertEqual(cat_update_evs[0]["action"], "update")
                        self.assertEqual(cat_update_evs[0]["source"], "catalog")
                        self.assertEqual(cat_update_evs[0]["outcome"], "ok")
                finally:
                    dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

        # 4) Catalog install over a broken leftover folder succeeds and emits action="install".
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win = DashboardMainWindow(make_plan(root / "settings.json"))
            try:
                self.app.processEvents()
                zip_path = root / "starter_broken.zip"
                with zipfile.ZipFile(zip_path, "w") as zf:
                    for item in sorted(starter_dir.rglob("*")):
                        if item.is_file():
                            zf.write(item, item.relative_to(starter_dir))
                local_zip_pkg = prepare_local_plugin_package(
                    zip_path, host_api_version=win.plugin_host.api_version
                )
                catalog_pkg = replace(local_zip_pkg, source_kind="catalog")
                broken_dir = win._plugins_dir / catalog_pkg.plugin_id
                broken_dir.mkdir(parents=True, exist_ok=True)
                (broken_dir / "corrupt.txt").write_text("broken", encoding="utf-8")
                dlg = PluginManagerDialog(
                    win.plugin_host,
                    plugins_dir=win._plugins_dir,
                    plugin_dirs=win._plugin_dirs,
                    disabled_plugins=win.controller.settings.disabled_plugins,
                    enabled_plugins=win.controller.settings.enabled_plugins,
                    on_disabled_changed=win._store_plugin_toggle_state,
                    on_toggle_state_changed=win._store_plugin_toggle_state,
                    on_reload_plugins=win._reload_plugins_live,
                    on_apply_verified_plugin=win.apply_verified_plugin_live,
                    catalog_entries=(),
                    parent=win,
                )
                try:
                    events.clear()
                    with (
                        mock.patch("nulz.qt_ui.dialogs.plugins_dialog.QMessageBox.warning"),
                        mock.patch.object(
                            dashboard_analytics,
                            "track",
                            side_effect=lambda n, p=None: events.append((n, dict(p or {}))),
                        ),
                    ):
                        dlg._op_seq = 1
                        dlg._on_catalog_download_finished(1, catalog_pkg, "")
                        broken_evs = [p for n, p in events if n == "plugin_action"]
                        self.assertEqual(len(broken_evs), 1)
                        self.assertEqual(broken_evs[0]["action"], "install")
                        self.assertEqual(broken_evs[0]["source"], "catalog")
                        self.assertEqual(broken_evs[0]["outcome"], "ok")
                finally:
                    dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
