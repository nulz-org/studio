import ast
import os
import struct
import tempfile
import unittest
from pathlib import Path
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
        self.assertIn('collect_data_files("tzdata")', spec)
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
        self.assertIn('"nulz_studio_sdk"', spec)
        self.assertIn('collect_submodules("nulz_studio_sdk")', spec)
        self.assertNotIn('"nulz.sdk"', spec)
        self.assertNotIn("packages/nulz-studio-sdk/src", spec)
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
            j2534_bridge_path=Path(r"C:\build\nulz-j2534-x86.exe"),
            version_file_path=Path(r"C:\build\_version.txt"),
        )
        ast.parse(spec_with_bridge)
        self.assertIn("nulz-j2534-x86.exe", spec_with_bridge)
        self.assertIn("nulz/transport", spec_with_bridge)
        self.assertIn("_version.txt", spec_with_bridge)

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

        script_with_icon = package_windows.render_inno_script(
            Path(r"C:\build\dist\nulz studio"),
            Path(r"C:\build\out"),
            package_windows.INSTALLER_BASENAME,
            icon_path=Path(r"C:\build\icons\nulz.ico"),
        )
        self.assertIn(r"SetupIconFile=C:\build\icons\nulz.ico", script_with_icon)
        self.assertIn(f"UninstallDisplayIcon={{app}}\\{PRODUCT_NAME}.exe", script_with_icon)

    def test_pe_icon_resource_detection_and_ico_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            # Minimal PE32+ image with a .rsrc section for RT_ICON (3) and RT_GROUP_ICON (14).
            def _make_pe(resource_ids: tuple[int, ...]) -> bytes:
                buf = bytearray(0x400)
                buf[0:2] = b"MZ"
                struct.pack_into("<I", buf, 0x3C, 0x80)
                buf[0x80:0x84] = b"PE\x00\x00"
                struct.pack_into("<H", buf, 0x84, 0x8664)  # AMD64
                struct.pack_into("<H", buf, 0x86, 1)  # NumberOfSections
                struct.pack_into("<H", buf, 0x94, 0xF0)  # SizeOfOptionalHeader
                opt = 0x98
                struct.pack_into("<H", buf, opt, 0x20B)  # PE32+
                # DataDirectory[2] (Resource Table) at opt + 112 + 16
                struct.pack_into("<II", buf, opt + 128, 0x2000, 0x100)
                sec = opt + 0xF0
                buf[sec : sec + 5] = b".rsrc"
                struct.pack_into("<IIII", buf, sec + 8, 0x100, 0x2000, 0x100, 0x200)
                rsrc = 0x200
                struct.pack_into("<HH", buf, rsrc + 12, 0, len(resource_ids))
                for idx, res_id in enumerate(resource_ids):
                    struct.pack_into("<II", buf, rsrc + 16 + idx * 8, res_id, 0x80000000)
                return bytes(buf)

            with_icon = root / "with_icon.exe"
            with_icon.write_bytes(_make_pe((3, 14)))
            self.assertTrue(package_windows.pe_has_icon_resource(with_icon))

            without_icon = root / "without_icon.exe"
            without_icon.write_bytes(_make_pe((16,)))
            self.assertFalse(package_windows.pe_has_icon_resource(without_icon))

            bad_ico = root / "bad.ico"
            bad_ico.write_bytes(b"\x00\x00\x01\x00\x01\x00" + b"\x00" * 16)
            with self.assertRaisesRegex(RuntimeError, "invalid Windows ICO header"):
                package_windows.validate_ico_file(bad_ico)

    def test_install_commands_enforce_hashes_and_no_deps(self):
        commands = package_windows.install_commands(
            Path("env/Scripts/python.exe"),
            Path("env/bootstrap-requirements.txt"),
        )
        self.assertEqual(len(commands), 3)
        bootstrap, full, sdk_cmd = commands
        for command in (bootstrap, full):
            self.assertIn("--require-hashes", command)
            self.assertIn("--no-deps", command)
            self.assertIn("--only-binary", command)
        self.assertIn("--no-build-isolation", full)
        self.assertIn("--no-binary", full)
        self.assertIn("uptime", full)
        self.assertIn("--no-deps", sdk_cmd)
        self.assertIn("--no-build-isolation", sdk_cmd)
        self.assertEqual(sdk_cmd[-1], str(package_windows.SDK_PACKAGE_DIR))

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
            version_file = internal / "nulz/_version.txt"
            version_file.parent.mkdir(parents=True, exist_ok=True)
            version_file.write_text(f"{__version__}\n", encoding="utf-8")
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

            version_file.write_text("9.9.9\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "bundled version file mismatch"):
                package_windows.validate_bundle(app_dir)
            version_file.unlink()
            with self.assertRaisesRegex(RuntimeError, "missing bundled version file"):
                package_windows.validate_bundle(app_dir)
            version_file.write_text(f"{__version__}\n", encoding="utf-8")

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

    def test_smoke_test_executable_verifies_exact_version_without_env_override(self):
        with tempfile.TemporaryDirectory() as directory:
            exe = Path(directory) / package_windows.APP_EXE_NAME
            exe.write_bytes(b"MZ")
            with (
                mock.patch.dict(os.environ, {"NULZ_VERSION": "9.9.9"}, clear=False),
                mock.patch.object(
                    package_windows.subprocess,
                    "check_output",
                    return_value=f"{package_windows.APP_EXE_NAME} {__version__}\r\n",
                ) as check_output,
                mock.patch.object(package_windows, "_run") as run,
            ):
                package_windows.smoke_test_executable(exe)

            self.assertEqual(check_output.call_count, 1)
            self.assertNotIn("NULZ_VERSION", check_output.call_args.kwargs["env"])
            self.assertEqual(run.call_count, 3)

            with (
                mock.patch.object(package_windows, "__version__", "1.0.0"),
                mock.patch.object(
                    package_windows.subprocess,
                    "check_output",
                    return_value="nulz studio.exe 1.0.0-rc.5\r\n",
                ),
                mock.patch.object(package_windows, "_run"),
                self.assertRaisesRegex(RuntimeError, "bundled app --version mismatch"),
            ):
                package_windows.smoke_test_executable(exe)

    def test_environment_differences_detect_drift(self):
        lock_text = (package_windows.ROOT / package_locks.TARGET_BY_NAME["windows"].lock).read_text(
            encoding="utf-8"
        )
        locked = {
            name: package_locks.expected_installed_version(entry)
            for name, entry in package_locks.parse_lock(lock_text).items()
        }
        sdk_ver = package_windows.sdk_expected_version()
        self.assertEqual(locked["nulz-gsusb"], "0.1.1")
        self.assertEqual(
            package_windows.environment_differences(locked, lock_text),
            [f"missing nulz-studio-sdk {sdk_ver}"],
        )
        with_sdk = {**locked, "nulz-studio-sdk": sdk_ver}
        self.assertEqual(package_windows.environment_differences(with_sdk, lock_text), [])
        drifted = {
            **with_sdk,
            "pyinstaller": "0.0.0",
            "nulz-gsusb": "0.2.0",
            "nulz-studio-sdk": "0.0.1",
        }
        diffs = package_windows.environment_differences(drifted, lock_text)
        self.assertTrue(any("pyinstaller 0.0.0" in item for item in diffs))
        self.assertIn("nulz-gsusb 0.2.0 instead of 0.1.1", diffs)
        self.assertIn(f"nulz-studio-sdk 0.0.1 instead of {sdk_ver}", diffs)

    def test_find_iscc_uses_explicit_override_or_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "ISCC.exe"
            fake.write_bytes(b"MZ")
            self.assertEqual(package_windows.find_iscc(fake), fake)
            with self.assertRaises(FileNotFoundError):
                package_windows.find_iscc(Path(directory) / "missing.exe")
        with (
            mock.patch.object(package_windows.shutil, "which", return_value=None),
            mock.patch.object(package_windows, "DEFAULT_ISCC_PATHS", ()),
            mock.patch.dict(package_windows.os.environ, {"ISCC_PATH": ""}),
            self.assertRaises(FileNotFoundError),
        ):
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
