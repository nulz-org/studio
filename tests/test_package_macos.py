import ast
import os
import plistlib
import stat
import tempfile
import unittest
import zipfile
from contextlib import chdir
from pathlib import Path
from unittest import mock

from nulz import __version__, package_macos


class MacosPackageTest(unittest.TestCase):
    @staticmethod
    def create_app(root):
        app = root / package_macos.APP_BUNDLE_NAME
        executable = app / "Contents/MacOS" / package_macos.APP_NAME
        resources = app / "Contents/Resources"
        frameworks = app / "Contents/Frameworks"
        plugins = frameworks / "PySide6/Qt/plugins"
        executable.parent.mkdir(parents=True)
        resources.mkdir(parents=True)
        frameworks.mkdir(parents=True)
        executable.write_bytes(b"#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
        for rel in package_macos.ALLOWED_QT_PLUGINS:
            plugin = plugins / rel
            plugin.parent.mkdir(parents=True, exist_ok=True)
            plugin.write_bytes(b"stub")
        libusb = frameworks / "libusb_package/libusb-1.0.dylib"
        libusb.parent.mkdir(parents=True, exist_ok=True)
        libusb.write_bytes(b"stub")
        (resources / "schema.json").write_text("{}\n", encoding="ascii")
        (frameworks / "schema.json").symlink_to("../Resources/schema.json")
        icns_chunks = bytearray()
        for tag in package_macos.REQUIRED_ICNS_OSTYPES:
            payload = b"\x89PNG\r\n\x1a\n"
            icns_chunks.extend(tag)
            icns_chunks.extend((8 + len(payload)).to_bytes(4, "big"))
            icns_chunks.extend(payload)
        (resources / f"{package_macos.PRODUCT_SLUG}.icns").write_bytes(
            b"icns" + (8 + len(icns_chunks)).to_bytes(4, "big") + bytes(icns_chunks)
        )
        with (app / "Contents/Info.plist").open("wb") as destination:
            plistlib.dump(
                {
                    "CFBundleDisplayName": package_macos.APP_NAME,
                    "CFBundleExecutable": package_macos.APP_NAME,
                    "CFBundleIconFile": f"{package_macos.PRODUCT_SLUG}.icns",
                    "CFBundleIdentifier": package_macos.BUNDLE_IDENTIFIER,
                    "CFBundleName": package_macos.APP_NAME,
                    "CFBundleShortVersionString": __version__,
                    "CFBundleVersion": __version__,
                    "LSMinimumSystemVersion": package_macos.MACOSX_DEPLOYMENT_TARGET,
                },
                destination,
            )
        return app

    def test_generated_spec_enforces_qt_plugin_allowlist_and_exclusions(self):
        spec = package_macos.render_spec(version_file_path=Path("build/_version.txt"))
        ast.parse(spec)
        self.assertIn("pyside6_library_info.collect_plugins", spec)
        self.assertIn("platforms/libqcocoa.dylib", spec)
        self.assertIn("platforms/libqoffscreen.dylib", spec)
        self.assertIn("iconengines/libqsvgicon.dylib", spec)
        self.assertIn("_version.txt", spec)
        self.assertIn("imageformats/libqsvg.dylib", spec)
        self.assertIn("tkinter", spec)
        self.assertIn("PySide6.QtQml", spec)
        self.assertIn("PySide6.QtWebEngine", spec)
        self.assertIn(package_macos.TARGET_ARCHITECTURE, spec)
        self.assertIn(package_macos.BUNDLE_IDENTIFIER, spec)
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
        self.assertIn(package_macos.MACOSX_DEPLOYMENT_TARGET, spec)
        self.assertNotIn("tzdata", spec)
        for source, destination in package_macos.DATA_FILES:
            self.assertIn(repr((str(source), destination)), spec)

    def test_pyinstaller_arguments_invoke_generated_spec(self):
        arguments = package_macos.pyinstaller_arguments(
            Path("dist"),
            Path("work"),
            Path("spec/app.spec"),
        )
        self.assertIn("--clean", arguments)
        self.assertIn("--noconfirm", arguments)
        self.assertEqual(arguments[arguments.index("--distpath") + 1], "dist")
        self.assertEqual(arguments[arguments.index("--workpath") + 1], "work")
        self.assertEqual(arguments[-1], "spec/app.spec")

    def test_qt_plugin_allowlist_accepts_exact_set_and_rejects_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.create_app(Path(directory))
            package_macos.validate_qt_plugins(app)
            extra = app / "Contents/Frameworks/PySide6/Qt/plugins/imageformats/libqgif.dylib"
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.write_bytes(b"extra")
            with self.assertRaisesRegex(RuntimeError, "unexpected=.*libqgif.dylib"):
                package_macos.validate_qt_plugins(app)
            extra.unlink()
            (app / "Contents/Frameworks/PySide6/Qt/plugins/platforms/libqoffscreen.dylib").unlink()
            with self.assertRaisesRegex(RuntimeError, "missing=.*libqoffscreen.dylib"):
                package_macos.validate_qt_plugins(app)

    def test_macho_closure_accepts_in_bundle_rpath_and_rejects_external_libs(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.create_app(Path(directory))
            executable = app / "Contents/MacOS" / package_macos.APP_NAME
            qt_lib = app / "Contents/Frameworks/QtCore"
            qt_lib.write_bytes(b"stub")
            otool_l = (
                f"{executable}:\n"
                "\t/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation "
                "(compatibility version 150.0.0, current version 1.0.0)\n"
                "\t/usr/lib/libSystem.B.dylib "
                "(compatibility version 1.0.0, current version 1.0.0)\n"
                "\t@rpath/QtCore (compatibility version 6.0.0, current version 6.11.3)\n"
            )
            otool_rpaths = (
                "Load command 12\n"
                "          cmd LC_RPATH\n"
                "      cmdsize 40\n"
                "         path @executable_path/../Frameworks (offset 12)\n"
            )
            deps = package_macos.parse_otool_dependencies(otool_l)
            rpaths = package_macos.parse_otool_rpaths(otool_rpaths)
            self.assertEqual(rpaths, ["@executable_path/../Frameworks"])
            problems = package_macos.check_macho_dependencies(
                executable,
                app_bundle=app,
                executable_dir=executable.parent,
                dependencies=deps,
                rpaths=rpaths,
            )
            self.assertEqual(problems, [])

            bad_deps = [*deps, "/opt/homebrew/lib/libfoo.dylib", "@rpath/MissingQt"]
            bad_problems = package_macos.check_macho_dependencies(
                executable,
                app_bundle=app,
                executable_dir=executable.parent,
                dependencies=bad_deps,
                rpaths=rpaths,
            )
            self.assertEqual(len(bad_problems), 2)
            self.assertIn("non-system absolute dependency", bad_problems[0])
            self.assertIn("unresolved @rpath dependency", bad_problems[1])

    def test_the_build_environment_installs_the_lock_without_resolving(self):
        bootstrap, lock, sdk_cmd = package_macos.install_commands(
            Path("env/bin/python"), Path("env/bootstrap-requirements.txt")
        )
        for command in (bootstrap, lock):
            self.assertEqual(command[:3], ("uv", "pip", "install"))
            self.assertIn("--require-hashes", command)
            self.assertIn("--no-deps", command)
            self.assertEqual(command[command.index("--only-binary") + 1], ":all:")
            self.assertEqual(command[command.index("--python") + 1], "env/bin/python")
        self.assertEqual(bootstrap[-2:], ("-r", "env/bootstrap-requirements.txt"))
        self.assertIn("--no-build-isolation", lock)
        self.assertEqual(lock[lock.index("--no-binary") + 1], "uptime")
        self.assertEqual(
            lock[-2:],
            ("-r", str(package_macos.ROOT / package_macos.LOCK_TARGET.lock)),
        )
        self.assertEqual(sdk_cmd[:3], ("uv", "pip", "install"))
        self.assertIn("--no-deps", sdk_cmd)
        self.assertIn("--no-build-isolation", sdk_cmd)
        self.assertEqual(sdk_cmd[-1], str(package_macos.SDK_PACKAGE_DIR))

    def test_the_build_environment_must_match_the_lock(self):
        hash_ = "--hash=sha256:" + "a" * 64
        wheel_url = "https://github.com/nulz-org/gs-usb/releases/download/v0.1.0/nulz_gsusb-0.1.0-py3-none-any.whl"
        lock = (
            f"altgraph==0.17.5 {hash_}\n"
            f"nulz-gsusb @ {wheel_url} {hash_}\n"
            f"pyinstaller==6.21.0 {hash_}\n"
            f"uptime==3.0.1 {hash_}\n"
        )
        sdk_ver = package_macos.sdk_expected_version()
        installed = {
            "altgraph": "0.17.5",
            "nulz-gsusb": "0.1.0",
            "nulz-studio-sdk": sdk_ver,
            "pyinstaller": "6.21.0",
            "uptime": "3.0.1",
        }
        self.assertEqual(package_macos.environment_differences(installed, lock), [])
        installed = {
            "nulz-gsusb": "0.2.0",
            "nulz-studio-sdk": "0.0.1",
            "pyinstaller": "6.20.0",
            "uptime": "3.0.1",
            "pip": "26.2.2",
        }
        self.assertEqual(
            package_macos.environment_differences(installed, lock),
            [
                "missing altgraph 0.17.5",
                "nulz-gsusb 0.2.0 instead of 0.1.0",
                f"nulz-studio-sdk 0.0.1 instead of {sdk_ver}",
                "unlocked pip 26.2.2",
                "pyinstaller 6.20.0 instead of 6.21.0",
            ],
        )

    def test_preparing_an_environment_never_removes_another_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "build"
            target.mkdir()
            (target / "keep.txt").write_text("keep\n", encoding="ascii")
            with (
                mock.patch.object(package_macos, "_run") as run,
                self.assertRaises(FileExistsError),
            ):
                package_macos.prepare_environment(target)
            run.assert_not_called()
            self.assertTrue((target / "keep.txt").is_file())

    def test_the_bundle_carries_the_plugin_catalog_and_sdk_docs(self):
        self.assertEqual(
            [
                source.relative_to(package_macos.ROOT).as_posix()
                for source, _ in package_macos.DATA_FILES
            ],
            [
                "nulz/plugins/plugin-catalog.json",
                "nulz/plugins/SDK.md",
            ],
        )
        # The frozen modules find each file at its repository path.
        for source, destination in package_macos.DATA_FILES:
            self.assertEqual(destination, source.parent.relative_to(package_macos.ROOT).as_posix())

    def test_archive_preserves_bundle_modes_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = self.create_app(root)
            output = root / "dashboard.zip"
            package_macos.archive_app(app, output)
            first_package = output.read_bytes()
            package_macos.archive_app(app, output)
            self.assertEqual(output.read_bytes(), first_package)

            with zipfile.ZipFile(output) as archive:
                prefix = package_macos.APP_BUNDLE_NAME + "/"
                executable_name = prefix + "Contents/MacOS/" + package_macos.APP_NAME
                symlink_name = prefix + "Contents/Frameworks/schema.json"
                self.assertEqual(archive.testzip(), None)
                executable_mode = archive.getinfo(executable_name).external_attr >> 16
                self.assertTrue(executable_mode & 0o111)
                symlink_mode = archive.getinfo(symlink_name).external_attr >> 16
                self.assertTrue(stat.S_ISLNK(symlink_mode))
                self.assertEqual(
                    archive.read(symlink_name),
                    b"../Resources/schema.json",
                )
                self.assertEqual(
                    archive.read(prefix + "Contents/Resources/schema.json"),
                    b"{}\n",
                )

    def test_bundle_metadata_uses_generic_product_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.create_app(Path(directory))
            package_macos._set_bundle_metadata(app)
            with (app / "Contents/Info.plist").open("rb") as source:
                info = plistlib.load(source)

        self.assertEqual(info["CFBundleDisplayName"], package_macos.APP_NAME)
        self.assertEqual(info["CFBundleExecutable"], package_macos.APP_NAME)
        self.assertEqual(info["CFBundleName"], package_macos.APP_NAME)
        self.assertEqual(
            info["CFBundleIdentifier"],
            package_macos.BUNDLE_IDENTIFIER,
        )
        self.assertEqual(
            info["LSMinimumSystemVersion"],
            package_macos.MACOSX_DEPLOYMENT_TARGET,
        )

    def test_validation_runs_offscreen_and_optional_native_smoke_tests(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.create_app(Path(directory))
            relative = Path(app.name)
            expected_executable = (app / "Contents/MacOS" / package_macos.APP_NAME).resolve()

            def _fake_check_output(cmd, **_kwargs):
                if cmd[0] == "lipo":
                    return "arm64"
                if "--version" in cmd:
                    return f"nulz {__version__}\n"
                raise AssertionError(f"unexpected check_output call: {cmd!r}")

            with (
                chdir(directory),
                mock.patch.dict(os.environ, {"NULZ_VERSION": "9.9.9"}, clear=False),
                mock.patch.object(
                    package_macos.subprocess,
                    "check_output",
                    side_effect=_fake_check_output,
                ) as check_output,
                mock.patch.object(package_macos, "_run") as run,
            ):
                package_macos._validate_app(
                    relative,
                    run_smoke_test=True,
                    run_native_smoke=True,
                )

        version_calls = [c for c in check_output.call_args_list if "--version" in c.args[0]]
        self.assertEqual(len(version_calls), 1)
        self.assertNotIn("NULZ_VERSION", version_calls[0].kwargs["env"])

        calls = run.call_args_list
        self.assertEqual(calls[0].args[0][0], "codesign")
        driver_check = calls[1].args[0]
        self.assertEqual(Path(driver_check[0]), expected_executable)
        self.assertEqual(driver_check[-1], "--pcan-driver-check")

        offscreen_call = calls[2]
        self.assertEqual(
            offscreen_call.args[0][1:],
            ("--smoke-test", "--expect-qpa", "offscreen"),
        )
        self.assertEqual(offscreen_call.kwargs["env"]["QT_QPA_PLATFORM"], "offscreen")

        native_call = calls[3]
        self.assertEqual(
            native_call.args[0][1:],
            ("--smoke-test", "--expect-qpa", "cocoa"),
        )
        self.assertNotIn("QT_QPA_PLATFORM", native_call.kwargs["env"])

        # Substring matches such as "1.0.0-rc.5" must not pass when expecting "1.0.0".
        with tempfile.TemporaryDirectory() as directory:
            app = self.create_app(Path(directory))
            with (
                mock.patch.object(package_macos, "__version__", "1.0.0"),
                mock.patch.object(
                    package_macos.subprocess,
                    "check_output",
                    side_effect=lambda cmd, **_kw: (
                        "arm64" if cmd[0] == "lipo" else "nulz studio 1.0.0-rc.5\n"
                    ),
                ),
                mock.patch.object(package_macos, "_run"),
            ):
                package_macos._set_bundle_metadata(app)
                with self.assertRaisesRegex(RuntimeError, "bundled app --version mismatch"):
                    package_macos._validate_app(app, run_smoke_test=False)

    def test_replace_app_preserves_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.create_app(root / "source")
            destination = root / "output" / package_macos.APP_BUNDLE_NAME
            destination.parent.mkdir()
            package_macos._replace_app(source, destination)
            link = destination / "Contents/Frameworks/schema.json"
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.readlink(), Path("../Resources/schema.json"))

    def test_replace_app_validates_staging_before_replacing_existing_app(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.create_app(root / "source")
            destination = self.create_app(root / "destination")
            marker = destination / "Contents/Resources/existing.txt"
            marker.write_text("preserve", encoding="ascii")
            validated = []

            def reject(staging):
                validated.append(staging)
                raise RuntimeError("invalid copy")

            with self.assertRaisesRegex(RuntimeError, "invalid copy"):
                package_macos._replace_app(
                    source,
                    destination,
                    validate=reject,
                )

            self.assertEqual(marker.read_text(encoding="ascii"), "preserve")
            self.assertEqual(validated[0].suffix, ".app")
            self.assertFalse(
                destination.with_name(f"{destination.stem}.staging{destination.suffix}").exists()
            )

    def test_bundle_icon_validation_rejects_missing_stock_and_legacy_icons(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.create_app(Path(directory))
            with (app / "Contents/Info.plist").open("rb") as source:
                info = plistlib.load(source)
            package_macos.validate_bundle_icon(app, info)

            # Reject stock PyInstaller icon left in Resources even if Info.plist points elsewhere.
            stock = app / "Contents/Resources/icon-windowed.icns"
            stock.write_bytes(b"icns")
            with self.assertRaisesRegex(RuntimeError, "forbidden stock PyInstaller icon"):
                package_macos.validate_bundle_icon(app, info)
            stock.unlink()

            # Reject missing CFBundleIconFile.
            no_icon_info = {k: v for k, v in info.items() if k != "CFBundleIconFile"}
            with self.assertRaisesRegex(RuntimeError, "missing CFBundleIconFile"):
                package_macos.validate_bundle_icon(app, no_icon_info)

            # Reject legacy icp4 chunk in ICNS.
            bad_icns = bytearray(b"icns")
            chunks = bytearray()
            for tag in (*package_macos.REQUIRED_ICNS_OSTYPES, b"icp4"):
                chunks.extend(tag)
                chunks.extend((12).to_bytes(4, "big"))
                chunks.extend(b"1234")
            bad_icns.extend((8 + len(chunks)).to_bytes(4, "big"))
            bad_icns.extend(chunks)
            (app / "Contents/Resources" / f"{package_macos.PRODUCT_SLUG}.icns").write_bytes(
                bytes(bad_icns)
            )
            with self.assertRaisesRegex(RuntimeError, "legacy OSTypes"):
                package_macos.validate_bundle_icon(app, info)

    def test_archive_and_application_outputs_must_differ(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "same-output"
            with self.assertRaisesRegex(ValueError, "outputs must differ"):
                package_macos.build_package(output, app_output=output)


if __name__ == "__main__":
    unittest.main()
