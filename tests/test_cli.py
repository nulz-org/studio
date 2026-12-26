"""Headless CLI parsing, validation, dispatch, and no-Tk entry tests."""

from __future__ import annotations

import contextlib
import io
import logging
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nulz import PRODUCT_NAME, PRODUCT_SLUG, __version__, cli, logfile, settings
from nulz.formats import mlvlg


def _run_without_tk(code: str) -> subprocess.CompletedProcess[str]:
    guard = """
import importlib.abc
import sys

class _BlockTk(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "tkinter" or fullname.startswith("tkinter.") or fullname == "_tkinter":
            raise ModuleNotFoundError(f"blocked in headless test: {fullname}")
        return None

sys.meta_path.insert(0, _BlockTk())
"""
    return subprocess.run(
        [sys.executable, "-c", guard + "\n" + code],
        capture_output=True,
        text=True,
        check=False,
    )


class StandardCanIdParserTest(unittest.TestCase):
    def test_accepts_valid_decimal_and_hex_ids(self):
        self.assertEqual(cli.parse_standard_can_id("0x6f0"), 0x6F0)
        self.assertEqual(cli.parse_standard_can_id("1"), 1)
        self.assertEqual(cli.parse_standard_can_id("0x7ff"), 0x7FF)

    def test_rejects_invalid_and_out_of_range_ids(self):
        for value in ("", "invalid", "0", "0x800", "-1"):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(
                    ValueError,
                    "0x001..0x7FF",
                ),
            ):
                cli.parse_standard_can_id(value)


