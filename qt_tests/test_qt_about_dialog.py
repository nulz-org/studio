"""Offscreen PySide6 tests for the About dialog and Help menu links."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QLabel

from nulz import DOCS_URL, GITHUB_URL, LICENSE_URL, PRODUCT_NAME, SUPPORT_URL, WEBSITE_URL
from nulz.qt_ui.dialogs.about_dialog import AboutDialog, format_plugins_inline, open_external_url
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.theme import DARK_THEME, DAY_THEME, apply_theme
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class TestAboutDialogAndHelpMenu(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()
        apply_theme(cls.app, "dark")

    def test_about_dialog_renders_metadata_links_and_copy_info(self) -> None:
        opened: list[str] = []
        dlg = AboutDialog(
            theme=DARK_THEME,
            version="1.2.3",
            plugin_api_version="1.6",
            loaded_plugins=("dbc_can v1.0.0", "uds_flash v1.0.0"),
            url_opener=lambda url: (opened.append(url), True)[1],
        )
        try:
            self.assertEqual(dlg.windowTitle(), f"About {PRODUCT_NAME}")
            self.assertEqual(dlg.version_label.text(), "v1.2.3")
            self.assertEqual(dlg.property("ui_id"), "dialog.about")
            self.assertEqual(dlg.donate_btn.property("ui_id"), "dialog.about.donate_btn")
            self.assertEqual(
                dlg.check_updates_btn.property("ui_id"), "dialog.about.check_updates_btn"
            )
            self.assertTrue(dlg.check_updates_btn.isEnabled())
            self.assertFalse(dlg.check_updates_requested)

            dlg.website_btn.click()
            dlg.docs_btn.click()
            dlg.github_btn.click()
            dlg.license_btn.click()
            dlg.donate_btn.click()
            self.assertEqual(
                opened,
                [WEBSITE_URL, DOCS_URL, GITHUB_URL, LICENSE_URL, SUPPORT_URL],
            )

            copied = dlg.copy_system_info()
            self.assertIn(f"{PRODUCT_NAME} v1.2.3", copied)
            self.assertIn("Plugin API: v1.6", copied)
            self.assertIn("dbc_can v1.0.0, uds_flash v1.0.0", copied)
            self.assertIn("FSL-1.1-ALv2", copied)
            self.assertEqual(dlg.copy_info_btn.text(), "Copied")
            self.assertEqual(QApplication.clipboard().text(), copied)
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_about_dialog_renders_day_theme_and_empty_plugins(self) -> None:
        dlg = AboutDialog(
            theme=DAY_THEME,
            version="1.0.0",
            plugin_api_version="",
            loaded_plugins=(),
            url_opener=lambda _url: True,
        )
        try:
            info = dlg.system_info_text()
            self.assertIn("Plugins: None loaded", info)
            self.assertNotIn("Plugin API:", info)
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_about_dialog_compacts_many_plugins_with_plus_n_tooltip(self) -> None:
        many_plugins = tuple(f"ecu_pack_{i:02d} v1.{i}.0" for i in range(12))
        shown, hidden = format_plugins_inline(many_plugins)
        self.assertGreater(hidden, 0)
        self.assertIn(many_plugins[0], shown)

        dlg_small = AboutDialog(
            theme=DARK_THEME,
            version="1.0.0",
            plugin_api_version="1.6",
            loaded_plugins=("dbc_can v1.0.0",),
            url_opener=lambda _url: True,
        )
        dlg_many = AboutDialog(
            theme=DARK_THEME,
            version="1.0.0",
            plugin_api_version="1.6",
            loaded_plugins=many_plugins,
            url_opener=lambda _url: True,
        )
        try:
            badges = dlg_many.findChildren(QLabel, "AboutPluginsMorePill")
            self.assertEqual(len(badges), 1)
            self.assertEqual(badges[0].text(), f"+{hidden}")
            tooltip = badges[0].toolTip()
            for item in many_plugins:
                self.assertIn(item, tooltip)
            self.assertLessEqual(abs(dlg_many.height() - dlg_small.height()), 8)
            info = dlg_many.system_info_text()
            for item in many_plugins:
                self.assertIn(item, info)
        finally:
            dlg_small.close()
            dlg_small.deleteLater()
            dlg_many.close()
            dlg_many.deleteLater()

    def test_open_external_url_requires_https(self) -> None:
        with mock.patch("nulz.qt_ui.dialogs.about_dialog.QDesktopServices.openUrl") as open_mock:
            open_mock.return_value = True
            self.assertFalse(open_external_url("http://nulz.org/support/"))
            self.assertFalse(open_external_url("javascript:alert(1)"))
            self.assertFalse(open_external_url("file:///etc/passwd"))
            self.assertFalse(open_external_url("not a url"))
            open_mock.assert_not_called()

            self.assertTrue(open_external_url(SUPPORT_URL))
            open_mock.assert_called_once()
            self.assertEqual(open_mock.call_args.args[0].toString(), SUPPORT_URL)

    def test_about_dialog_check_for_updates_action_and_disabled_state(self) -> None:
        dlg = AboutDialog(
            theme=DARK_THEME,
            version="1.2.3",
            url_opener=lambda _url: True,
        )
        dlg_disabled = AboutDialog(
            theme=DARK_THEME,
            version="1.2.3",
            url_opener=lambda _url: True,
            check_updates_enabled=False,
        )
        try:
            dlg.check_updates_btn.click()
            self.assertTrue(dlg.check_updates_requested)
            self.assertEqual(dlg.result(), int(QDialog.DialogCode.Accepted))

            self.assertFalse(dlg_disabled.check_updates_btn.isEnabled())
            self.assertIn("exclusive bus operation", dlg_disabled.check_updates_btn.toolTip())
            dlg_disabled.check_updates_btn.click()
            self.assertFalse(dlg_disabled.check_updates_requested)
        finally:
            dlg.close()
            dlg.deleteLater()
            dlg_disabled.close()
            dlg_disabled.deleteLater()

    def test_open_about_dialog_launches_updates_only_when_requested(self) -> None:
        def _exec_click_updates(self_dlg: AboutDialog) -> int:
            self_dlg.check_updates_btn.click()
            return int(QDialog.DialogCode.Accepted)

        def _exec_click_close(self_dlg: AboutDialog) -> int:
            self_dlg.close_btn.click()
            return int(QDialog.DialogCode.Accepted)

        with tempfile.TemporaryDirectory() as tmp:
            win = DashboardMainWindow(make_plan(Path(tmp) / "settings.json"))
            try:
                with (
                    mock.patch.object(win, "open_update_dialog") as open_upd_mock,
                    mock.patch.object(AboutDialog, "exec", new=_exec_click_updates),
                ):
                    win.open_about_dialog()
                open_upd_mock.assert_called_once_with()

                with (
                    mock.patch.object(win, "open_update_dialog") as open_upd_mock,
                    mock.patch.object(AboutDialog, "exec", new=_exec_click_close),
                ):
                    win.open_about_dialog()
                open_upd_mock.assert_not_called()
            finally:
                win.close()
                win.deleteLater()
                self.app.processEvents()

    def test_help_menu_actions_open_canonical_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            win = DashboardMainWindow(make_plan(Path(tmp) / "settings.json"))
            try:
                opened: list[str] = []
                with mock.patch.object(
                    win,
                    "open_external_url",
                    side_effect=lambda url: (opened.append(url), True)[1],
                ):
                    win._menu_actions["help.docs"].trigger()
                    win._menu_actions["help.github"].trigger()
                    win._menu_actions["help.donate"].trigger()
                self.assertEqual(opened, [DOCS_URL, GITHUB_URL, SUPPORT_URL])
            finally:
                win.close()
                win.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
