"""Unit tests for updater safety checks, verification, and install handoff."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

from nulz import PRODUCT_NAME, PRODUCT_SLUG, updater
from tests._updater_helpers import (
    _FakeHttpResponse,
    _FakeOpener,
    _make_macos_zip,
)


class SafetyAndInstallHandoffTest(unittest.TestCase):
    def test_background_check_and_install_safety_gates(self) -> None:
        clean = updater.InstallSafetyState()
        self.assertTrue(
            updater.should_run_background_check(
                auto_check_updates=True,
                smoke_test=False,
                safety=clean,
                qpa_platform="cocoa",
            )
        )
        self.assertFalse(
            updater.should_run_background_check(
                auto_check_updates=True,
                smoke_test=True,
                safety=clean,
                qpa_platform="cocoa",
            )
        )
        self.assertFalse(
            updater.should_run_background_check(
                auto_check_updates=False,
                smoke_test=False,
                safety=clean,
                qpa_platform="cocoa",
            )
        )
        self.assertFalse(
            updater.should_run_background_check(
                auto_check_updates=True,
                smoke_test=False,
                safety=clean,
                qpa_platform="offscreen",
            )
        )
        for blocked in (
            updater.InstallSafetyState(recording=True),
            updater.InstallSafetyState(flashing=True),
            updater.InstallSafetyState(live_connected=True),
        ):
            self.assertFalse(
                updater.should_run_background_check(
                    auto_check_updates=True,
                    smoke_test=False,
                    safety=blocked,
                    qpa_platform="cocoa",
                )
            )
            self.assertTrue(updater.check_install_safety(blocked))

    def test_launch_verified_update_enforces_safety_and_toctou_reverification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe_path = root / f"{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe"
            exe_path.write_bytes(b"MZ-verified-installer")
            digest = hashlib.sha256(exe_path.read_bytes()).hexdigest()
            rel = updater.ReleaseInfo(
                tag_name="v15.0.0",
                name="v15.0.0",
                version="15.0.0",
                semver=updater.parse_semver("15.0.0"),
                prerelease=False,
                published_at="",
                html_url="",
                body="",
                platform_asset=updater.ReleaseAsset(
                    name=exe_path.name,
                    download_url=f"https://github.com/nulz-org/studio/releases/download/v15.0.0/{exe_path.name}",
                    size=exe_path.stat().st_size,
                ),
                checksums_asset=None,
            )
            assert rel.platform_asset is not None
            dl = updater.VerifiedDownload(
                release=rel,
                asset=rel.platform_asset,
                path=exe_path,
                sha256=digest,
                size=exe_path.stat().st_size,
            )
            spawned: list[list[str]] = []

            # Blocked while recording or flashing.
            for unsafe in (
                updater.InstallSafetyState(recording=True),
                updater.InstallSafetyState(flashing=True),
                updater.InstallSafetyState(live_connected=True),
            ):
                with self.assertRaises(updater.UnsafeInstallError):
                    updater.launch_verified_update(
                        dl,
                        safety=unsafe,
                        sys_platform="win32",
                        packaged=True,
                        popen_fn=lambda cmd, **_kw: spawned.append(list(cmd)),
                    )
            self.assertEqual(spawned, [])

            # Windows packaged launch passes clean in-place Inno Setup flags.
            fake_install_exe = root / "installed" / f"{PRODUCT_NAME}.exe"
            fake_install_exe.parent.mkdir()
            fake_install_exe.write_bytes(b"MZ")
            outcome = updater.launch_verified_update(
                dl,
                safety=updater.InstallSafetyState(),
                sys_platform="win32",
                packaged=True,
                executable=fake_install_exe,
                popen_fn=lambda cmd, **_kw: spawned.append(list(cmd)),
            )
            self.assertTrue(outcome.should_quit)
            self.assertEqual(len(spawned), 1)
            self.assertIn("/CLOSEAPPLICATIONS", spawned[0])
            self.assertIn("/SP-", spawned[0])
            self.assertIn(f"/DIR={fake_install_exe.parent.resolve()}", spawned[0])

            # Windows privilege flags follow install directory location.
            pf_cmd = updater.plan_windows_installer_command(
                dl,
                install_dir=root / "ProgramFiles" / PRODUCT_NAME,
                environ={"ProgramFiles": str(root / "ProgramFiles")},
            )
            self.assertIn("/ALLUSERS", pf_cmd)
            user_cmd = updater.plan_windows_installer_command(
                dl,
                install_dir=root / "LocalAppData" / PRODUCT_NAME,
                environ={"LOCALAPPDATA": str(root / "LocalAppData")},
            )
            self.assertIn("/CURRENTUSER", user_cmd)

            # Windows source checkout (packaged=False) reveals in Explorer instead of running .exe.
            src_spawned: list[list[str]] = []
            src_out = updater.launch_verified_update(
                dl,
                safety=updater.InstallSafetyState(),
                sys_platform="win32",
                packaged=False,
                popen_fn=lambda cmd, **_kw: src_spawned.append(list(cmd)),
            )
            self.assertFalse(src_out.should_quit)
            self.assertEqual(src_spawned[0][0], "explorer.exe")
            self.assertTrue(src_spawned[0][1].startswith("/select,"))

            # TOCTOU tamper after download fails closed before execution.
            exe_path.write_bytes(b"MZ-TAMPERED")
            with self.assertRaises(updater.ChecksumError):
                updater.launch_verified_update(
                    dl,
                    safety=updater.InstallSafetyState(),
                    sys_platform="win32",
                    packaged=True,
                    executable=fake_install_exe,
                    popen_fn=lambda cmd, **_kw: spawned.append(list(cmd)),
                )
            self.assertEqual(len(spawned), 1)

    def test_macos_zip_validation_rejects_zip_slip_and_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slip_zip = root / "slip.zip"
            _make_macos_zip(
                slip_zip,
                extra_entries=(("../evil.txt", b"boom", stat.S_IFREG | 0o644),),
            )
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(slip_zip)

            symlink_zip = root / "symlink_escape.zip"
            _make_macos_zip(
                symlink_zip,
                extra_entries=(
                    (
                        f"{PRODUCT_NAME}.app/Contents/Resources/escape",
                        b"../../../../etc/passwd",
                        stat.S_IFLNK | 0o777,
                    ),
                ),
            )
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(symlink_zip)

            # Chained symlinks escaping via s1 -> ../.. and s2 -> s1/..
            chain_zip = root / "chain_escape.zip"
            _make_macos_zip(
                chain_zip,
                extra_entries=(
                    (f"{PRODUCT_NAME}.app/Contents/Resources/s1", b"../..", stat.S_IFLNK | 0o777),
                    (f"{PRODUCT_NAME}.app/Contents/Resources/s2", b"s1/..", stat.S_IFLNK | 0o777),
                ),
            )
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(chain_zip)

            # Entry traversing through a directory symlink inside the archive.
            traverse_zip = root / "traverse_escape.zip"
            _make_macos_zip(
                traverse_zip,
                extra_entries=(
                    (f"{PRODUCT_NAME}.app/Contents/sub", b"..", stat.S_IFLNK | 0o777),
                    (f"{PRODUCT_NAME}.app/Contents/sub/link2", b"../..", stat.S_IFLNK | 0o777),
                ),
            )
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(traverse_zip)

            # Case-colliding duplicate entries and FIFO special file.
            dup_zip = root / "dup.zip"
            _make_macos_zip(
                dup_zip,
                extra_entries=(
                    (f"{PRODUCT_NAME}.app/Contents/info.plist", b"dup", stat.S_IFREG | 0o644),
                ),
            )
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(dup_zip)

            fifo_zip = root / "fifo.zip"
            _make_macos_zip(
                fifo_zip,
                extra_entries=(
                    (f"{PRODUCT_NAME}.app/Contents/Resources/pipe", b"", stat.S_IFIFO | 0o644),
                ),
            )
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(fifo_zip)

            # Corrupt zip raises UpdateError (not raw zipfile.BadZipFile).
            corrupt_zip = root / "corrupt.zip"
            corrupt_zip.write_bytes(b"not a zip")
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(corrupt_zip)

    @unittest.skipIf(sys.platform == "win32", "POSIX shell script test runs on macOS/Linux")
    def test_macos_staging_script_replaces_atomically_and_rolls_back_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_app = root / f"{PRODUCT_NAME}.app"
            (target_app / "Contents/MacOS").mkdir(parents=True)
            (target_app / "Contents/Resources").mkdir(parents=True)
            (target_app / "Contents/Info.plist").write_bytes(
                plistlib.dumps(
                    {
                        "CFBundleIdentifier": updater.DEFAULT_MACOS_BUNDLE_ID,
                        "CFBundleExecutable": PRODUCT_NAME,
                        "CFBundleShortVersionString": "14.9.0",
                    }
                )
            )
            (target_app / "Contents/Resources/marker.txt").write_text("v14.9.0\n", encoding="utf-8")

            zip_path = root / f"{PRODUCT_SLUG}-v15.0.0-macos-arm64.zip"
            _make_macos_zip(zip_path, version="15.0.0")
            digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
            rel = updater.ReleaseInfo(
                tag_name="v15.0.0",
                name="v15.0.0",
                version="15.0.0",
                semver=updater.parse_semver("15.0.0"),
                prerelease=False,
                published_at="",
                html_url="",
                body="",
                platform_asset=updater.ReleaseAsset(
                    name=zip_path.name,
                    download_url=f"https://github.com/nulz-org/studio/releases/download/v15.0.0/{zip_path.name}",
                    size=zip_path.stat().st_size,
                ),
                checksums_asset=None,
            )
            assert rel.platform_asset is not None
            dl = updater.VerifiedDownload(
                release=rel,
                asset=rel.platform_asset,
                path=zip_path,
                sha256=digest,
                size=zip_path.stat().st_size,
            )

            def _extract(archive: Path, out_dir: Path) -> None:
                with zipfile.ZipFile(archive, "r") as zf:
                    for info in zf.infolist():
                        dest = out_dir / info.filename
                        mode = info.external_attr >> 16
                        if stat.S_ISLNK(mode):
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.symlink_to(zf.read(info).decode("utf-8"))
                        elif info.is_dir():
                            dest.mkdir(parents=True, exist_ok=True)
                        else:
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_bytes(zf.read(info))
                            perm = mode & 0o777
                            if perm:
                                dest.chmod(perm)

            # Preserve an unrelated backup bundle and keep stage_root on target's filesystem.
            user_backup = target_app.with_name(f"{target_app.stem}.backup{target_app.suffix}")
            user_backup.mkdir()
            (user_backup / "keep.txt").write_text("user-copy", encoding="utf-8")

            # Use a child process that exits immediately so the helper script doesn't wait 30s.
            exited = subprocess.Popen([sys.executable, "-c", "pass"])
            exited.wait()
            apply_log = root / "apply.log"
            script_path = updater.stage_macos_zip_update(
                dl,
                target_app,
                parent_pid=exited.pid,
                verify_codesign=True,
                extractor=_extract,
                codesign_runner=lambda _cmd: None,
                relaunch=False,
                log_path=apply_log,
            )
            self.assertEqual(script_path.parent.parent, target_app.parent.resolve())
            res = subprocess.run(
                ["/bin/sh", str(script_path)],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(
                (target_app / "Contents/Resources/marker.txt").read_text(encoding="utf-8"),
                "v15.0.0\n",
            )
            self.assertTrue((user_backup / "keep.txt").is_file())
            self.assertFalse(script_path.parent.exists())

            # Rollback safety: if a partial TARGET directory was left behind by a failed mv,
            # rollback deletes TARGET, restores BACKUP, logs the failure, and cleans STAGE_ROOT.
            rollback_stage = root / "rollback_stage"
            rollback_stage.mkdir()
            missing_staged = rollback_stage / "missing.app"
            rb_script = rollback_stage / "rb.sh"
            rb_log = root / "rollback.log"
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            mv_wrapper = fake_bin / "mv"
            mv_wrapper.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "--" ]; then shift; fi\n'
                f'if [ "$1" = "{missing_staged}" ]; then mkdir -p "$2/partial"; exit 1; fi\n'
                'exec /bin/mv -- "$@"\n',
                encoding="utf-8",
            )
            mv_wrapper.chmod(0o755)
            missing_staged.mkdir()
            rb_backup = target_app.with_name(f".{target_app.stem}.rb_backup{target_app.suffix}")
            rb_script.write_text(
                updater.render_macos_replace_script(
                    parent_pid=exited.pid,
                    staged_app=missing_staged,
                    target_app=target_app,
                    stage_root=rollback_stage,
                    backup_app=rb_backup,
                    relaunch=False,
                    path_env=f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
                    log_path=rb_log,
                ),
                encoding="utf-8",
            )
            rb_script.chmod(0o700)
            rb_res = subprocess.run(
                ["/bin/sh", str(rb_script)],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(rb_res.returncode, 0)
            # Original v15.0.0 bundle must be restored intact without nesting backup inside partial!
            self.assertTrue(target_app.is_dir())
            self.assertEqual(
                (target_app / "Contents/Resources/marker.txt").read_text(encoding="utf-8"),
                "v15.0.0\n",
            )
            self.assertFalse((target_app / "partial").exists())
            self.assertFalse(rb_backup.exists())
            self.assertFalse(rollback_stage.exists())
            self.assertIn("rolled back", rb_log.read_text(encoding="utf-8").lower())

    def test_macos_zip_validation_blocks_case_nfd_symlinks_raw_dots_and_bad_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Valid realistic .framework relative symlink chain inside .app must PASS.
            valid_fw = root / "valid-fw.zip"
            with zipfile.ZipFile(valid_fw, "w") as zf:
                zf.writestr("App.app/Contents/Info.plist", b"<plist/>")
                zf.writestr(
                    "App.app/Contents/Frameworks/QtCore.framework/Versions/A/QtCore", b"bin"
                )
                cur = zipfile.ZipInfo(
                    "App.app/Contents/Frameworks/QtCore.framework/Versions/Current"
                )
                cur.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(cur, "A")
                top = zipfile.ZipInfo("App.app/Contents/Frameworks/QtCore.framework/QtCore")
                top.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(top, "Versions/Current/QtCore")
            self.assertEqual(updater.validate_macos_zip_archive(valid_fw), "App.app")

            # 2. Case-insensitive symlink traversal bypass
            # (Contents/A -> .. + Contents/a/B -> ../..).
            case_trav = root / "case-trav.zip"
            with zipfile.ZipFile(case_trav, "w") as zf:
                l1 = zipfile.ZipInfo("App.app/Contents/A")
                l1.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(l1, "..")
                l2 = zipfile.ZipInfo("App.app/Contents/a/B")
                l2.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(l2, "../..")
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(case_trav)

            # 3. Case-insensitive symlink cycle (Contents/a -> B, Contents/b -> A).
            case_loop = root / "case-loop.zip"
            with zipfile.ZipFile(case_loop, "w") as zf:
                l1 = zipfile.ZipInfo("App.app/Contents/a")
                l1.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(l1, "B")
                l2 = zipfile.ZipInfo("App.app/Contents/b")
                l2.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(l2, "A")
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(case_loop)

            # 4. Unicode NFC/NFD colliding paths.
            nfd_zip = root / "nfd.zip"
            with zipfile.ZipFile(nfd_zip, "w") as zf:
                zf.writestr("App.app/Contents/caf\u00e9", b"1")
                zf.writestr("App.app/Contents/cafe\u0301", b"2")
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(nfd_zip)

            # 5. Raw dot / double-slash components & non-dir trailing slash.
            for bad_name in ("App.app/./Contents/Info.plist", "App.app//Contents/Info.plist"):
                bad_dot = root / f"bad-{abs(hash(bad_name))}.zip"
                with zipfile.ZipFile(bad_dot, "w") as zf:
                    zf.writestr(bad_name, b"x")
                with self.assertRaises(updater.UpdateError):
                    updater.validate_macos_zip_archive(bad_dot)

            bad_slash = root / "bad-slash.zip"
            with zipfile.ZipFile(bad_slash, "w") as zf:
                info = zipfile.ZipInfo("App.app/Contents/file/")
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                zf.writestr(info, b"x")
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(bad_slash)

            # 6. Setuid file and unreadable (0o555 / 0o000) directory modes rejected.
            suid_zip = root / "suid.zip"
            with zipfile.ZipFile(suid_zip, "w") as zf:
                info = zipfile.ZipInfo("App.app/Contents/MacOS/tool")
                info.external_attr = (stat.S_IFREG | 0o4755) << 16
                zf.writestr(info, b"x")
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(suid_zip)

            ro_dir_zip = root / "ro-dir.zip"
            with zipfile.ZipFile(ro_dir_zip, "w") as zf:
                info = zipfile.ZipInfo("App.app/Contents/Locked/")
                info.external_attr = (stat.S_IFDIR | 0o555) << 16
                zf.writestr(info, b"")
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(ro_dir_zip)

            # 6b. Setuid bits and restrictive trailing-dir modes with file_type == 0 rejected too.
            suid_no_type = root / "suid-notype.zip"
            with zipfile.ZipFile(suid_no_type, "w") as zf:
                info = zipfile.ZipInfo("App.app/Contents/MacOS/tool")
                info.external_attr = 0o4755 << 16
                zf.writestr(info, b"x")
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(suid_no_type)

            ro_dir_no_type = root / "ro-dir-notype.zip"
            with zipfile.ZipFile(ro_dir_no_type, "w") as zf:
                info = zipfile.ZipInfo("App.app/Contents/Locked/")
                info.external_attr = 0o0555 << 16
                zf.writestr(info, b"")
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(ro_dir_no_type)

    def test_extracted_tree_onerror_rmtree_force_and_subprocess_timeouts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # _rmtree_force removes 0o555 and 0o000 trees without altering parent mode.
            parent_dir = root / "apps_parent"
            parent_dir.mkdir()
            if os.name == "posix":
                parent_dir.chmod(0o755)
            ro_root = parent_dir / "ro_stage"
            nested = ro_root / "sub"
            nested_zero = ro_root / "zero_dir" / "deep"
            nested.mkdir(parents=True)
            nested_zero.mkdir(parents=True)
            f = nested / "file.txt"
            f.write_text("hi", encoding="utf-8")
            (nested_zero / "secret.txt").write_text("locked", encoding="utf-8")
            if os.name == "posix":
                f.chmod(0o444)
                nested.chmod(0o555)
                nested_zero.chmod(0o000)
                nested_zero.parent.chmod(0o000)
            updater._rmtree_force(ro_root)
            self.assertFalse(ro_root.exists())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(parent_dir.stat().st_mode), 0o755)

            # macOS replace script survives an unwritable/missing log_path and never follows
            # a symlink log_path.
            if os.name == "posix":
                exited = subprocess.Popen([sys.executable, "-c", "pass"])
                exited.wait()
                for log_case in ("missing_dir", "symlink_log"):
                    with self.subTest(macos_log_case=log_case):
                        case_dir = root / f"log_{log_case}"
                        case_dir.mkdir()
                        tgt = case_dir / "Demo.app"
                        (tgt / "Contents").mkdir(parents=True)
                        (tgt / "Contents" / "v.txt").write_text("old", encoding="utf-8")
                        stg_root = case_dir / ".stage"
                        stg_app = stg_root / "Demo.app"
                        (stg_app / "Contents").mkdir(parents=True)
                        (stg_app / "Contents" / "v.txt").write_text("new", encoding="utf-8")
                        sentinel = case_dir / "sentinel.txt"
                        sentinel.write_text("untouched", encoding="utf-8")
                        if log_case == "missing_dir":
                            bad_log = case_dir / "does_not_exist_dir" / "apply.log"
                        else:
                            bad_log = case_dir / "symlink.log"
                            bad_log.symlink_to(sentinel)
                        sc = stg_root / "apply.sh"
                        sc.write_text(
                            updater.render_macos_replace_script(
                                parent_pid=exited.pid,
                                staged_app=stg_app,
                                target_app=tgt,
                                stage_root=stg_root,
                                relaunch=False,
                                log_path=bad_log,
                            ),
                            encoding="utf-8",
                        )
                        sc.chmod(0o700)
                        run_res = subprocess.run(
                            ["/bin/sh", str(sc)],
                            check=False,
                            capture_output=True,
                            text=True,
                            timeout=15,
                        )
                        self.assertEqual(run_res.returncode, 0, msg=run_res.stderr)
                        self.assertEqual(
                            (tgt / "Contents" / "v.txt").read_text(encoding="utf-8"), "new"
                        )
                        self.assertFalse(stg_root.exists())
                        self.assertEqual(sentinel.read_text(encoding="utf-8"), "untouched")

            # _validate_extracted_tree raises UpdateError on unreadable directory (when non-root).
            if os.name == "posix" and os.geteuid() != 0:
                app_dir = root / "Locked.app"
                locked = app_dir / "Contents" / "Secret"
                locked.mkdir(parents=True)
                (locked / "hidden").write_text("x", encoding="utf-8")
                locked.chmod(0o000)
                try:
                    with self.assertRaises(updater.UpdateError):
                        updater._validate_extracted_tree(app_dir)
                finally:
                    locked.chmod(0o700)

            # codesign TimeoutExpired is wrapped in UpdateError.
            ok_app = root / "Ok.app"
            (ok_app / "Contents" / "MacOS").mkdir(parents=True)
            exe = ok_app / "Contents" / "MacOS" / "App"
            exe.write_bytes(b"#!/bin/sh\n")
            exe.chmod(0o755)
            with (ok_app / "Contents" / "Info.plist").open("wb") as handle:
                plistlib.dump(
                    {
                        "CFBundleIdentifier": "com.example.ok",
                        "CFBundleShortVersionString": "15.0.0",
                        "CFBundleExecutable": "App",
                    },
                    handle,
                )
            with (
                mock.patch(
                    "nulz.updater.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(cmd="codesign", timeout=30),
                ),
                self.assertRaises(updater.UpdateError),
            ):
                updater.validate_staged_macos_app(
                    ok_app,
                    expected_version="15.0.0",
                    expected_bundle_id="com.example.ok",
                    verify_codesign=True,
                )

    def test_download_truncated_content_length_disk_error_rate_limit_and_links(self) -> None:
        # 1. Truncated Content-Length must raise NetworkUpdateError (not ChecksumError).
        full_payload = b"0123456789abcdef"
        sha = hashlib.sha256(full_payload).hexdigest()
        sums_url = "https://github.com/nulz-org/studio/releases/download/v15.0.0/SHA256SUMS.txt"
        bin_url = f"https://github.com/nulz-org/studio/releases/download/v15.0.0/{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe"
        sums_text = f"{sha}  {PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe\n".encode()

        routes = {
            sums_url: _FakeHttpResponse(sums_text),
            bin_url: _FakeHttpResponse(
                full_payload[:5], headers={"Content-Length": str(len(full_payload))}
            ),
        }
        client = updater.UpdateClient(
            repo="nulz-org/studio",
            current_version="14.9.1",
            platform_target=updater.PlatformTarget("windows", "x64", True, "Windows x64"),
            opener_factory=lambda _fn: _FakeOpener(routes),
        )
        rel = updater.ReleaseInfo(
            tag_name="v15.0.0",
            version="15.0.0",
            semver=updater.parse_semver("15.0.0"),
            name="v15.0.0",
            body="",
            html_url="https://github.com/nulz-org/studio/releases/tag/v15.0.0",
            published_at="2026-04-01T00:00:00Z",
            prerelease=False,
            platform_asset=updater.ReleaseAsset(
                name=f"{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe",
                download_url=bin_url,
                size=len(full_payload),
            ),
            checksums_asset=updater.ReleaseAsset(
                name="SHA256SUMS.txt",
                download_url=sums_url,
                size=len(sums_text),
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(updater.NetworkUpdateError) as ctx:
                client.download_and_verify(rel, staging_root=Path(tmp))
            self.assertIn("Incomplete download", str(ctx.exception))

        # 1b. Local disk write OSError raises UpdateError (not NetworkUpdateError).
        full_routes = {
            sums_url: _FakeHttpResponse(sums_text),
            bin_url: _FakeHttpResponse(
                full_payload, headers={"Content-Length": str(len(full_payload))}
            ),
        }
        disk_client = updater.UpdateClient(
            repo="nulz-org/studio",
            current_version="14.9.1",
            platform_target=updater.PlatformTarget("windows", "x64", True, "Windows x64"),
            opener_factory=lambda _fn: _FakeOpener(full_routes),
        )

        class _FailingWriteFile:
            def __init__(self, fd: int) -> None:
                self._fd = fd

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                os.close(self._fd)

            def write(self, _data):
                raise OSError("No space left on device")

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch("nulz.updater.os.fdopen", side_effect=lambda fd, _m: _FailingWriteFile(fd)),
        ):
            with self.assertRaises(updater.UpdateError) as disk_ctx:
                disk_client.download_and_verify(rel, staging_root=Path(tmp))
            self.assertNotIsInstance(disk_ctx.exception, updater.NetworkUpdateError)
            self.assertIn("Failed to write", str(disk_ctx.exception))

        # 2. HTTP 429 is reported as rate limit and HTTPError is closed.
        closed_flag: list[bool] = []

        class _RateLimitOpener:
            def open(self, req, timeout=10.0):
                headers = http.client.HTTPMessage()
                headers["Retry-After"] = "60"
                err = urllib.error.HTTPError(
                    req.full_url,
                    429,
                    "Too Many Requests",
                    headers,
                    io.BytesIO(b""),
                )
                orig_close = err.close

                def _tracked_close():
                    closed_flag.append(True)
                    orig_close()

                err.close = _tracked_close  # type: ignore[method-assign]
                raise err

        rl_client = updater.UpdateClient(
            repo="nulz-org/studio",
            current_version="14.9.1",
            opener_factory=lambda _fn: _RateLimitOpener(),
        )
        with self.assertRaises(updater.NetworkUpdateError) as rl_ctx:
            rl_client.fetch_releases()
        self.assertIn("429", str(rl_ctx.exception))
        self.assertTrue(closed_flag)

        # 3. Relative Link header, case-insensitive rel=next, extra Link params.
        next_link = updater._extract_next_link(
            {"Link": '</repos/nulz-org/studio/releases?per_page=50&page=2>; title="p2"; REL=next'},
            base_url="https://api.github.com/repos/nulz-org/studio/releases?per_page=50",
        )
        self.assertEqual(
            next_link, "https://api.github.com/repos/nulz-org/studio/releases?per_page=50&page=2"
        )

        # 4. Cross-host redirect strips Cookie and respects trailing dot.
        handler = updater._SafeHttpsRedirectHandler(updater.is_allowed_download_host)
        orig_req = urllib.request.Request(
            "https://github.com/nulz-org/studio/releases/download/v15/app.exe",
            headers={"Authorization": "Bearer secret", "Cookie": "session=1"},
        )
        redir_req = handler.redirect_request(
            orig_req,
            None,
            302,
            "Found",
            http.client.HTTPMessage(),
            "https://objects.githubusercontent.com/blob/app.exe",
        )
        self.assertIsNotNone(redir_req)
        assert redir_req is not None
        self.assertFalse(redir_req.has_header("Authorization"))
        self.assertFalse(redir_req.has_header("Cookie"))

        # 5. ProgramW6432 triggers /ALLUSERS on Windows; versions_equal strips only a single 'v'.
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "setup.exe"
            fake_exe.write_bytes(b"mz")
            assert rel.platform_asset is not None
            fake_dl = updater.VerifiedDownload(
                release=rel,
                asset=rel.platform_asset,
                path=fake_exe,
                sha256="a" * 64,
                size=2,
            )
            pf64 = Path(tmp) / "ProgramW6432"
            inst_dir = pf64 / PRODUCT_NAME
            inst_dir.mkdir(parents=True)
            cmd = updater.plan_windows_installer_command(
                fake_dl,
                install_dir=inst_dir,
                environ={"ProgramW6432": str(pf64)},
            )
            self.assertIn("/ALLUSERS", cmd)

        self.assertFalse(updater.versions_equal("vv15.0.0", "15.0.0"))
        self.assertTrue(updater.versions_equal("v15.0.0", "15.0.0"))
        self.assertIsInstance(updater._published_sort_key("1900-01-01T00:00:00Z"), float)

    def test_extract_changelog_markdown_strips_build_and_artifacts_boilerplate(self) -> None:
        ci_body = (
            "Build from commit `7b62e358f626b4718413aa4f1cae6e0fed908852`.\r\n\r\n"
            "Changes since `build-20261214-170343-2307e1f7`.\r\n\r\n"
            "## Fixes\r\n\r\n"
            "- **dashboard** \u2013 keep macOS File/App menu persistent across menubar "
            "rebuilds (`7b62e358f`)\r\n\r\n"
            "## Artifacts\r\n\r\n"
            "| Artifact | File | SHA-256 |\r\n"
            "| --- | --- | --- |\r\n"
            f"| macOS arm64 Dashboard v14.10.2 | "
            f"`{PRODUCT_SLUG}-v14.10.2-macos-arm64.zip` | `9fa9004` |\r\n\r\n"
            "The checksums are also available in `SHA256SUMS.txt`.\r\n"
        )
        cleaned = updater.extract_changelog_markdown(ci_body)
        self.assertEqual(
            cleaned,
            "## Fixes\n\n- **dashboard** \u2013 keep macOS File/App menu persistent "
            "across menubar rebuilds",
        )

        # Hand-written release notes and fenced code blocks remain intact.
        manual_body = (
            "## Highlights\n- Faster replay\n\n```markdown\n## Artifacts\nkeep inside fence\n```"
        )
        self.assertEqual(updater.extract_changelog_markdown(manual_body), manual_body)

        # Inline triple-backtick code span does not trap parser in fence mode, and
        # linked commit hashes strip cleanly.
        inline_and_linked = (
            "## Fixes\n"
            "- Keep ```inline``` code safe "
            "([7b62e35](https://github.com/nulz-org/studio/commit/7b62e35))\n\n"
            "## Artifacts\n"
            "| File | SHA-256 |\n"
        )
        self.assertEqual(
            updater.extract_changelog_markdown(inline_and_linked),
            "## Fixes\n- Keep ```inline``` code safe",
        )

        # Artifacts-only body produces empty string so UI hides the notes box.
        only_boilerplate = (
            "Build from commit `abc1234`.\n\n"
            "Up to 20 recent commits.\n\n"
            "## Artifacts\n\n| File | SHA-256 |\n"
        )
        self.assertEqual(updater.extract_changelog_markdown(only_boilerplate), "")

    def test_multi_release_changelog_aggregates_all_intermediate_releases(self) -> None:
        def _mk_rel(ver: str, note: str, pub: str) -> dict[str, Any]:
            return {
                "tag_name": f"v{ver}",
                "name": f"v{ver}",
                "draft": False,
                "prerelease": False,
                "published_at": pub,
                "html_url": f"https://github.com/nulz-org/studio/releases/tag/v{ver}",
                "body": (
                    "Build from commit `1111111`.\n\n"
                    f"## Changes\n- {note}\n\n"
                    "## Artifacts\n| File |\n"
                ),
                "assets": [
                    {
                        "name": f"{PRODUCT_SLUG}-v{ver}-macos-arm64.zip",
                        "browser_download_url": f"https://github.com/nulz-org/studio/releases/download/v{ver}/{PRODUCT_SLUG}-v{ver}-macos-arm64.zip",
                        "size": 1024,
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": f"https://github.com/nulz-org/studio/releases/download/v{ver}/SHA256SUMS.txt",
                        "size": 128,
                    },
                ],
            }

        page1_url = "https://api.github.com/repos/nulz-org/studio/releases?per_page=50"
        payload = json.dumps(
            [
                _mk_rel("14.21.0", "Add multi-release changelog", "2026-12-20T00:00:00Z"),
                _mk_rel("14.20.1", "Harden gs_usb transport", "2026-12-19T00:00:00Z"),
                _mk_rel("14.20.0", "Add 10 FA EEPROM kernel", "2026-12-18T00:00:00Z"),
                _mk_rel("14.19.0", "Already installed version", "2026-12-17T00:00:00Z"),
            ]
        ).encode("utf-8")
        client = updater.UpdateClient(
            repo="nulz-org/studio",
            current_version="14.19.0",
            platform_target=updater.PlatformTarget("macos", "arm64", True, "macOS arm64"),
            is_packaged=True,
            opener_factory=lambda _fn: _FakeOpener({page1_url: payload}),
        )
        res = client.check_for_updates(channel="stable")
        self.assertTrue(res.update_available)
        self.assertEqual(
            [r.version for r in res.releases_between], ["14.21.0", "14.20.1", "14.20.0"]
        )
        self.assertIn("## v14.21.0", res.changelog_markdown)
        self.assertIn("Add multi-release changelog", res.changelog_markdown)
        self.assertIn("## v14.20.1", res.changelog_markdown)
        self.assertIn("Harden gs_usb transport", res.changelog_markdown)
        self.assertIn("## v14.20.0", res.changelog_markdown)
        self.assertIn("Add 10 FA EEPROM kernel", res.changelog_markdown)
        self.assertNotIn("Already installed version", res.changelog_markdown)
        self.assertLess(
            res.changelog_markdown.index("## v14.21.0"),
            res.changelog_markdown.index("## v14.20.1"),
        )
        self.assertLess(
            res.changelog_markdown.index("## v14.20.1"),
            res.changelog_markdown.index("## v14.20.0"),
        )

        # Single-release jump keeps compact format without redundant version heading.
        single_client = updater.UpdateClient(
            repo="nulz-org/studio",
            current_version="14.20.1",
            platform_target=updater.PlatformTarget("macos", "arm64", True, "macOS arm64"),
            is_packaged=True,
            opener_factory=lambda _fn: _FakeOpener({page1_url: payload}),
        )
        res_single = single_client.check_for_updates(channel="stable")
        self.assertEqual([r.version for r in res_single.releases_between], ["14.21.0"])
        self.assertNotIn("## v14.21.0", res_single.changelog_markdown)
        self.assertIn("Add multi-release changelog", res_single.changelog_markdown)


if __name__ == "__main__":
    unittest.main()