class CliParseAndDispatchTest(unittest.TestCase):
    def test_platform_injection_controls_reset_channel_default(self):
        macos = cli.parse_cli(["--no-log-file"], platform="darwin")
        linux = cli.parse_cli(["--no-log-file"], platform="linux")
        override = cli.parse_cli(
            ["--no-reset-channel", "--no-log-file"],
            platform="darwin",
        )
        self.assertIsInstance(macos, cli.LaunchDashboard)
        self.assertIsInstance(linux, cli.LaunchDashboard)
        self.assertIsInstance(override, cli.LaunchDashboard)
        assert isinstance(macos, cli.LaunchDashboard)
        assert isinstance(linux, cli.LaunchDashboard)
        assert isinstance(override, cli.LaunchDashboard)
        self.assertTrue(macos.reset_channel)
        self.assertFalse(linux.reset_channel)
        self.assertFalse(override.reset_channel)

    def test_plugin_and_transport_flags_parse_cleanly(self):
        plugin_dir = Path(tempfile.gettempdir()) / "custom-plugins"
        plan = cli.parse_cli(
            [
                "--transport",
                "J2534",
                "--protocol",
                "OBD2",
                "--plugin-dir",
                str(plugin_dir),
                "--enable-plugin",
                "subaru",
                "--disable-plugin",
                "dbc_can",
                "--no-log-file",
            ],
            platform="linux",
        )
        self.assertIsInstance(plan, cli.LaunchDashboard)
        assert isinstance(plan, cli.LaunchDashboard)
        self.assertEqual(plan.transport, "j2534")
        self.assertEqual(plan.protocol, "obd2")
        self.assertEqual(plan.plugin_dirs, (plugin_dir,))
        self.assertEqual(plan.enabled_plugins, ("subaru",))
        self.assertEqual(plan.disabled_plugins, ("dbc_can",))

    def test_semantic_validation_rejects_invalid_values(self):
        cases = (
            (["--bitrate", "0"], "bitrate must be positive"),
            (["--replay-speed", "0"], "replay speed must be positive"),
            (["--replay-speed", "-1"], "replay speed must be positive"),
            (["--replay-speed", "nan"], "replay speed must be positive"),
            (["--replay-speed", "inf"], "replay speed must be positive"),
        )
        for argv, pattern in cases:
            with (
                self.subTest(argv=argv),
                self.assertRaisesRegex(
                    SystemExit,
                    pattern,
                ),
            ):
                cli.parse_cli(argv, platform="linux")

    def test_smoke_plan_disables_settings_log_and_autoconnect(self):
        plan = cli.parse_cli(["--smoke-test"], platform="linux")
        self.assertIsInstance(plan, cli.LaunchDashboard)
        assert isinstance(plan, cli.LaunchDashboard)
        self.assertTrue(plan.smoke_test)
        self.assertTrue(plan.demo)
        self.assertTrue(plan.no_auto_connect)
        self.assertIsNone(plan.settings)
        self.assertIsNone(plan.log_file)
        self.assertTrue(plan.no_log_file)

    def test_smoke_result_evaluator_prioritizes_unhandled_error(self):
        self.assertEqual(
            cli.evaluate_smoke_result(unhandled_failed=False, completed_groups=2),
            0,
        )
        with self.assertRaisesRegex(SystemExit, "unhandled exception"):
            cli.evaluate_smoke_result(unhandled_failed=True, completed_groups=5)
        with self.assertRaisesRegex(SystemExit, "no complete snapshots"):
            cli.evaluate_smoke_result(unhandled_failed=False, completed_groups=0)

    def test_driver_check_exits_before_log_configuration_or_gui_launch(self):
        services = mock.Mock()
        launch = mock.Mock(side_effect=AssertionError("GUI must not launch"))
        plan = cli.parse_cli(["--pcan-driver-check"], platform="linux")
        self.assertIsInstance(plan, cli.DriverCheck)
        self.assertEqual(
            cli.run_plan(plan, launch=launch, services=services),
            0,
        )
        services.check_pcan_driver.assert_called_once_with()
        services.configure_log.assert_not_called()
        launch.assert_not_called()

    def test_driver_check_converts_driver_errors_into_system_exit(self):
        class FakeCanError(Exception):
            pass

        cases = (
            (
                OSError("PCANBasic.dll not found"),
                "PCAN-Basic driver check failed: PCANBasic.dll not found",
            ),
            (OSError(), "PCAN-Basic driver check failed: OSError"),
            (
                ModuleNotFoundError("No module named 'can'"),
                "PCAN-Basic driver check failed: No module named 'can'",
            ),
            (
                RuntimeError("driver unavailable"),
                "PCAN-Basic driver check failed: driver unavailable",
            ),
            (
                FakeCanError("library init failed"),
                "PCAN-Basic driver check failed: library init failed",
            ),
        )
        for error, expected in cases:
            with self.subTest(error=error):
                services = mock.Mock()
                services.check_pcan_driver.side_effect = error
                launch = mock.Mock(side_effect=AssertionError("GUI must not launch"))
                plan = cli.parse_cli(["--pcan-driver-check"], platform="linux")
                with self.assertRaises(SystemExit) as exc_info:
                    cli.run_plan(plan, launch=launch, services=services)
                self.assertEqual(exc_info.exception.code, expected)
                services.check_pcan_driver.assert_called_once_with()
                services.configure_log.assert_not_called()
                launch.assert_not_called()

    def test_run_plan_configures_persisted_log_level_before_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings_path = root / "settings.json"
            log_path = root / "logs" / logfile.FILE_NAME
            settings.save(settings_path, settings.Settings(log_level="debug"))
            plan = cli.parse_cli(
                [
                    "--settings",
                    str(settings_path),
                    "--log-file",
                    str(log_path),
                ],
                platform="linux",
            )
            assert isinstance(plan, cli.LaunchDashboard)

            services = mock.Mock()
            launch = mock.Mock(return_value=0)
            self.assertEqual(cli.run_plan(plan, launch=launch, services=services), 0)
            services.configure_log.assert_called_once_with(log_path, level="debug")
            launch.assert_called_once_with(plan)

            # Verify DefaultCliServices applies DEBUG before launch() executes.
            def _launch_and_log(_plan: cli.LaunchDashboard) -> int:
                logfile.logger().debug("early startup debug entry")
                return 0

            try:
                self.assertEqual(cli.run_plan(plan, launch=_launch_and_log), 0)
                self.assertEqual(logfile.current_level(), logging.DEBUG)
                self.assertIn("DEBUG early startup debug entry", log_path.read_text("utf-8"))
            finally:
                logfile.set_level(logging.INFO)
                for log in (logfile.logger(), logfile.flasher_logger()):
                    for handler in tuple(log.handlers):
                        log.removeHandler(handler)
                        handler.close()
                    log.addHandler(logging.NullHandler())

    def test_recovery_plan_recovers_without_calling_gui_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "retained.tmp"
            with source.open("wb") as stream:
                writer = mlvlg.StreamWriter(stream, (mlvlg.FieldSpec("Probe"),), 123)
                writer.write((100,), 0.0)
                stream.write(b"\x00\x01\x00")
            output = Path(directory) / "recovered.mlg"
            stdout = io.StringIO()
            launch = mock.Mock(side_effect=AssertionError("GUI must not launch"))
            with contextlib.redirect_stdout(stdout), self.assertLogs(cli.LOG.name):
                status = cli.main(
                    [
                        "--recover-recording",
                        str(source),
                        "--recovery-output",
                        str(output),
                        "--no-log-file",
                    ],
                    launch=launch,
                    platform="linux",
                )
            self.assertEqual(status, 0)
            launch.assert_not_called()
            self.assertEqual(mlvlg.validate_mlg(output).data_records, 1)
            self.assertIn("3 damaged trailing bytes excluded", stdout.getvalue())

    def test_settings_defaults_log_file_beside_custom_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            custom_settings = Path(directory) / "custom" / "settings.json"
            plan = cli.parse_cli(["--settings", str(custom_settings)], platform="linux")
            self.assertIsInstance(plan, cli.LaunchDashboard)
            assert isinstance(plan, cli.LaunchDashboard)
            self.assertEqual(plan.settings, custom_settings)
            self.assertEqual(plan.log_file, custom_settings.with_name(logfile.FILE_NAME))
            self.assertFalse(plan.no_log_file)

    def test_explicit_log_file_overrides_beside_settings_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            custom_settings = root / "custom" / "settings.json"
            explicit_log = root / "logs" / "explicit.log"
            plan = cli.parse_cli(
                ["--settings", str(custom_settings), "--log-file", str(explicit_log)],
                platform="linux",
            )
            self.assertIsInstance(plan, cli.LaunchDashboard)
            assert isinstance(plan, cli.LaunchDashboard)
            self.assertEqual(plan.log_file, explicit_log)

    def test_no_log_file_disables_log_even_with_custom_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            custom_settings = Path(directory) / "custom" / "settings.json"
            plan = cli.parse_cli(
                ["--settings", str(custom_settings), "--no-log-file"],
                platform="linux",
            )
            self.assertIsInstance(plan, cli.LaunchDashboard)
            assert isinstance(plan, cli.LaunchDashboard)
            self.assertIsNone(plan.log_file)
            self.assertTrue(plan.no_log_file)

    def test_recover_recording_defaults_log_file_beside_custom_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            custom_settings = root / "custom" / "settings.json"
            source = root / "retained.tmp"
            output = root / "recovered.mlg"
            plan = cli.parse_cli(
                [
                    "--recover-recording",
                    str(source),
                    "--recovery-output",
                    str(output),
                    "--settings",
                    str(custom_settings),
                ],
                platform="linux",
            )
            self.assertIsInstance(plan, cli.RecoverRecording)
            assert isinstance(plan, cli.RecoverRecording)
            self.assertEqual(plan.log_file, custom_settings.with_name(logfile.FILE_NAME))

    def test_default_log_file_without_settings_resolves_beside_default_settings(self):
        plan = cli.parse_cli([], platform="linux")
        self.assertIsInstance(plan, cli.LaunchDashboard)
        assert isinstance(plan, cli.LaunchDashboard)
        expected_settings = Path(settings.default_path(PRODUCT_NAME, PRODUCT_SLUG))
        self.assertEqual(plan.settings, expected_settings)
        self.assertEqual(plan.log_file, expected_settings.with_name(logfile.FILE_NAME))
        self.assertEqual(plan.log_file, logfile.default_path(PRODUCT_NAME, PRODUCT_SLUG))


