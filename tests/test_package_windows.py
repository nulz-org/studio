import ast
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

from nulz import (
    PRODUCT_NAME,
    PRODUCT_SLUG,
    __version__,
    package_locks,
    package_windows,
    windows_launcher,
)


class WindowsPackageTest(unittest.TestCase):
    def test_spec_is_valid_python_with_allowlist_schemas_and_tzdata(self):
        spec = package_windows.render_spec()
        ast.parse(spec)
        self.assertIn("platforms/qwindows.dll", spec)
        self.assertIn("platforms/qoffscreen.dll", spec)
        self.assertIn("collect_data_files(\"tzdata\")", spec)
        self.assertIn("can.interfaces.pcan", spec)
        self.assertNotIn("can.interfaces.gs_usb", spec)
        self.assertNotIn('"gs_usb"', spec)
        self.assertIn('"usb"', spec)
        self.assertIn("libusb_package", spec)
        self.assertIn("__pyinstaller", spec)
        self.assertIn("serial", spec)
        self.assertIn("nulz.plugins", spec)
        self.assertIn("nulz.plugins.subaru", spec)
        self.assertIn("nulz.plugins.dbc_can", spec)
        self.assertIn("nulz.plugins.flashers", spec)
        self.assertIn(".tests", spec)
        self.assertNotIn('collect_data_files("libusb_package")', spec)
        self.assertIn("nulz.mcp", spec)
        self.assertIn("nulz.agent", spec)
        self.assertIn("nulz.qt_ui.agent", spec)
        self.assertIn('"nulz.sdk"', spec)
        self.assertIn("nulz.protocols", spec)
        self.assertIn("nulz.transport", spec)
        self.assertIn("j2534_bridge", spec)
        self.assertIn("nulz.rom", spec)
        self.assertIn("nulz.flashing", spec)
        self.assertIn("nulz.formats", spec)
        self.assertIn("sqlite3", spec)
        self.assertIn("tomllib", spec)
        self.assertIn("console=False", spec)
        self.assertIn("upx=False", spec)
        for source, _dest in package_windows.DATA_FILES:
            self.assertIn(source.name, spec)
        self.assertIn("plugin-catalog.json", spec)
        self.assertIn("SDK.md", spec)

        spec_with_bridge = package_windows.render_spec(
            j2534_bridge_path=Path(r"C:\build\nulz-j2534-x86.exe")
        )
        ast.parse(spec_with_bridge)
        self.assertIn("nulz-j2534-x86.exe", spec_with_bridge)
        self.assertIn("nulz/transport", spec_with_bridge)

    def test_inno_script_declares_x64_upgrade_identity_and_shortcuts(self):
        script = package_windows.render_inno_script(
            Path(r"C:\build\dist\nulz"),
            Path(r"C:\build\out"),
            package_windows.INSTALLER_BASENAME,
        )
        self.assertIn(f"AppId={{{package_windows.APP_GUID}", script)
        self.assertIn(f"AppName={PRODUCT_NAME}", script)
        self.assertIn(f"AppVersion={__version__}", script)
        self.assertIn("ArchitecturesAllowed=x64compatible", script)
        self.assertIn("ArchitecturesInstallIn64BitMode=x64compatible", script)
        self.assertIn("PrivilegesRequired=lowest", script)
        self.assertIn("CloseApplications=yes", script)
        self.assertIn("[InstallDelete]", script)
        self.assertIn('Type: filesandordirs; Name: "{app}\\_internal"', script)
        self.assertEqual(package_windows._version_quad("15.0.0-rc.1"), "15.0.0.0")
        self.assertEqual(package_windows._version_quad("v15.2.3+meta"), "15.2.3.0")
        self.assertIn(f"OutputBaseFilename={PRODUCT_SLUG}-v{__version__}-windows-x64-setup", script)
        self.assertIn(f'Filename: "{{app}}\\{PRODUCT_NAME}.exe"', script)
        self.assertIn("{{uninstallexe}}", script.replace("{uninstallexe}", "{{uninstallexe}}"))
        self.assertIn("{uninstallexe}", script)

    def test_install_commands_enforce_hashes_and_no_deps(self):
        commands = package_windows.install_commands(
            Path("env/Scripts/python.exe"),
            Path("env/bootstrap-requirements.txt"),
        )
        self.assertEqual(len(commands), 2)
        bootstrap, full = commands
        for command in (bootstrap, full):
            self.assertIn("--require-hashes", command)
            self.assertIn("--no-deps", command)
            self.assertIn("--only-binary", command)
        self.assertIn("--no-build-isolation", full)
        self.assertIn("--no-binary", full)
        self.assertIn("uptime", full)

    def test_validate_bundle_enforces_data_files_and_qt_plugin_allowlist(self):
        with tempfile.TemporaryDirectory() as directory:
            app_dir = Path(directory) / PRODUCT_NAME
            app_dir.mkdir()
            internal = app_dir / "_internal"
            (app_dir / package_windows.APP_EXE_NAME).write_bytes(b"MZ")
            for source, dest in package_windows.DATA_FILES:
                target = internal / dest / source.name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("{}", encoding="utf-8")
            plugins = internal / "PySide6/plugins"
            for rel in package_windows.ALLOWED_QT_PLUGINS:
                plugin = plugins / rel
                plugin.parent.mkdir(parents=True, exist_ok=True)
                plugin.write_bytes(b"dll")
            libusb = internal / "libusb_package/libusb-1.0.dll"
            libusb.parent.mkdir(parents=True, exist_ok=True)
            libusb.write_bytes(b"dll")
            bridge = internal / "nulz/transport" / package_windows.J2534_BRIDGE_EXE_NAME
            bridge.parent.mkdir(parents=True, exist_ok=True)
            pe32 = bytearray(0x90)
            pe32[0:2] = b"MZ"
            struct.pack_into("<I", pe32, 0x3C, 0x80)
            pe32[0x80:0x84] = b"PE\x00\x00"
            struct.pack_into("<H", pe32, 0x84, 0x014C)
            bridge.write_bytes(bytes(pe32))

            exe = package_windows.validate_bundle(app_dir)
            self.assertEqual(exe, (app_dir / package_windows.APP_EXE_NAME).resolve())

            bridge.unlink()
            with self.assertRaisesRegex(RuntimeError, "missing bundled 32-bit J2534 bridge"):
                package_windows.validate_bundle(app_dir)
            pe64 = bytearray(pe32)
            struct.pack_into("<H", pe64, 0x84, 0x8664)
            bridge.write_bytes(bytes(pe64))
            with self.assertRaisesRegex(RuntimeError, "must be 32-bit PE"):
                package_windows.validate_bundle(app_dir)
            bridge.write_bytes(bytes(pe32))

            libusb.unlink()
            with self.assertRaisesRegex(RuntimeError, "missing bundled libusb library"):
                package_windows.validate_bundle(app_dir)
            libusb.write_bytes(b"dll")

            extra = plugins / "imageformats/qjpeg.dll"
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.write_bytes(b"dll")
            with self.assertRaisesRegex(RuntimeError, "disallowed Qt plugins"):
                package_windows.validate_bundle(app_dir)
            extra.unlink()

            (plugins / "platforms/qwindows.dll").unlink()
            with self.assertRaisesRegex(RuntimeError, "missing required Qt plugins"):
                package_windows.validate_bundle(app_dir)

    def test_environment_differences_detect_drift(self):
        lock_text = (
            package_windows.ROOT / package_locks.TARGET_BY_NAME["windows"].lock
        ).read_text(encoding="utf-8")
        locked = {
            name: entry.version
            for name, entry in package_locks.parse_lock(lock_text).items()
        }
        self.assertEqual(package_windows.environment_differences(locked, lock_text), [])
        drifted = {**locked, "pyinstaller": "0.0.0"}
        diffs = package_windows.environment_differences(drifted, lock_text)
        self.assertTrue(any("pyinstaller 0.0.0" in item for item in diffs))

    def test_find_iscc_uses_explicit_override_or_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "ISCC.exe"
            fake.write_bytes(b"MZ")
            self.assertEqual(package_windows.find_iscc(fake), fake)
            with self.assertRaises(FileNotFoundError):
                package_windows.find_iscc(Path(directory) / "missing.exe")
        with mock.patch.object(package_windows.shutil, "which", return_value=None), \
                mock.patch.object(package_windows, "DEFAULT_ISCC_PATHS", ()), \
                mock.patch.dict(package_windows.os.environ, {"ISCC_PATH": ""}):
            with self.assertRaises(FileNotFoundError):
                package_windows.find_iscc()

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
                    ["pythonw.exe", "-m", "nulz.app", "--smoke-test"],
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
