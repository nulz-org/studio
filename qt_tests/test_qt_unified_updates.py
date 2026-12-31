"""Offscreen PySide6 tests for unified app + plugin updates, rollback, and dialog coordination."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import tempfile
import threading
import time
import unittest
import zipfile
from email.message import Message
from pathlib import Path
from typing import Any, Self
from unittest import mock

from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QLabel, QWidget

from nulz import GITHUB_REPO, PRODUCT_SLUG
from nulz.extensions import SettingsSectionSpec
from nulz.plugins.api import PluginManifest
from nulz.plugins.catalog import (
    CatalogEntry,
    PluginCatalogCancelledError,
    PluginInstallMeta,
    PluginReleaseInfo,
    PluginUpdateInfo,
    UpdateStatus,
    VerifiedPluginPackage,
    write_install_meta,
)
from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
from nulz.qt_ui.dialogs.update_dialog import UpdateDialog
from nulz.qt_ui.services import DefaultPluginCatalogService, DefaultUpdateService
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.updater import (
    InstallSafetyState,
    PlatformTarget,
    ReleaseAsset,
    ReleaseInfo,
    SemVer,
    UpdateCheckResult,
    UpdateClient,
    VerifiedDownload,
    check_install_safety,
    check_plugin_install_safety,
)
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class _StubHttpResponse:
    def __init__(self, body: bytes, *, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(body)
        self.status = 200
        self.code = 200
        self.headers = Message()
        for k, v in (headers or {}).items():
            self.headers[k] = v

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def geturl(self) -> str:
        return "https://api.github.com/"

    def close(self) -> None:
        self._buf.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        del args
        self.close()


class _FakeOpener:
    def __init__(self, routes: dict[str, bytes]) -> None:
        self._routes = routes

    def open(self, req: Any, timeout: float = 0.0) -> _StubHttpResponse:
        del timeout
        return _StubHttpResponse(self._routes[str(req.full_url)])


def _write_plugin_zip(
    dest_zip: Path,
    *,
    plugin_id: str = "acme.roll",
    name: str = "Acme Roll",
    version: str = "1.0.0",
    pill_text: str = "v1",
    fail_core: bool = False,
    fail_ui: bool = False,
) -> tuple[bytes, str]:
    core_body = "raise RuntimeError('broken core load')" if fail_core else "pass"
    ui_body = (
        "raise RuntimeError('broken ui mount')"
        if fail_ui
        else (
            "ctx.register_status_pill(StatusPillSpec(\n"
            f"    pill_id='{plugin_id}.pill', label='Roll',\n"
            f"    factory=lambda w: QLabel({pill_text!r}, w),\n"
            "))"
        )
    )
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "plugin.toml",
            f'[plugin]\nid = "{plugin_id}"\nname = "{name}"\nversion = "{version}"\n'
            'api_version = "1.0"\nentrypoint = "mod:create_plugin"\n'
            'capabilities = ["status_pill"]\n',
        )
        zf.writestr(
            "mod.py",
            "from nulz_studio_sdk import PluginManifest, StatusPillSpec\n"
            "class _P:\n"
            f"    manifest = PluginManifest(plugin_id={plugin_id!r}, name={name!r}, "
            f"version={version!r}, capabilities=('status_pill',))\n"
            f"    def register_core(self, ctx): {core_body}\n"
            "    def register_ui(self, ctx):\n"
            "        from PySide6.QtWidgets import QLabel\n"
            f"        {ui_body}\n"
            "def create_plugin(): return _P()\n",
        )
    raw = dest_zip.read_bytes()
    return raw, hashlib.sha256(raw).hexdigest()


def _make_verified_pkg(
    dest_zip: Path,
    *,
    plugin_id: str = "acme.roll",
    name: str = "Acme Roll",
    version: str = "1.0.0",
    tag: str = "v1.0.0",
    pill_text: str = "v1",
    fail_core: bool = False,
    fail_ui: bool = False,
) -> VerifiedPluginPackage:
    _raw, sha = _write_plugin_zip(
        dest_zip,
        plugin_id=plugin_id,
        name=name,
        version=version,
        pill_text=pill_text,
        fail_core=fail_core,
        fail_ui=fail_ui,
    )
    return VerifiedPluginPackage(
        plugin_id=plugin_id,
        version=version,
        package_path=dest_zip,
        sha256=sha,
        manifest=PluginManifest(
            plugin_id=plugin_id,
            name=name,
            version=version,
            capabilities=("status_pill",),
        ),
        meta=PluginInstallMeta(
            plugin_id=plugin_id,
            version=version,
            github_repo="acme-org/acme-roll",
            release_tag=tag,
            asset_name=dest_zip.name,
            sha256=sha,
            source="catalog",
        ),
    )


class QtUnifiedUpdatesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def _wait_until(self, predicate: Any, timeout_s: float = 4.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("timed out waiting for Qt async update operation")

    def test_live_transactional_apply_rollback_disabled_and_fresh_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                self.app.processEvents()

                # 1. Fresh install that fails register_ui rolls back and removes directory.
                bad_fresh = _make_verified_pkg(
                    root / "fresh-bad.zip",
                    plugin_id="acme.fresh_bad",
                    name="Fresh Bad",
                    version="1.0.0",
                    fail_ui=True,
                )
                ok_f, res_f, err_f = win.apply_verified_plugin_live(bad_fresh, overwrite=True)
                self.assertFalse(ok_f)
                self.assertIsNone(res_f)
                self.assertIn("broken ui mount", err_f)
                self.assertFalse((win._plugins_dir / "acme.fresh_bad").exists())
                self.assertIsNone(win.plugin_host.status("acme.fresh_bad"))

                # 2. Fresh install of healthy v1.0.0 commits and mounts pill.
                v1_pkg = _make_verified_pkg(
                    root / "roll-v1.zip",
                    plugin_id="acme.roll",
                    version="1.0.0",
                    tag="v1.0.0",
                    pill_text="roll-v1",
                )
                ok1, res1, err1 = win.apply_verified_plugin_live(v1_pkg, overwrite=True)
                self.assertTrue(ok1, err1)
                self.assertIsNotNone(res1)
                pill = win._mounted_plugin_pills["acme.roll.pill"]
                assert isinstance(pill, QLabel)
                self.assertEqual(pill.text(), "roll-v1")

                # 3. Upgrade to v2.0.0 failing register_core rolls back cleanly to v1.0.0!
                v2_bad_core = _make_verified_pkg(
                    root / "roll-v2-core.zip",
                    plugin_id="acme.roll",
                    version="2.0.0",
                    tag="v2.0.0",
                    fail_core=True,
                )
                ok_c, _, err_c = win.apply_verified_plugin_live(
                    v2_bad_core, overwrite=True, enable_on_fresh=False
                )
                self.assertFalse(ok_c)
                self.assertIn("broken core load", err_c)
                rec_after_core = win.plugin_host.status("acme.roll")
                assert rec_after_core is not None and rec_after_core.manifest is not None
                self.assertEqual(rec_after_core.state, "loaded")
                self.assertEqual(rec_after_core.manifest.version, "1.0.0")
                pill_c = win._mounted_plugin_pills["acme.roll.pill"]
                assert isinstance(pill_c, QLabel)
                self.assertEqual(pill_c.text(), "roll-v1")

                # 4. Upgrade to v2.0.0 failing register_ui rolls back cleanly to v1.0.0!
                v2_bad_ui = _make_verified_pkg(
                    root / "roll-v2-ui.zip",
                    plugin_id="acme.roll",
                    version="2.0.0",
                    tag="v2.0.0",
                    fail_ui=True,
                )
                ok_u, _, err_u = win.apply_verified_plugin_live(
                    v2_bad_ui, overwrite=True, enable_on_fresh=False
                )
                self.assertFalse(ok_u)
                self.assertIn("broken ui mount", err_u)
                rec_after_ui = win.plugin_host.status("acme.roll")
                assert rec_after_ui is not None and rec_after_ui.manifest is not None
                self.assertEqual(rec_after_ui.state, "loaded")
                self.assertEqual(rec_after_ui.manifest.version, "1.0.0")
                self.assertEqual(rec_after_ui.ui_error, "")
                pill_u = win._mounted_plugin_pills["acme.roll.pill"]
                assert isinstance(pill_u, QLabel)
                self.assertEqual(pill_u.text(), "roll-v1")

                # 5. Updating a disabled external plugin keeps it disabled after swap!
                win._store_plugin_toggle_state(("acme.roll",), ())
                win.plugin_host.unload_plugin("acme.roll")
                win._reload_plugins_live(("acme.roll",), ())
                rec_dis = win.plugin_host.status("acme.roll")
                assert rec_dis is not None
                self.assertEqual(rec_dis.state, "disabled")

                v2_ok = _make_verified_pkg(
                    root / "roll-v2-ok.zip",
                    plugin_id="acme.roll",
                    version="2.0.0",
                    tag="v2.0.0",
                    pill_text="roll-v2",
                )
                ok_d, res_d, err_d = win.apply_verified_plugin_live(
                    v2_ok, overwrite=True, enable_on_fresh=False
                )
                self.assertTrue(ok_d, err_d)
                assert res_d is not None
                self.assertEqual(res_d.version, "2.0.0")
                rec_still_dis = win.plugin_host.status("acme.roll")
                assert rec_still_dis is not None and rec_still_dis.manifest is not None
                self.assertEqual(rec_still_dis.state, "disabled")
                self.assertEqual(rec_still_dis.manifest.version, "2.0.0")

                # 6. confirm_close_for_update refuses quit while _plugin_apply_in_flight is True.
                win._plugin_apply_in_flight = True
                self.assertFalse(win.confirm_close_for_update())
                win._plugin_apply_in_flight = False
                self.assertTrue(win.confirm_close_for_update())
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_unified_background_check_etag_clear_safety_and_update_dialog_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            plugins_dir = root / "plugins"
            ext_dir = plugins_dir / "acme.roll"
            ext_dir.mkdir(parents=True)
            v1_zip = root / "v1.zip"
            _v1_bytes, v1_sha = _write_plugin_zip(v1_zip, version="1.0.0", pill_text="roll-v1")
            with zipfile.ZipFile(v1_zip, "r") as zf:
                zf.extractall(ext_dir)
            write_install_meta(
                ext_dir,
                PluginInstallMeta(
                    plugin_id="acme.roll",
                    version="1.0.0",
                    github_repo="acme-org/acme-roll",
                    release_tag="build-1",
                    asset_name="acme-roll-1.0.0.zip",
                    sha256=v1_sha,
                    source="catalog",
                ),
            )

            v2_zip = root / "v2.zip"
            v2_bytes, v2_sha = _write_plugin_zip(v2_zip, version="1.0.0", pill_text="roll-b2")
            cat_entry = CatalogEntry(
                plugin_id="acme.roll",
                name="Acme Roll",
                github_repo="acme-org/acme-roll",
                asset_prefix="acme-roll-",
            )
            plugin_api = "https://api.github.com/repos/acme-org/acme-roll/releases?per_page=30"
            plugin_dl = "https://github-releases.githubusercontent.com/acme-org/acme-roll/build-2/acme-roll-1.0.0.zip"
            plugin_sums = (
                "https://github.com/acme-org/acme-roll/releases/download/build-2/SHA256SUMS.txt"
            )
            plugin_rel_json = json.dumps(
                [
                    {
                        "tag_name": "build-2",
                        "name": "Build 2",
                        "body": "## Highlights\n- Rolling fix 2",
                        "html_url": "https://github.com/acme-org/acme-roll/releases/tag/build-2",
                        "draft": False,
                        "prerelease": False,
                        "published_at": "2026-12-02T00:00:00Z",
                        "assets": [
                            {
                                "name": "acme-roll-1.0.0.zip",
                                "browser_download_url": plugin_dl,
                                "size": len(v2_bytes),
                                "digest": f"sha256:{v2_sha}",
                            },
                            {
                                "name": "SHA256SUMS.txt",
                                "browser_download_url": plugin_sums,
                                "size": 90,
                            },
                        ],
                    }
                ]
            ).encode()
            plugin_routes = {
                plugin_api: plugin_rel_json,
                plugin_dl: v2_bytes,
                plugin_sums: f"{v2_sha}  acme-roll-1.0.0.zip\n".encode(),
            }

            app_api = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=50"
            app_asset = f"{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe"
            app_routes = {
                app_api: json.dumps(
                    [
                        {
                            "tag_name": "v15.0.0",
                            "name": "v15.0.0",
                            "body": "## Highlights\n- Unified updates",
                            "html_url": f"https://github.com/{GITHUB_REPO}/releases/tag/v15.0.0",
                            "draft": False,
                            "prerelease": False,
                            "published_at": "2026-12-03T00:00:00Z",
                            "assets": [
                                {
                                    "name": app_asset,
                                    "browser_download_url": f"https://github.com/{GITHUB_REPO}/releases/download/v15.0.0/{app_asset}",
                                    "size": 100,
                                },
                                {
                                    "name": "SHA256SUMS.txt",
                                    "browser_download_url": f"https://github.com/{GITHUB_REPO}/releases/download/v15.0.0/SHA256SUMS.txt",
                                    "size": 90,
                                },
                            ],
                        }
                    ]
                ).encode()
            }

            win_target = PlatformTarget("windows", "x64", True, "Windows (x64)")

            class _MockUpdateSvc(DefaultUpdateService):
                def create_client(self) -> UpdateClient:
                    return UpdateClient(
                        repo=GITHUB_REPO,
                        current_version="14.0.0",
                        platform_target=win_target,
                        is_packaged=True,
                        opener_factory=lambda _fn: _FakeOpener(app_routes),
                    )

            win = DashboardMainWindow(make_plan(settings_path))
            try:
                self.app.processEvents()
                win.controller.store_settings(update_channel="stable")
                # ETag cache is cleared on configure_services / override_services.
                win._release_etag_cache.put("https://api.github.com/test", etag='"x"', body=b"[]")
                self.assertIsNotNone(win._release_etag_cache.get("https://api.github.com/test"))
                win.configure_services(
                    win.base_services.with_overrides(
                        updates=_MockUpdateSvc(),
                        plugin_catalog=DefaultPluginCatalogService(
                            catalog_entries=(cat_entry,),
                            urlopen_fn=lambda req, timeout=0.0: _StubHttpResponse(
                                plugin_routes[str(req.full_url)]
                            ),
                        ),
                    )
                )
                self.assertIsNone(win._release_etag_cache.get("https://api.github.com/test"))

                # Background check is suppressed while _plugin_apply_in_flight is True.
                win._plugin_apply_in_flight = True
                self.assertFalse(win._maybe_start_background_update_check(qpa_platform="cocoa"))
                win._plugin_apply_in_flight = False

                # Coordinated background check finds both app + plugin updates and updates menu.
                self.assertTrue(win._maybe_start_background_update_check(qpa_platform="cocoa"))
                self._wait_until(
                    lambda: (
                        (not win._bg_update_in_flight)
                        and win._available_update is not None
                        and "acme.roll" in win._available_plugin_updates
                    )
                )
                self.assertIn("acme.roll", win._available_plugin_updates)
                self.assertEqual(
                    win._available_plugin_updates["acme.roll"].status, "update_available"
                )
                self.assertIn("Updates Available", win._menu_actions["app.check_updates"].text())
                self.assertEqual(
                    win._notified_update_key,
                    ("stable", "15.0.0", (("acme.roll", "1.0.0", "build-2", v2_sha),)),
                )

                # Safety state: live_tuning_armed and plugin_settings_dialog_open gate plugin apply
                # without blocking app install for SettingsDialog; offline ROM does NOT block.
                self.assertEqual(check_plugin_install_safety(win.install_safety_state()), ())
                sdlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    plugin_sections=(
                        SettingsSectionSpec(
                            section_id="acme.sec",
                            title="Acme",
                            factory=QWidget,
                        ),
                    ),
                    parent=win,
                )
                try:
                    sdlg.show()
                    self.app.processEvents()
                    safety = win.install_safety_state()
                    self.assertTrue(safety.plugin_settings_dialog_open)
                    self.assertEqual(check_install_safety(safety), ())
                    self.assertTrue(len(check_plugin_install_safety(safety)) >= 1)
                finally:
                    sdlg.close()
                    sdlg.deleteLater()
                    self.app.processEvents()

                self.assertTrue(
                    len(check_plugin_install_safety(InstallSafetyState(live_tuning_armed=True)))
                    >= 1
                )

                # Unified UpdateDialog renders plugin updates, changelog, skip, and Update Plugin!
                dlg = UpdateDialog(
                    auto_check_updates=True,
                    update_channel="stable",
                    initial_result=win._available_update,
                    auto_start_check=False,
                    client=win.services.updates.create_client(),
                    safety_provider=win.install_safety_state,
                    etag_cache=win._release_etag_cache,
                    plugins_dir=plugins_dir,
                    catalog_entries=(cat_entry,),
                    plugin_urlopen_fn=win.services.plugin_catalog.urlopen_fn,
                    initial_plugin_updates=win._available_plugin_updates,
                    skipped_plugin_releases=win.controller.settings.skipped_plugin_releases,
                    on_save_skipped_plugin_releases=win._save_skipped_plugin_releases,
                    on_apply_verified_plugin=win._apply_plugin_update_from_dialog,
                    on_plugin_updates_changed=win._sync_plugin_updates_from_dialog,
                    parent=win,
                )
                try:
                    self.assertFalse(dlg.updates_section.isHidden())
                    # Unified table shows App row first + installed plugin row.
                    self.assertEqual(dlg.updates_table.rowCount(), 2)
                    self.assertFalse(dlg.update_all_btn.isHidden())
                    self.assertEqual(dlg.update_all_btn.text(), "Update All (2)")
                    self.assertIn("Unified updates", dlg.notes_browser.toPlainText())

                    # Selecting plugin row switches the Release Notes pane and contextual controls.
                    dlg.updates_table.selectRow(1)
                    self.app.processEvents()
                    self.assertIn("Rolling fix 2", dlg.notes_browser.toPlainText())
                    self.assertEqual(dlg.action_btn.text(), "Update Plugin")
                    self.assertTrue(dlg.action_btn.isEnabled())
                    self.assertTrue(dlg.skip_btn.isEnabled())

                    # Skip persists composite key including release_tag and sha256 digest prefix,
                    # and hides Update All when only 1 active update (App) remains.
                    dlg.skip_btn.click()
                    self.app.processEvents()
                    self.assertEqual(
                        win.controller.settings.skipped_plugin_releases.get("acme.roll"),
                        f"1.0.0@build-2#{v2_sha[:12]}",
                    )
                    self.assertTrue(dlg.update_all_btn.isHidden())

                    # Update Plugin still works on demand and live-reloads to build-2!
                    dlg.action_btn.click()
                    self._wait_until(
                        lambda: (
                            (not dlg._plugin_downloading)
                            and (not dlg._plugin_applying)
                            and dlg.plugin_updates["acme.roll"].status == "up_to_date"
                        )
                    )
                    pill = win._mounted_plugin_pills["acme.roll.pill"]
                    assert isinstance(pill, QLabel)
                    self.assertEqual(pill.text(), "roll-b2")
                finally:
                    dlg.reject()
                    dlg.deleteLater()

                # Update All chains pending plugin updates first, then starts the app download!
                win._available_plugin_updates["acme.roll"] = dataclasses.replace(
                    win._available_plugin_updates["acme.roll"],
                    status="update_available",
                    skipped=False,
                    installed_version="1.0.0",
                    installed_tag="build-1",
                    release=PluginReleaseInfo(
                        plugin_id="acme.roll",
                        github_repo="acme-org/acme-roll",
                        tag_name="build-2",
                        version="1.0.0",
                        asset_name="acme-roll-1.0.0.zip",
                        asset_url=plugin_dl,
                        asset_size=len(v2_bytes),
                        checksums_name="SHA256SUMS.txt",
                        checksums_url=plugin_sums,
                        asset_api_digest=f"sha256:{v2_sha}",
                    ),
                )
                dlg_all = UpdateDialog(
                    auto_check_updates=True,
                    update_channel="stable",
                    initial_result=win._available_update,
                    auto_start_check=False,
                    client=win.services.updates.create_client(),
                    safety_provider=win.install_safety_state,
                    etag_cache=win._release_etag_cache,
                    plugins_dir=plugins_dir,
                    catalog_entries=(cat_entry,),
                    plugin_urlopen_fn=win.services.plugin_catalog.urlopen_fn,
                    initial_plugin_updates=win._available_plugin_updates,
                    on_apply_verified_plugin=win._apply_plugin_update_from_dialog,
                    parent=win,
                )
                try:
                    self.assertEqual(dlg_all.update_all_btn.text(), "Update All (2)")
                    app_dl_started: list[bool] = []
                    with mock.patch.object(
                        dlg_all,
                        "start_download",
                        side_effect=lambda *, auto_install=True: app_dl_started.append(
                            auto_install
                        ),
                    ):
                        dlg_all.update_all_btn.click()
                        self._wait_until(lambda: bool(app_dl_started))
                    self.assertEqual(app_dl_started, [True])
                    self.assertEqual(dlg_all.plugin_updates["acme.roll"].status, "up_to_date")
                finally:
                    dlg_all.reject()
                    dlg_all.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_plugins_dialog_cached_updates_remote_refresh_cancel_and_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                self.app.processEvents()
                remote_entry = CatalogEntry(
                    plugin_id="acme.remote_demo",
                    name="Acme Remote Demo",
                    github_repo="acme-org/acme-remote-demo",
                    asset_prefix="acme-remote-",
                )
                cached_info = PluginUpdateInfo(
                    plugin_id="acme.cached",
                    installed_version="1.0.0",
                    latest_version="1.2.0",
                    status="update_available",
                    github_repo="acme-org/acme-cached",
                    release=PluginReleaseInfo(
                        plugin_id="acme.cached",
                        github_repo="acme-org/acme-cached",
                        tag_name="v1.2.0",
                        version="1.2.0",
                        asset_name="acme-cached-1.2.0.zip",
                        asset_url=(
                            "https://github.com/acme-org/acme-cached/"
                            "releases/download/v1.2.0/acme-cached-1.2.0.zip"
                        ),
                        asset_size=128,
                        checksums_name="SHA256SUMS.txt",
                        checksums_url=(
                            "https://github.com/acme-org/acme-cached/"
                            "releases/download/v1.2.0/SHA256SUMS.txt"
                        ),
                    ),
                )
                handoff_called: list[bool] = []
                dlg = PluginManagerDialog(
                    win.plugin_host,
                    plugins_dir=win._plugins_dir,
                    plugin_dirs=win._plugin_dirs,
                    initial_update_info={"acme.cached": cached_info},
                    on_refresh_catalog=lambda _ev: (remote_entry,),
                    on_open_software_updates=lambda: handoff_called.append(True),
                    catalog_entries=(),
                    parent=win,
                )
                try:
                    # Non-blocking remote catalog refresh populates Catalog tab asynchronously!
                    self._wait_until(lambda: dlg.catalog_table.rowCount() == 1)
                    cat_item = dlg.catalog_table.item(0, 1)
                    assert cat_item is not None
                    self.assertEqual(cat_item.text(), "acme.remote_demo")
                    # Cached window update state enables Update All immediately without re-querying.
                    self.assertTrue(dlg.update_all_btn.isEnabled())

                    # Cancellation during catalog download honors cancel_event cleanly.
                    started = threading.Event()

                    def _blocking_download(*_a: Any, **kw: Any) -> VerifiedPluginPackage:
                        ev = kw["cancel_event"]
                        started.set()
                        ev.wait(timeout=2.0)
                        raise PluginCatalogCancelledError("cancelled")

                    with mock.patch(
                        "nulz.qt_ui.dialogs.plugins_dialog.download_and_verify_plugin",
                        side_effect=_blocking_download,
                    ):
                        self.assertTrue(dlg.start_catalog_install(remote_entry))
                        self.assertTrue(started.wait(timeout=2.0))
                        dlg.cancel_active_operation()
                        self._wait_until(lambda: not dlg._busy)
                    self.assertIn("cancelled", dlg.status_label.text().lower())

                    # Software Updates hand-off closes dialog and invokes callback.
                    dlg.open_updates_btn.click()
                    self.assertEqual(handoff_called, [True])
                finally:
                    dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_plugin_cache_channel_reset_auto_check_toast_update_and_deferred_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                self.app.processEvents()

                def _make_info(
                    pid: str, *, status: UpdateStatus = "update_available", tag: str = "v2.0.0"
                ) -> PluginUpdateInfo:
                    rel = (
                        PluginReleaseInfo(
                            plugin_id=pid,
                            github_repo=f"acme-org/{pid}",
                            tag_name=tag,
                            version="2.0.0",
                            asset_name=f"{pid}-2.0.0.zip",
                            asset_url=(
                                f"https://github.com/acme-org/{pid}/"
                                f"releases/download/{tag}/{pid}-2.0.0.zip"
                            ),
                            asset_size=64,
                            checksums_name="SHA256SUMS.txt",
                            checksums_url=(
                                f"https://github.com/acme-org/{pid}/"
                                f"releases/download/{tag}/SHA256SUMS.txt"
                            ),
                        )
                        if status == "update_available"
                        else None
                    )
                    return PluginUpdateInfo(
                        plugin_id=pid,
                        installed_version="1.0.0",
                        latest_version="2.0.0" if rel else "1.0.0",
                        status=status,
                        release=rel,
                        github_repo=f"acme-org/{pid}",
                        display_name=pid,
                    )

                # Up-to-date cached plugins MUST NOT suppress auto_start_check on Check for Updates.
                win._available_plugin_updates = {
                    "acme.ok": _make_info("acme.ok", status="up_to_date")
                }
                win._plugin_updates_channel = "stable"
                captured_auto: list[bool] = []

                def _capture_dlg(*_a: Any, **kw: Any) -> Any:
                    captured_auto.append(bool(kw.get("auto_start_check")))
                    fake = mock.MagicMock()
                    fake.preferences_modified = False
                    fake.quit_requested = False
                    fake.current_result = None
                    fake.plugin_updates = {}
                    return fake

                with mock.patch("nulz.qt_ui._shell_updates.UpdateDialog", side_effect=_capture_dlg):
                    win.open_update_dialog(auto_check=None)
                    win._active_update_dialog = None
                self.assertEqual(captured_auto, [True])

                # Switching update channel clears cached plugin updates and channel tag.
                win._available_plugin_updates = {
                    "acme.pre": _make_info("acme.pre", tag="v2.0.0-rc.1")
                }
                win._plugin_updates_channel = "prerelease"
                win._save_update_preferences(True, "stable", "")
                self.assertEqual(win._available_plugin_updates, {})
                self.assertEqual(win._plugin_updates_channel, "")

                # Persistent toast text updates on partial plugin skip without re-notifying desktop.
                win._available_plugin_updates = {
                    "acme.a": _make_info("acme.a"),
                    "acme.b": _make_info("acme.b"),
                }
                win._plugin_updates_channel = "stable"
                with mock.patch.object(win.notifier, "notify") as mock_notify:
                    win._maybe_push_unified_update_notification()
                    self.assertTrue(win.toasts.has_toast("app.update"))
                    self.assertEqual(mock_notify.call_count, 1)
                    self.assertIn("2 plugin updates", win.toasts._entries[-1][1].text())

                    win._save_skipped_plugin_releases({"acme.a": "2.0.0@v2.0.0"})
                    self.assertTrue(win.toasts.has_toast("app.update"))
                    self.assertEqual(mock_notify.call_count, 1)
                    self.assertIn("acme.b", win.toasts._entries[-1][1].text())

                # override_services() clears plugin update cache alongside ETag cache.
                undo = win.override_services(updates=DefaultUpdateService())
                try:
                    self.assertEqual(win._available_plugin_updates, {})
                    self.assertEqual(win._plugin_updates_channel, "")
                finally:
                    undo()

                # UpdateDialog neutral status (not "Application is up to date") + start_check clears
                # deferred verified plugin packages.
                dummy_zip = root / "dummy.zip"
                pkg = _make_verified_pkg(dummy_zip, plugin_id="acme.a", version="2.0.0")
                dlg = UpdateDialog(
                    auto_check_updates=True,
                    update_channel="stable",
                    initial_result=None,
                    auto_start_check=False,
                    initial_plugin_updates={"acme.a": _make_info("acme.a")},
                    parent=win,
                )
                try:
                    self.assertNotIn("Application is up to date", dlg.status_label.text())
                    self.assertIn("plugin update available", dlg.status_label.text().lower())
                    dlg._verified_plugin_packages["acme.a"] = pkg
                    with mock.patch("nulz.qt_ui.dialogs.update_dialog.threading.Thread"):
                        dlg.start_check()
                    self.assertEqual(dlg._verified_plugin_packages, {})
                finally:
                    dlg._checking = False
                    dlg.reject()
                    dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_overwrite_false_preserves_loaded_plugin_and_reload_exception_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                self.app.processEvents()
                v1_pkg = _make_verified_pkg(
                    root / "v1.zip", plugin_id="acme.guard", version="1.0.0", pill_text="g-v1"
                )
                ok1, _res1, err1 = win.apply_verified_plugin_live(v1_pkg, overwrite=True)
                self.assertTrue(ok1, err1)
                loaded_before = win.plugin_host.get_plugin("acme.guard")
                self.assertIsNotNone(loaded_before)

                # overwrite=False rejects BEFORE unloading or reloading the active plugin.
                v2_pkg = _make_verified_pkg(
                    root / "v2.zip", plugin_id="acme.guard", version="2.0.0", pill_text="g-v2"
                )
                with mock.patch.object(
                    win.plugin_host, "unload_plugin", wraps=win.plugin_host.unload_plugin
                ) as spy_unload:
                    ok_no, _res_no, err_no = win.apply_verified_plugin_live(v2_pkg, overwrite=False)
                self.assertFalse(ok_no)
                self.assertIn("already installed", err_no)
                self.assertEqual(spy_unload.call_count, 0)
                self.assertIs(win.plugin_host.get_plugin("acme.guard"), loaded_before)

                # Exception raised inside _reload_plugins_live rolls back files and restores v1!
                orig_reload = win._reload_plugins_live
                calls = {"n": 0}

                def _flaky_reload(*args: Any, **kwargs: Any) -> None:
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise RuntimeError("boom in UI mount hook")
                    orig_reload(*args, **kwargs)

                with mock.patch.object(win, "_reload_plugins_live", side_effect=_flaky_reload):
                    ok_rb, _res_rb, err_rb = win.apply_verified_plugin_live(v2_pkg, overwrite=True)
                self.assertFalse(ok_rb)
                self.assertIn("boom in UI mount hook", err_rb)
                rec_after = win.plugin_host.status("acme.guard")
                self.assertIsNotNone(rec_after)
                assert rec_after is not None and rec_after.manifest is not None
                self.assertEqual(rec_after.manifest.version, "1.0.0")

                # UpdateDialog handles an unexpected apply exception without sticking in busy state.
                dlg = UpdateDialog(
                    auto_check_updates=True,
                    update_channel="stable",
                    initial_result=None,
                    auto_start_check=False,
                    on_apply_verified_plugin=mock.MagicMock(
                        side_effect=RuntimeError("apply exploded")
                    ),
                    parent=win,
                )
                try:
                    dlg._op_seq = 1
                    dlg._plugin_downloading = True
                    dlg._on_plugin_download_finished(1, "acme.guard", v2_pkg)
                    self.assertFalse(dlg._plugin_downloading)
                    self.assertFalse(dlg._plugin_applying)
                    self.assertIn("apply exploded", dlg.progress_detail.text())
                    dlg.reject()
                    self.assertTrue(dlg._closed)
                finally:
                    dlg.deleteLater()

                # PluginManagerDialog also resets _busy if apply raises unexpectedly.
                pm_dlg = PluginManagerDialog(
                    win.plugin_host,
                    plugins_dir=win._plugins_dir,
                    plugin_dirs=win._plugin_dirs,
                    on_apply_verified_plugin=mock.MagicMock(
                        side_effect=RuntimeError("catalog apply exploded")
                    ),
                    catalog_entries=(),
                    parent=win,
                )
                try:
                    pm_dlg._op_seq = 1
                    pm_dlg._set_busy(busy=True)
                    with mock.patch("nulz.qt_ui.dialogs.plugins_dialog.QMessageBox.warning"):
                        pm_dlg._on_catalog_download_finished(1, v2_pkg, "")
                    self.assertFalse(pm_dlg._busy)
                    self.assertIn("catalog apply exploded", pm_dlg.status_label.text())

                    pm_dlg._op_seq = 2
                    pm_dlg._set_busy(busy=True)
                    pm_dlg._update_queue = []
                    pm_dlg._update_results = []
                    pm_dlg._update_errors = []
                    with mock.patch("nulz.qt_ui.dialogs.plugins_dialog.QMessageBox.warning"):
                        pm_dlg._on_plugin_update_downloaded(2, "acme.guard", v2_pkg, "")
                    self.assertFalse(pm_dlg._busy)
                    self.assertIn("catalog apply exploded", pm_dlg.status_label.text())
                finally:
                    pm_dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_foreign_channel_isolation_deferred_update_all_cancel_race_and_skip_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                self.app.processEvents()
                win.controller.store_settings(update_channel="stable")
                win_target = PlatformTarget("windows", "x64", True, "Windows (x64)")
                app_rel = ReleaseInfo(
                    tag_name="v15.0.0",
                    version="15.0.0",
                    semver=SemVer(15, 0, 0),
                    name="v15.0.0",
                    body="## Highlights\n- New app",
                    html_url=f"https://github.com/{GITHUB_REPO}/releases/tag/v15.0.0",
                    prerelease=False,
                    published_at="2026-12-03T00:00:00Z",
                    platform_asset=ReleaseAsset(
                        name=f"{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe",
                        download_url=f"https://github.com/{GITHUB_REPO}/releases/download/v15.0.0/setup.exe",
                        size=1024,
                    ),
                    checksums_asset=ReleaseAsset(
                        name="SHA256SUMS.txt",
                        download_url=f"https://github.com/{GITHUB_REPO}/releases/download/v15.0.0/SHA256SUMS.txt",
                        size=128,
                    ),
                )
                app_res = UpdateCheckResult(
                    current_version="14.0.0",
                    channel="stable",
                    repo=GITHUB_REPO,
                    platform_target=win_target,
                    is_packaged=True,
                    latest=app_rel,
                    update_available=True,
                    skipped=False,
                )

                def _plugin_info(
                    pid: str,
                    *,
                    ver: str = "2.0.0",
                    tag: str = "v2.0.0",
                    status: UpdateStatus = "update_available",
                ) -> PluginUpdateInfo:
                    rel = (
                        PluginReleaseInfo(
                            plugin_id=pid,
                            github_repo=f"acme-org/{pid}",
                            tag_name=tag,
                            version=ver,
                            asset_name=f"{pid}-{ver}.zip",
                            asset_url=(
                                f"https://github.com/acme-org/{pid}/"
                                f"releases/download/{tag}/{pid}-{ver}.zip"
                            ),
                            asset_size=64,
                            checksums_name="SHA256SUMS.txt",
                            checksums_url=(
                                f"https://github.com/acme-org/{pid}/"
                                f"releases/download/{tag}/SHA256SUMS.txt"
                            ),
                        )
                        if status == "update_available"
                        else None
                    )
                    return PluginUpdateInfo(
                        plugin_id=pid,
                        installed_version="1.0.0",
                        latest_version=ver if rel else "1.0.0",
                        status=status,
                        release=rel,
                        github_repo=f"acme-org/{pid}",
                        display_name=pid,
                    )

                # 1. Foreign-channel plugin results (e.g. unsaved prerelease from SettingsDialog)
                #    MUST NOT poison DashboardMainWindow's stable plugin cache!
                stable_info = _plugin_info("acme.stable", ver="2.0.0", tag="v2.0.0")
                pre_info = _plugin_info("acme.pre", ver="3.0.0-rc.1", tag="v3.0.0-rc.1")
                win._available_plugin_updates = {"acme.stable": stable_info}
                win._plugin_updates_channel = "stable"

                dlg_pre = UpdateDialog(
                    auto_check_updates=True,
                    update_channel="prerelease",
                    initial_result=None,
                    auto_start_check=False,
                    on_plugin_updates_changed=win._sync_plugin_updates_from_dialog,
                    parent=win,
                )
                try:
                    dlg_pre._op_seq = 1
                    dlg_pre._on_plugin_check_finished(1, "prerelease", [pre_info], "")
                    self.assertEqual(dlg_pre.plugin_updates_channel, "prerelease")
                    self.assertIn("acme.stable", win._available_plugin_updates)
                    self.assertNotIn("acme.pre", win._available_plugin_updates)
                    self.assertEqual(win._plugin_updates_channel, "stable")

                    win._sync_available_update_after_dialog(
                        None,
                        dlg_pre.plugin_updates,
                        plugin_updates_channel=dlg_pre.plugin_updates_channel,
                    )
                    self.assertIn("acme.stable", win._available_plugin_updates)
                    self.assertNotIn("acme.pre", win._available_plugin_updates)

                    # Switching channel inside UpdateDialog clears stale plugin updates immediately.
                    with mock.patch.object(dlg_pre, "start_check"):
                        idx_stable = dlg_pre.channel_combo.findData("stable")
                        dlg_pre.channel_combo.setCurrentIndex(idx_stable)
                    self.assertEqual(dlg_pre.plugin_updates, {})
                    self.assertEqual(dlg_pre.plugin_updates_channel, "")
                finally:
                    dlg_pre.reject()
                    dlg_pre.deleteLater()

                # 2. Update All stops before app download/restart when plugin apply is deferred
                #    (e.g. SettingsDialog open with plugin sections).
                v2_pkg = _make_verified_pkg(
                    root / "deferred.zip", plugin_id="acme.stable", version="2.0.0", tag="v2.0.0"
                )
                dlg_def = UpdateDialog(
                    auto_check_updates=True,
                    update_channel="stable",
                    initial_result=app_res,
                    auto_start_check=False,
                    safety_provider=lambda: InstallSafetyState(plugin_settings_dialog_open=True),
                    plugins_dir=win._plugins_dir,
                    initial_plugin_updates={"acme.stable": stable_info},
                    parent=win,
                )
                try:
                    dlg_def._verified_plugin_packages["acme.stable"] = v2_pkg
                    app_dl_calls: list[bool] = []
                    with mock.patch.object(
                        dlg_def,
                        "start_download",
                        side_effect=lambda *, auto_install=True: app_dl_calls.append(auto_install),
                    ):
                        # Deferred + blocked plugin disables Update All and never chains into app.
                        dlg_def._sync_ui_state()
                        self.assertFalse(dlg_def.update_all_btn.isEnabled())
                        dlg_def.start_plugin_updates(["acme.stable"], continue_with_app=True)
                    self.assertEqual(app_dl_calls, [])
                    self.assertIn("Ready to apply", dlg_def.progress_detail.text())

                    # 3. Skipping a deferred plugin clears _verified_plugin_packages, updates row
                    #    to "Skipped", and hides plugin safety banner.
                    dlg_def._result = dataclasses.replace(app_res, update_available=False)
                    dlg_def.updates_table.selectRow(1)
                    self.app.processEvents()
                    self.assertFalse(dlg_def.safety_banner.isHidden())
                    self.assertEqual(dlg_def.action_btn.text(), "Apply Plugin Update")
                    dlg_def.skip_btn.click()
                    self.app.processEvents()
                    self.assertNotIn("acme.stable", dlg_def._verified_plugin_packages)
                    status_item = dlg_def.updates_table.item(1, 4)
                    assert status_item is not None
                    self.assertEqual(status_item.text(), "Skipped")
                    self.assertEqual(dlg_def.action_btn.text(), "Update Plugin")
                    self.assertTrue(dlg_def.safety_banner.isHidden())
                finally:
                    dlg_def.reject()
                    dlg_def.deleteLater()

                # 4. Summary accuracy: skipped app still shows pending plugins; unchecked app with
                #    up-to-date plugins does not claim "Everything is up to date".
                dlg_sum = UpdateDialog(
                    auto_check_updates=True,
                    update_channel="stable",
                    initial_result=dataclasses.replace(app_res, skipped=True),
                    auto_start_check=False,
                    initial_plugin_updates={"acme.stable": stable_info},
                    parent=win,
                )
                try:
                    self.assertIn("1 plugin update available", dlg_sum.status_label.text())
                    self.assertIn("skipped", dlg_sum.status_label.text().lower())
                finally:
                    dlg_sum.reject()
                    dlg_sum.deleteLater()

                dlg_unchecked = UpdateDialog(
                    auto_check_updates=True,
                    update_channel="stable",
                    initial_result=None,
                    auto_start_check=False,
                    initial_plugin_updates={
                        "acme.ok": _plugin_info("acme.ok", status="up_to_date")
                    },
                    parent=win,
                )
                try:
                    self.assertNotIn("Everything is up to date", dlg_unchecked.status_label.text())
                    self.assertIn("Check Again", dlg_unchecked.status_label.text())
                finally:
                    dlg_unchecked.reject()
                    dlg_unchecked.deleteLater()

                # 5. Queued finished signals arriving after cancel_active_operation() do NOT apply
                #    plugins or store verified app downloads.
                apply_spy = mock.MagicMock()
                dlg_cancel = UpdateDialog(
                    auto_check_updates=True,
                    update_channel="stable",
                    initial_result=app_res,
                    auto_start_check=False,
                    on_apply_verified_plugin=apply_spy,
                    parent=win,
                )
                try:
                    dlg_cancel._op_seq = 10
                    dlg_cancel._plugin_downloading = True
                    dlg_cancel.cancel_active_operation()
                    dlg_cancel._on_plugin_download_finished(10, "acme.stable", v2_pkg)
                    self.assertEqual(apply_spy.call_count, 0)
                    self.assertFalse(dlg_cancel._plugin_downloading)

                    dlg_cancel._op_seq = 11
                    dlg_cancel._downloading = True
                    dlg_cancel._cancel_event = threading.Event()
                    dlg_cancel.cancel_active_operation()
                    assert app_rel.platform_asset is not None
                    fake_verified_app = VerifiedDownload(
                        release=app_rel,
                        asset=app_rel.platform_asset,
                        path=root / "setup.exe",
                        sha256="a" * 64,
                        size=1024,
                    )
                    dlg_cancel._on_download_finished(11, fake_verified_app)
                    self.assertIsNone(dlg_cancel.verified_download)
                    self.assertFalse(dlg_cancel._downloading)
                finally:
                    dlg_cancel.reject()
                    dlg_cancel.deleteLater()

                pm_cancel = PluginManagerDialog(
                    win.plugin_host,
                    plugins_dir=win._plugins_dir,
                    plugin_dirs=win._plugin_dirs,
                    on_apply_verified_plugin=apply_spy,
                    catalog_entries=(),
                    parent=win,
                )
                try:
                    pm_cancel._op_seq = 1
                    pm_cancel._set_busy(busy=True)
                    pm_cancel.cancel_active_operation()
                    pm_cancel._on_catalog_download_finished(1, v2_pkg, "")
                    self.assertEqual(apply_spy.call_count, 0)
                    self.assertFalse(pm_cancel._busy)

                    pm_cancel._op_seq = 2
                    pm_cancel._cancel_event = threading.Event()
                    pm_cancel._set_busy(busy=True)
                    pm_cancel.cancel_active_operation()
                    pm_cancel._on_plugin_update_downloaded(2, "acme.stable", v2_pkg, "")
                    self.assertEqual(apply_spy.call_count, 0)
                    self.assertFalse(pm_cancel._busy)
                finally:
                    pm_cancel.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_background_invalidation_and_failed_apply_cache_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            win_target = PlatformTarget("windows", "x64", True, "Windows (x64)")
            app_rel = ReleaseInfo(
                tag_name="v20.0.0",
                version="20.0.0",
                semver=SemVer(20, 0, 0),
                name="v20.0.0",
                body="New app",
                html_url=f"https://github.com/{GITHUB_REPO}/releases/tag/v20.0.0",
                prerelease=False,
                published_at="2026-12-05T00:00:00Z",
                platform_asset=ReleaseAsset(
                    name=f"{PRODUCT_SLUG}-v20.0.0-windows-x64-setup.exe",
                    download_url=(
                        f"https://github.com/{GITHUB_REPO}/releases/download/v20.0.0/setup.exe"
                    ),
                    size=1024,
                ),
                checksums_asset=ReleaseAsset(
                    name="SHA256SUMS.txt",
                    download_url=(
                        f"https://github.com/{GITHUB_REPO}/releases/download/v20.0.0/SHA256SUMS.txt"
                    ),
                    size=128,
                ),
            )
            stale_app_res = UpdateCheckResult(
                current_version="14.0.0",
                channel="stable",
                repo=GITHUB_REPO,
                platform_target=win_target,
                is_packaged=True,
                latest=app_rel,
                update_available=True,
                skipped=False,
            )
            stale_plugin = PluginUpdateInfo(
                plugin_id="acme.stale_bg",
                installed_version="1.0.0",
                latest_version="2.0.0",
                status="update_available",
                release=PluginReleaseInfo(
                    plugin_id="acme.stale_bg",
                    github_repo="acme-org/acme-stale-bg",
                    tag_name="v2.0.0",
                    version="2.0.0",
                    asset_name="acme-stale-bg-2.0.0.zip",
                    asset_url=(
                        "https://github.com/acme-org/acme-stale-bg/releases/download/"
                        "v2.0.0/acme-stale-bg-2.0.0.zip"
                    ),
                    asset_size=64,
                    checksums_name="SHA256SUMS.txt",
                    checksums_url=(
                        "https://github.com/acme-org/acme-stale-bg/releases/download/"
                        "v2.0.0/SHA256SUMS.txt"
                    ),
                ),
                github_repo="acme-org/acme-stale-bg",
                display_name="Acme Stale BG",
            )

            win = DashboardMainWindow(make_plan(settings_path))
            try:
                self.app.processEvents()
                win.controller.store_settings(update_channel="stable")
                # 1. Legacy PluginCatalogService without include_prereleases kwarg works safely.
                legacy_entry = CatalogEntry(
                    plugin_id="acme.legacy_svc",
                    name="Legacy Svc",
                    github_repo="acme-org/acme-legacy",
                    asset_prefix="acme-legacy-",
                )

                class _LegacyCatalogSvc:
                    urlopen_fn = None

                    def load_entries(self) -> tuple[CatalogEntry, ...]:
                        return (legacy_entry,)

                old_cache = win._release_etag_cache
                win.configure_services(
                    win.base_services.with_overrides(plugin_catalog=_LegacyCatalogSvc())
                )
                self.assertIsNot(win._release_etag_cache, old_cache)
                self.assertEqual(
                    win._load_catalog_entries_local_safe(include_prereleases=True),
                    (legacy_entry,),
                )

                # 2. Background check generation is invalidated on service rebuild, channel change,
                #    dialog opening, and live plugin apply; stale tuples are discarded.
                started_ev = threading.Event()
                release_ev = threading.Event()
                captured_cancel: list[threading.Event | None] = []

                class _BlockingClient(UpdateClient):
                    def check_for_updates(self, **kwargs: Any) -> UpdateCheckResult:
                        captured_cancel.append(kwargs.get("cancel_event"))
                        started_ev.set()
                        release_ev.wait(timeout=5.0)
                        return stale_app_res

                class _BlockingUpdateSvc(DefaultUpdateService):
                    def create_client(self) -> UpdateClient:
                        return _BlockingClient(
                            repo=GITHUB_REPO,
                            current_version="14.0.0",
                            platform_target=win_target,
                            is_packaged=True,
                        )

                win.configure_services(
                    win.base_services.with_overrides(updates=_BlockingUpdateSvc())
                )
                self.assertTrue(win._maybe_start_background_update_check(qpa_platform="cocoa"))
                self.assertTrue(started_ev.wait(timeout=3.0))
                seq_before = win._bg_update_seq
                cancel_before = captured_cancel[-1]
                assert cancel_before is not None
                self.assertFalse(cancel_before.is_set())

                # Changing update_channel invalidates in-flight check immediately.
                win._save_update_preferences(True, "prerelease", "")
                self.assertTrue(cancel_before.is_set())
                self.assertFalse(win._bg_update_in_flight)
                self.assertGreater(win._bg_update_seq, seq_before)
                release_ev.set()
                self.app.processEvents()

                # Switch back to stable and simulate late stale completion from old seq.
                win._save_update_preferences(True, "stable", "")
                win._bg_update_in_flight = True
                win._on_background_check_finished(
                    (seq_before, stale_app_res, [stale_plugin], "stable")
                )
                self.assertIsNone(win._available_update)
                self.assertEqual(win._available_plugin_updates, {})
                self.assertTrue(win._bg_update_in_flight)

                # Live plugin apply invalidates any active background check generation too.
                ev_live = threading.Event()
                win._bg_update_cancel = ev_live
                seq_live = win._bg_update_seq
                pkg_missing = _make_verified_pkg(
                    root / "live_missing.zip",
                    plugin_id="acme.stale_bg",
                    version="2.0.0",
                    tag="v2.0.0",
                )
                pkg_missing.package_path.unlink()
                ok_live, _res_live, _err_live = win.apply_verified_plugin_live(pkg_missing)
                self.assertFalse(ok_live)
                self.assertTrue(ev_live.is_set())
                self.assertFalse(win._bg_update_in_flight)
                self.assertGreater(win._bg_update_seq, seq_live)

                # 3. Failed Phase B apply without safety blockers evicts _verified_plugin_packages
                #    so the next attempt can re-download/re-verify instead of failing repeatedly.
                v2_pkg = _make_verified_pkg(
                    root / "evict_me.zip",
                    plugin_id="acme.stale_bg",
                    version="2.0.0",
                    tag="v2.0.0",
                )
                dlg_evict = UpdateDialog(
                    auto_check_updates=True,
                    update_channel="stable",
                    initial_result=None,
                    auto_start_check=False,
                    safety_provider=InstallSafetyState,
                    plugins_dir=win._plugins_dir,
                    initial_plugin_updates={"acme.stale_bg": stale_plugin},
                    on_apply_verified_plugin=lambda _pkg: (False, None, "staged archive missing"),
                    parent=win,
                )
                try:
                    dlg_evict._verified_plugin_packages["acme.stale_bg"] = v2_pkg
                    dlg_evict.start_plugin_updates(["acme.stale_bg"], continue_with_app=False)
                    self.app.processEvents()
                    self.assertNotIn("acme.stale_bg", dlg_evict._verified_plugin_packages)
                    self.assertIn("staged archive missing", dlg_evict.progress_detail.text())
                finally:
                    dlg_evict.reject()
                    dlg_evict.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_update_dialog_notes_preserve_scroll_and_selection_across_safety_polls(self) -> None:
        long_notes = "\n".join(
            f"### Section {i}\n- Bullet item {i} with detailed release notes text.\n"
            for i in range(40)
        )

        def _make_plugin_update(plugin_id: str, name: str, notes: str) -> PluginUpdateInfo:
            base_url = f"https://github.com/acme-org/{plugin_id}/releases/download/v1.5.1"
            return PluginUpdateInfo(
                plugin_id=plugin_id,
                installed_version="1.0.0",
                latest_version="1.5.1",
                status="update_available",
                github_repo=f"acme-org/{plugin_id.replace('.', '-')}",
                display_name=name,
                release=PluginReleaseInfo(
                    plugin_id=plugin_id,
                    github_repo=f"acme-org/{plugin_id.replace('.', '-')}",
                    tag_name="v1.5.1",
                    version="1.5.1",
                    asset_name=f"{plugin_id}-1.5.1.zip",
                    asset_url=f"{base_url}/p.zip",
                    asset_size=1024,
                    checksums_name="SHA256SUMS.txt",
                    checksums_url=f"{base_url}/SHA256SUMS.txt",
                    notes=notes,
                ),
                changelog_markdown=notes,
            )

        blocked = {"value": False}
        plugin_a = _make_plugin_update("acme.alpha", "Acme Alpha", long_notes)
        # Same text on a second plugin ensures row selection context still resets scroll.
        plugin_b = _make_plugin_update("acme.beta", "Acme Beta", long_notes)

        dlg = UpdateDialog(
            auto_start_check=False,
            safety_provider=lambda: InstallSafetyState(live_tuning_armed=blocked["value"]),
            initial_plugin_updates={"acme.alpha": plugin_a, "acme.beta": plugin_b},
        )
        try:
            dlg.show()
            self.app.processEvents()
            vbar = dlg.notes_browser.verticalScrollBar()
            self.assertGreater(vbar.maximum(), 240)

            cursor = dlg.notes_browser.textCursor()
            cursor.setPosition(0)
            cursor.setPosition(16, QTextCursor.MoveMode.KeepAnchor)
            dlg.notes_browser.setTextCursor(cursor)
            expected_selected = dlg.notes_browser.textCursor().selectedText()
            self.assertTrue(expected_selected)
            vbar.setValue(240)
            self.app.processEvents()
            self.assertEqual(vbar.value(), 240)

            # Repeated safety timer ticks and safety banner toggles must not reset scroll/selection.
            with mock.patch.object(
                dlg.notes_browser,
                "setMarkdown",
                wraps=dlg.notes_browser.setMarkdown,
            ) as spy_set_md:
                dlg._safety_timer.timeout.emit()
                self.app.processEvents()
                blocked["value"] = True
                dlg._safety_timer.timeout.emit()
                self.app.processEvents()
                blocked["value"] = False
                dlg._sync_ui_state()
                self.app.processEvents()
                self.assertEqual(spy_set_md.call_count, 0)

            self.assertEqual(vbar.value(), 240)
            self.assertEqual(dlg.notes_browser.textCursor().selectedText(), expected_selected)

            # Switching to another row resets scroll back to top even when changelog text matches.
            dlg.updates_table.selectRow(2)
            self.app.processEvents()
            self.assertEqual(vbar.value(), 0)
            self.assertIn("Section 0", dlg.notes_browser.toPlainText())

            # Clearing notes invalidates the render cache so subsequent sync repopulates content.
            dlg.notes_browser.clear()
            self.assertEqual(dlg.notes_browser.toPlainText(), "")
            dlg._sync_ui_state()
            self.app.processEvents()
            self.assertIn("Section 0", dlg.notes_browser.toPlainText())
        finally:
            dlg.reject()
            dlg.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