class HeadlessNoTkSubprocessTest(unittest.TestCase):
    def test_app_entry_handles_version_and_invalid_args_without_importing_tk(self):
        version_run = _run_without_tk(
            "import runpy, sys\n"
            "sys.argv = ['nulz', '--version']\n"
            "runpy.run_module('nulz.app', run_name='__main__')\n"
        )
        self.assertEqual(version_run.returncode, 0, version_run.stderr)
        self.assertIn(__version__, version_run.stdout)

        invalid_run = _run_without_tk(
            "import runpy, sys\n"
            "sys.argv = ['nulz', '--replay-speed', 'nan', '--no-log-file']\n"
            "runpy.run_module('nulz.app', run_name='__main__')\n"
        )
        self.assertNotEqual(invalid_run.returncode, 0)
        self.assertIn("replay speed must be positive", invalid_run.stderr)
        self.assertNotIn("blocked in headless test", invalid_run.stderr)

    def test_app_entry_runs_driver_check_and_recovery_without_importing_tk(self):
        driver_run = _run_without_tk(
            "import runpy, sys, types\n"
            "class FakePCANBasic:\n"
            "    def __init__(self):\n"
            "        print('pcan-loaded')\n"
            "pkg = types.ModuleType('can')\n"
            "ifaces = types.ModuleType('can.interfaces')\n"
            "pcan = types.ModuleType('can.interfaces.pcan')\n"
            "basic = types.ModuleType('can.interfaces.pcan.basic')\n"
            "basic.PCANBasic = FakePCANBasic\n"
            "sys.modules.update({'can': pkg, 'can.interfaces': ifaces, "
            "'can.interfaces.pcan': pcan, 'can.interfaces.pcan.basic': basic})\n"
            "sys.argv = ['nulz', '--pcan-driver-check']\n"
            "runpy.run_module('nulz.app', run_name='__main__')\n"
        )
        self.assertEqual(driver_run.returncode, 0, driver_run.stderr)
        self.assertIn("pcan-loaded", driver_run.stdout)

        missing_driver_run = _run_without_tk(
            "import runpy, sys, types\n"
            "class MissingPCANBasic:\n"
            "    def __init__(self):\n"
            "        raise OSError('PCANBasic.dll not found')\n"
            "pkg = types.ModuleType('can')\n"
            "ifaces = types.ModuleType('can.interfaces')\n"
            "pcan = types.ModuleType('can.interfaces.pcan')\n"
            "basic = types.ModuleType('can.interfaces.pcan.basic')\n"
            "basic.PCANBasic = MissingPCANBasic\n"
            "sys.modules.update({'can': pkg, 'can.interfaces': ifaces, "
            "'can.interfaces.pcan': pcan, 'can.interfaces.pcan.basic': basic})\n"
            "sys.argv = ['nulz', '--pcan-driver-check']\n"
            "runpy.run_module('nulz.app', run_name='__main__')\n"
        )
        self.assertNotEqual(missing_driver_run.returncode, 0)
        self.assertIn(
            "PCAN-Basic driver check failed: PCANBasic.dll not found",
            missing_driver_run.stderr,
        )
        self.assertNotIn("Traceback", missing_driver_run.stderr)
        self.assertNotIn("blocked in headless test", missing_driver_run.stderr)

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "retained.tmp"
            with source.open("wb") as stream:
                writer = mlvlg.StreamWriter(stream, (mlvlg.FieldSpec("Probe"),), 123)
                writer.write((42,), 0.0)
            output = Path(directory) / "recovered.mlg"
            recover_run = _run_without_tk(
                "import runpy, sys\n"
                f"sys.argv = ['nulz', '--recover-recording', {str(source)!r}, "
                f"'--recovery-output', {str(output)!r}, '--no-log-file']\n"
                "runpy.run_module('nulz.app', run_name='__main__')\n"
            )
            self.assertEqual(recover_run.returncode, 0, recover_run.stderr)
            self.assertIn("Recovered prefix: 1 valid records", recover_run.stdout)
            self.assertEqual(mlvlg.validate_mlg(output).data_records, 1)


if __name__ == "__main__":
    unittest.main()
