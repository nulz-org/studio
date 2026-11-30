import ast
from pathlib import Path
import tempfile
import unittest
import zipfile

from tools.can_dashboard import package_locks
from tools.can_dashboard import package_windows
from tools.can_dashboard import windows_launcher
from tools.can_dashboard import __version__
from tools.logs import can_telemetry


def repository_imports(entries):
    """Return the repository files that the entry modules import, transitively."""
    root = package_windows.ROOT
    seen, pending = set(), list(entries)
    while pending:
        relative = pending.pop()
        if relative in seen:
            continue
        seen.add(relative)
        tree = ast.parse((root / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.level == 0, f"{relative}: relative import"
                names = [node.module]
                names += [f"{node.module}.{alias.name}" for alias in node.names]
            else:
                continue
            for name in names:
                parts = name.split(".")
                for depth in range(1, len(parts) + 1):
                    stem = "/".join(parts[:depth])
                    for candidate in (f"{stem}.py", f"{stem}/__init__.py"):
                        if (root / candidate).is_file():
                            pending.append(candidate)
    return seen


class WindowsPackageTest(unittest.TestCase):
    def test_package_has_complete_runtime_and_launchers(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "dashboard.zip"
            package_windows.build_package(output)
            self.assertTrue(output.is_file())
            with zipfile.ZipFile(output) as archive:
                names = set(archive.namelist())
                prefix = package_windows.PACKAGE_ROOT + "/"
                # The decoder loads every historical schema when it starts.
                historical = {
                    prefix + path.relative_to(package_windows.ROOT).as_posix()
                    for path in can_telemetry.HISTORICAL_SCHEMAS
                }
                expected = historical | {
                    prefix + "install.cmd",
                    prefix + "run-dashboard.cmd",
                    prefix + "convert-trc-to-mlg.cmd",
                    prefix + "VERSION.txt",
                    prefix + "requirements.txt",
                    prefix + "bootstrap-requirements.txt",
                    prefix + "patches/can-telemetry-schema.json",
                    prefix + "patches/can-telemetry-configurations.json",
                    prefix + "tools/can_dashboard/app.py",
                    prefix + "tools/can_dashboard/windows_launcher.py",
                    prefix + "tools/can_dashboard/qt_ui/launch.py",
                    prefix + "tools/can_dashboard/qt_ui/shell.py",
                    prefix + "tools/can_dashboard/qt_ui/grid.py",
                    prefix + "tools/can_dashboard/qt_ui/docks.py",
                    prefix + "tools/can_dashboard/live_feed.py",
                    prefix + "tools/can_dashboard/recording.py",
                    prefix + "tools/can_dashboard/settings.py",
                    prefix + "tools/can_dashboard/sources.py",
                    prefix + "tools/logs/can_telemetry.py",
                    prefix + "tools/logs/can_telemetry_schema.py",
                    prefix + "tools/logs/mlvlg.py",
                    prefix + "tools/logs/peak_trc_audit.py",
                    prefix + "tools/logs/trc_to_mlg.py",
                }
                self.assertTrue(expected <= names)
                lock = (
                    package_windows.ROOT / package_locks.TARGET_BY_NAME["windows"].lock
                ).read_text(encoding="utf-8")
                self.assertEqual(
                    archive.read(prefix + "requirements.txt").decode("utf-8"), lock
                )
                bootstrap = archive.read(
                    prefix + "bootstrap-requirements.txt"
                ).decode("utf-8")
                self.assertEqual(
                    sorted(package_locks.parse_lock(bootstrap)), ["pip", "setuptools"]
                )
                launchers = {
                    name[len(prefix):]
                    for name in names
                    if name.endswith(".cmd")
                }
                self.assertEqual(
                    launchers,
                    {
                        "install.cmd",
                        "run-dashboard.cmd",
                        "convert-trc-to-mlg.cmd",
                    },
                )
                dashboard = archive.read(
                    prefix + "run-dashboard.cmd"
                ).decode("utf-8")
                self.assertNotIn("--listen-only", dashboard)
                self.assertNotIn("--active", dashboard)
                self.assertEqual(
                    archive.read(prefix + "VERSION.txt").decode("ascii"),
                    __version__ + "\n",
                )
                self.assertEqual(
                    package_windows.PACKAGE_ROOT,
                    f"vq-can-telemetry-v{__version__}",
                )
                self.assertTrue(
                    all(
                        item.date_time == (1980, 1, 1, 0, 0, 0)
                        for item in archive.infolist()
                    )
                )

            with self.assertRaises(FileExistsError):
                package_windows.build_package(output)
            first_package = output.read_bytes()
            package_windows.build_package(output, force=True)
            self.assertEqual(output.read_bytes(), first_package)

    def test_the_package_holds_the_imported_modules_and_declared_files_only(self):
        expected = (
            repository_imports(package_windows.ENTRY_POINTS)
            | set(package_windows.DATA_FILES)
            | set(package_windows.DOCUMENTATION)
        )
        self.assertEqual(len(package_windows.SOURCE_FILES), len(expected))
        self.assertEqual(set(package_windows.SOURCE_FILES), expected)

    def test_the_installer_installs_the_lock_without_resolving(self):
        install = package_windows.INSTALL_CMD
        commands = [line for line in install.splitlines() if " -m pip " in line]
        self.assertEqual(len(commands), 3)
        bootstrap, lock, check = commands
        for command in (bootstrap, lock):
            self.assertIn("--require-hashes --no-deps", command)
            self.assertIn("--only-binary :all:", command)
        self.assertTrue(bootstrap.endswith("-r bootstrap-requirements.txt"))
        self.assertIn("--no-build-isolation", lock)
        self.assertIn("--no-binary uptime", lock)
        self.assertTrue(lock.endswith("-r requirements.txt"))
        self.assertTrue(check.endswith("-m pip check"))
        self.assertNotIn("--upgrade", install)
        self.assertIn("--noninteractive", install)
        self.assertIn("struct.calcsize('P') * 8 == 64", install)
        self.assertIn(
            "-m tools.can_dashboard.windows_launcher", package_windows.RUN_CMD
        )
        self.assertIn("%*", package_windows.RUN_CMD)

    def test_windows_launcher_writes_startup_log_and_shows_dialog_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            dialogs = []

            def fake_fail(command, **kwargs):
                kwargs["stdout"].write("qt.qpa.plugin: Could not load windows\n")
                return type("Result", (), {"returncode": -1073741515})()

            code = windows_launcher.run_supervised(
                ["--demo"],
                cwd=cwd,
                executable="pythonw.exe",
                runner=fake_fail,
                dialog=lambda title, msg: dialogs.append((title, msg)),
            )
            self.assertEqual(code, -1073741515)
            log_path = cwd / "startup.log"
            self.assertTrue(log_path.is_file())
            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn("qt.qpa.plugin: Could not load windows", log_text)
            self.assertIn("0xC0000135", log_text)
            self.assertEqual(len(dialogs), 1)
            self.assertIn("0xC0000135", dialogs[0][1])
            self.assertIn("startup.log", dialogs[0][1])

    def test_windows_launcher_is_silent_on_clean_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            dialogs = []

            def fake_ok(command, **kwargs):
                self.assertEqual(
                    command,
                    ["pythonw.exe", "-m", "tools.can_dashboard.app", "--smoke-test"],
                )
                return type("Result", (), {"returncode": 0})()

            code = windows_launcher.run_supervised(
                ["--smoke-test"],
                cwd=cwd,
                executable="pythonw.exe",
                runner=fake_ok,
                dialog=lambda title, msg: dialogs.append((title, msg)),
            )
            self.assertEqual(code, 0)
            self.assertEqual(dialogs, [])
            self.assertTrue((cwd / "startup.log").is_file())


if __name__ == "__main__":
    unittest.main()
