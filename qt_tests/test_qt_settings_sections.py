"""Offscreen PySide6 tests for decoupled Settings persistence and Windows sound overrides."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nulz import cli, settings
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog, SoundOverridesDialog
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.transport import (
    J2534Transport,
    PythonCanTransport,
    SerialKlineTransport,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
    TransportRegistry,
)
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class QtSettingsIndependentPersistenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_appearance_and_sound_persist_when_connection_is_unconfigured(self) -> None:
        """Changing Appearance/Sounds/Recording/Updates persists even with empty J2534 channel."""
        fake_j2534 = J2534Transport(registry_reader=list, allow_bridged_32bit=True)
        fake_serial = SerialKlineTransport(
            serial_factory=lambda _p, _b, _t: None,
            port_lister=list,
        )
        reg = TransportRegistry((PythonCanTransport(), fake_j2534, fake_serial))

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            # Seed a Windows-like profile with J2534 configured but no DLL path yet.
            settings.save(
                settings_path,
                settings.Settings(
                    sound_effects=True,
                    sound_scheme="system",
                    sound_overrides={},
                    connection=settings.ConnectionSettings(
                        provider_id="j2534",
                        interface="can",
                        channel="",
                        bitrate=500_000,
                    ),
                ),
            )
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                win._demo = False
                win._transport_provider = "j2534"
                win._transport_interface = "can"
                win._channel = ""
                dlg = SettingsDialog(
                    theme=win.controller.settings.theme,
                    logs_dir=win.controller.settings.logs_dir,
                    log_level=win.controller.settings.log_level,
                    channel=win._channel,
                    ack=win._ack,
                    demo=win._demo,
                    record_trc=win.controller.settings.record_trc,
                    provider_id=win._transport_provider,
                    interface=win._transport_interface,
                    bitrate=win._bitrate,
                    transport_registry=reg,
                    sound_effects=win.controller.settings.sound_effects,
                    sound_scheme=win.controller.settings.sound_scheme,
                    sound_overrides=dict(win.controller.settings.sound_overrides),
                    audio_player=win.audio,
                    on_persist_sound_settings=win._persist_sound_settings,
                    on_persist_general_settings=win._apply_general_settings,
                    parent=win,
                )
                try:
                    # Uncheck sound effects and switch to synthesized sound pack without
                    # touching the unconfigured Connection section.
                    dlg.sound_check.setChecked(False)
                    synth_idx = dlg.sound_scheme_combo.findData("synth")
                    self.assertGreaterEqual(synth_idx, 0)
                    dlg.sound_scheme_combo.setCurrentIndex(synth_idx)
                    dlg.trc_check.setChecked(True)
                    dlg._on_apply()

                    self.assertIsNotNone(dlg.result_value)
                    assert dlg.result_value is not None
                    self.assertFalse(dlg.result_value.connection_updated)
                    self.assertFalse(dlg.result_value.sound_effects)
                    self.assertEqual(dlg.result_value.sound_scheme, "synth")
                    self.assertTrue(dlg.result_value.record_trc)
                    self.assertTrue(dlg.error_label.isHidden())

                    prev_conn = (
                        win._transport_provider,
                        win._effective_live_interface(),
                        win._channel,
                        win._bitrate,
                        win._ack,
                        tuple(sorted(win._transport_options.items())),
                    )
                    win._apply_settings_result(
                        dlg.result_value,
                        prev_demo=win._demo,
                        prev_conn=prev_conn,
                    )
                finally:
                    dlg.deleteLater()

                self.assertFalse(win.audio.enabled)
                self.assertEqual(win.audio.scheme, "synth")
                saved_doc = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertFalse(saved_doc["sound_effects"])
                self.assertEqual(saved_doc["sound_scheme"], "synth")
                self.assertTrue(saved_doc["record_trc"])
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

            # Restart window and confirm settings reload cleanly.
            win2 = DashboardMainWindow(make_plan(settings_path))
            try:
                self.assertFalse(win2.controller.settings.sound_effects)
                self.assertEqual(win2.controller.settings.sound_scheme, "synth")
                self.assertTrue(win2.controller.settings.record_trc)
                self.assertFalse(win2.audio.enabled)
                self.assertEqual(win2.audio.scheme, "synth")
            finally:
                win2.shutdown()
                win2.deleteLater()
                self.app.processEvents()

    def test_sound_overrides_ok_persists_immediately_and_survives_cancel_on_windows(self) -> None:
        """Confirming OK in Configure Sound Effects persists immediately on Windows."""
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                with mock.patch("sys.platform", "win32"):
                    dlg = SettingsDialog(
                        theme=win.controller.settings.theme,
                        channel="",
                        ack=True,
                        demo=False,
                        record_trc=False,
                        provider_id="j2534",
                        interface="can",
                        sound_effects=True,
                        sound_scheme="system",
                        sound_overrides={},
                        audio_player=win.audio,
                        on_persist_sound_settings=win._persist_sound_settings,
                        on_persist_general_settings=win._apply_general_settings,
                        parent=win,
                    )
                    try:
                        # Exercise SoundOverridesDialog with Windows system sound catalog.
                        sub = SoundOverridesDialog(
                            scheme="system",
                            overrides={},
                            player=win.audio,
                            parent=dlg,
                        )
                        try:
                            chimes_idx = sub._combos["connect"].findData("Chimes")
                            self.assertGreaterEqual(chimes_idx, 0)
                            sub._combos["connect"].setCurrentIndex(chimes_idx)
                            off_idx = sub._combos["marker"].findData("off")
                            self.assertGreaterEqual(off_idx, 0)
                            sub._combos["marker"].setCurrentIndex(off_idx)
                            synth_idx = sub._combos["error"].findData("synth")
                            self.assertGreaterEqual(synth_idx, 0)
                            sub._combos["error"].setCurrentIndex(synth_idx)
                            sub._on_ok()
                            self.assertEqual(
                                sub.result_overrides,
                                {
                                    "connect": "Chimes",
                                    "marker": "off",
                                    "error": "synth",
                                },
                            )
                        finally:
                            sub.deleteLater()

                        # Commit confirmed sound overrides then Cancel the parent SettingsDialog.
                        dlg.commit_sound_overrides(sub.result_overrides)
                        dlg.reject()
                    finally:
                        dlg.deleteLater()

                    # Live AudioCuePlayer and settings.json reflect confirmed overrides even
                    # though the parent SettingsDialog was cancelled.
                    self.assertEqual(win.audio.resolve_choice("connect"), ("system", "Chimes"))
                    self.assertEqual(win.audio.resolve_choice("marker"), ("off", ""))
                    self.assertEqual(win.audio.resolve_choice("error"), ("synth", "error"))
                    reloaded = settings.load(settings_path)
                    self.assertEqual(
                        reloaded.sound_overrides,
                        {"connect": "Chimes", "marker": "off", "error": "synth"},
                    )
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

            # Restart and verify SoundOverridesDialog restores Windows selections accurately.
            win2 = DashboardMainWindow(make_plan(settings_path))
            try:
                with mock.patch("sys.platform", "win32"):
                    self.assertEqual(win2.audio.resolve_choice("connect"), ("system", "Chimes"))
                    self.assertEqual(win2.audio.resolve_choice("marker"), ("off", ""))
                    self.assertEqual(win2.audio.resolve_choice("error"), ("synth", "error"))
                    sub2 = SoundOverridesDialog(
                        scheme=win2.controller.settings.sound_scheme,
                        overrides=dict(win2.controller.settings.sound_overrides),
                        player=win2.audio,
                        parent=win2,
                    )
                    try:
                        self.assertEqual(sub2._combos["connect"].currentData(), "Chimes")
                        self.assertEqual(sub2._combos["marker"].currentData(), "off")
                        self.assertEqual(sub2._combos["error"].currentData(), "synth")
                    finally:
                        sub2.deleteLater()
            finally:
                win2.shutdown()
                win2.deleteLater()
                self.app.processEvents()

    def test_modified_invalid_connection_still_persists_general_appearance_edits(self) -> None:
        """Editing Appearance + invalid Connection saves Appearance while reporting Connection."""
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                dlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    sound_effects=True,
                    sound_scheme="system",
                    audio_player=win.audio,
                    on_persist_sound_settings=win._persist_sound_settings,
                    on_persist_general_settings=win._apply_general_settings,
                    parent=win,
                )
                try:
                    dlg.day_radio.setChecked(True)
                    dlg.sound_check.setChecked(False)
                    dlg.bitrate_combo.setCurrentText("not-a-baud")
                    dlg._on_apply()
                    # Connection error is shown and dialog stays open.
                    self.assertIsNone(dlg.result_value)
                    self.assertEqual(dlg.nav_list.currentRow(), dlg._conn_tab_index)
                    self.assertFalse(dlg.error_label.isHidden())
                    # Appearance changes were already saved independently and survive Cancel.
                    dlg.reject()
                finally:
                    dlg.deleteLater()

                reloaded = settings.load(settings_path)
                self.assertEqual(reloaded.theme, "day")
                self.assertFalse(reloaded.sound_effects)
                self.assertFalse(win.audio.enabled)
                self.assertEqual(win.theme.name, "day")
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_connection_tab_validates_unmodified_invalid_connection_and_isolates_sections(
        self,
    ) -> None:
        """Connection tab validates when active; valid sections persist despite unrelated errors."""
        from PySide6.QtWidgets import QLabel

        from nulz.extensions import SettingsSectionSpec

        fake_j2534 = J2534Transport(registry_reader=list, allow_bridged_32bit=True)
        reg = TransportRegistry((PythonCanTransport(), fake_j2534))

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                # 1. Opening directly on Connection tab with invalid empty J2534 DLL validates
                #    on Apply instead of silently closing.
                applied_valid_plugin: list[str] = []
                valid_section = SettingsSectionSpec(
                    section_id="test.valid_sec",
                    title="Valid Plugin",
                    factory=lambda parent: QLabel("OK", parent),
                    on_apply=lambda _w: applied_valid_plugin.append("applied"),
                )
                dlg_conn = SettingsDialog(
                    theme="dark",
                    channel="",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    provider_id="j2534",
                    interface="can",
                    transport_registry=reg,
                    on_persist_sound_settings=win._persist_sound_settings,
                    on_persist_general_settings=win._apply_general_settings,
                    on_persist_connection_settings=win._apply_connection_settings,
                    plugin_sections=(valid_section,),
                    initial_section="connection",
                    parent=win,
                )
                try:
                    dlg_conn.day_radio.setChecked(True)
                    dlg_conn._on_apply()
                    self.assertIsNone(dlg_conn.result_value)
                    self.assertFalse(dlg_conn.error_label.isHidden())
                    self.assertEqual(dlg_conn.nav_list.currentRow(), dlg_conn._conn_tab_index)
                    # Valid general edits and valid plugin section still applied.
                    self.assertEqual(applied_valid_plugin, ["applied"])
                    self.assertEqual(settings.load(settings_path).theme, "day")
                finally:
                    dlg_conn.deleteLater()

                # 2. Valid modified Connection persists even when a plugin section fails validation.
                def _fail_validate(_w: object) -> None:
                    raise ValueError("Broken plugin setting")

                failing_section = SettingsSectionSpec(
                    section_id="test.failing_sec",
                    title="Failing Plugin",
                    factory=lambda parent: QLabel("Fail", parent),
                    validate=_fail_validate,
                )
                dlg_plug = SettingsDialog(
                    theme="day",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    provider_id="python-can",
                    interface="pcan",
                    bitrate=500_000,
                    transport_registry=reg,
                    on_persist_sound_settings=win._persist_sound_settings,
                    on_persist_general_settings=win._apply_general_settings,
                    on_persist_connection_settings=win._apply_connection_settings,
                    plugin_sections=(failing_section,),
                    parent=win,
                )
                try:
                    dlg_plug.bitrate_combo.setCurrentText("250000")
                    dlg_plug._on_apply()
                    self.assertIsNone(dlg_plug.result_value)
                    self.assertFalse(dlg_plug.error_label.isHidden())
                    self.assertIn("Broken plugin setting", dlg_plug.error_label.text())
                    dlg_plug.reject()
                finally:
                    dlg_plug.deleteLater()

                self.assertEqual(win._bitrate, 250_000)
                self.assertEqual(settings.load(settings_path).connection.bitrate, 250_000)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_sound_overrides_cancel_does_not_leak_uncommitted_sound_controls(self) -> None:
        """Confirming SoundOverridesDialog and cancelling parent must not leak scheme/enabled."""
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            settings.save(
                settings_path,
                settings.Settings(
                    sound_effects=True,
                    sound_scheme="system",
                    sound_overrides={},
                ),
            )
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                dlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    sound_effects=True,
                    sound_scheme="system",
                    sound_overrides={},
                    audio_player=win.audio,
                    on_persist_sound_settings=win._persist_sound_settings,
                    on_persist_general_settings=win._apply_general_settings,
                    parent=win,
                )
                try:
                    # Edit sound_scheme and sound_effects in parent dialog without clicking Apply.
                    synth_idx = dlg.sound_scheme_combo.findData("synth")
                    self.assertGreaterEqual(synth_idx, 0)
                    dlg.sound_scheme_combo.setCurrentIndex(synth_idx)
                    dlg.sound_check.setChecked(False)

                    # Confirm overrides sub-dialog, then Cancel the parent SettingsDialog.
                    dlg.commit_sound_overrides({"connect": "Chimes", "marker": "off"})
                    dlg.reject()
                finally:
                    dlg.deleteLater()

                # Overrides persisted, but uncommitted sound_effects & sound_scheme did NOT leak.
                reloaded = settings.load(settings_path)
                self.assertTrue(reloaded.sound_effects)
                self.assertEqual(reloaded.sound_scheme, "system")
                self.assertEqual(
                    reloaded.sound_overrides,
                    {"connect": "Chimes", "marker": "off"},
                )
                self.assertTrue(win.audio.enabled)
                self.assertEqual(win.audio.scheme, "system")
                self.assertEqual(win.audio.overrides, {"connect": "Chimes", "marker": "off"})
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_dtc_manager_syncs_after_partial_connection_save_and_settings_cancel(self) -> None:
        """DtcManagerDialog syncs Connection when Apply saved Connection before plugin failure."""
        from PySide6.QtWidgets import QLabel

        from nulz.extensions import SettingsSectionSpec
        from nulz.qt_ui.dialogs import DtcManagerDialog

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                win._transport_provider = "python-can"
                win._transport_interface = "pcan"
                win._channel = "PCAN_USBBUS1"
                win._bitrate = 500_000

                def _fail_validate(_w: object) -> None:
                    raise ValueError("Plugin option invalid")

                win.settings_section_registry.register(
                    SettingsSectionSpec(
                        section_id="test.dtc_partial_fail",
                        title="Failing Plugin",
                        factory=lambda parent: QLabel("Fail", parent),
                        validate=_fail_validate,
                    )
                )

                observed_dtc_bitrate: list[int] = []
                observed_changed: list[bool] = []

                def _fake_settings_exec(sdlg: SettingsDialog) -> int:
                    sdlg.bitrate_combo.setCurrentText("250000")
                    sdlg._on_apply()
                    self.assertIsNone(sdlg.result_value)
                    self.assertFalse(sdlg.error_label.isHidden())
                    sdlg.reject()
                    return int(SettingsDialog.DialogCode.Rejected)

                def _fake_dtc_exec(dtc_dlg: DtcManagerDialog) -> int:
                    cb = dtc_dlg._on_open_connection_settings
                    self.assertIsNotNone(cb)
                    assert cb is not None
                    observed_changed.append(bool(cb()))
                    observed_dtc_bitrate.append(dtc_dlg._bitrate)
                    return int(DtcManagerDialog.DialogCode.Accepted)

                with (
                    mock.patch.object(SettingsDialog, "exec", _fake_settings_exec),
                    mock.patch.object(DtcManagerDialog, "exec", _fake_dtc_exec),
                ):
                    win.open_dtc_manager_dialog()

                self.assertEqual(observed_changed, [True])
                self.assertEqual(observed_dtc_bitrate, [250_000])
                self.assertEqual(win._bitrate, 250_000)
                self.assertEqual(settings.load(settings_path).connection.bitrate, 250_000)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_external_cli_transport_resolves_provider_interface_without_pcan_fallback(self) -> None:
        from nulz.plugins.builtins import create_plugin_host

        class _StubExtCanProvider(TransportProvider):
            provider_id = "acme-virtual-can"
            display_name = "Acme Virtual CAN"
            kind = "can"
            capabilities = TransportCapabilities(can_frames=True, raw_tx=True, listen_only=True)

            def supported_interfaces(self) -> tuple[str, ...]:
                return ("acme_can",)

            def open(self, config: TransportConfig) -> TransportConnection:
                raise RuntimeError(f"unused open({config})")

        class _StubExtKlineProvider(TransportProvider):
            provider_id = "acme-virtual-kline"
            display_name = "Acme Virtual K-Line"
            kind = "kline"
            capabilities = TransportCapabilities(kline_bytes=True)

            def supported_interfaces(self) -> tuple[str, ...]:
                return ("kline",)

            def open(self, config: TransportConfig) -> TransportConnection:
                raise RuntimeError(f"unused open({config})")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            settings.save(
                settings_path,
                settings.Settings(
                    connection=settings.ConnectionSettings(
                        provider_id="",
                        interface="pcan",
                        channel="PCAN_USBBUS2",
                        bitrate=500000,
                    )
                ),
            )

            host = create_plugin_host(include_entry_points=False, include_subaru=False)
            host.transports.register(_StubExtCanProvider())
            host.transports.register(_StubExtKlineProvider())

            plan_can = cli.parse_cli(
                [
                    "--no-auto-connect",
                    "--no-log-file",
                    "--settings",
                    str(settings_path),
                    "--transport",
                    "acme-virtual-can",
                ]
            )
            assert isinstance(plan_can, cli.LaunchDashboard)
            win_can = DashboardMainWindow(plan_can, plugin_host=host)
            try:
                self.assertEqual(win_can._transport_provider, "acme-virtual-can")
                self.assertEqual(win_can._transport_interface, "acme_can")
                self.assertEqual(win_can.controller.transport_interface, "acme_can")
                self.assertEqual(win_can._channel, "")
            finally:
                win_can.shutdown()
                win_can.deleteLater()
                self.app.processEvents()

            plan_kline = cli.parse_cli(
                [
                    "--no-auto-connect",
                    "--no-log-file",
                    "--settings",
                    str(settings_path),
                    "--transport",
                    "acme-virtual-kline",
                ]
            )
            assert isinstance(plan_kline, cli.LaunchDashboard)
            win_kline = DashboardMainWindow(plan_kline, plugin_host=host)
            try:
                self.assertEqual(win_kline._transport_provider, "acme-virtual-kline")
                self.assertEqual(win_kline._transport_interface, "kline")
                self.assertEqual(win_kline.controller.transport_interface, "kline")
            finally:
                win_kline.shutdown()
                win_kline.deleteLater()
                self.app.processEvents()

            plan_unknown = cli.parse_cli(
                [
                    "--no-auto-connect",
                    "--no-log-file",
                    "--settings",
                    str(settings_path),
                    "--transport",
                    "unregistered-ext",
                ]
            )
            assert isinstance(plan_unknown, cli.LaunchDashboard)
            win_unknown = DashboardMainWindow(plan_unknown, plugin_host=host)
            try:
                self.assertEqual(win_unknown._transport_provider, "unregistered-ext")
                self.assertEqual(win_unknown._transport_interface, "")
                self.assertEqual(win_unknown.controller.transport_interface, "")
            finally:
                win_unknown.shutdown()
                win_unknown.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
