"""Unit tests for post-update cache pruning, junction guards, and macOS replace-script cleanup."""

from __future__ import annotations

import hashlib
import logging
import os
import plistlib
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from nulz import PRODUCT_NAME, PRODUCT_SLUG, updater
from nulz import _updater_macos_archive as mac_arch
from tests._updater_helpers import _make_macos_zip


class UpdateCachePruneTest(unittest.TestCase):
    def test_prune_stale_update_cache_removes_old_releases_and_preserves_active_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            updates_dir = root / "nulz studio" / "Updates"
            updates_dir.mkdir(parents=True)

            # Stale per-release dirs (<= current 1.0.0-rc.26), including a read-only file.
            stale_rc24 = updates_dir / "v1.0.0-rc.24"
            stale_rc24.mkdir()
            ro_file = stale_rc24 / f"{PRODUCT_SLUG}-v1.0.0-rc.24-macos-arm64.zip"
            ro_file.write_bytes(b"old-rc24")
            ro_file.chmod(0o444)

            stale_rc25 = updates_dir / "v1.0.0-rc.25"
            stale_rc25.mkdir()
            (stale_rc25 / f"{PRODUCT_SLUG}-v1.0.0-rc.25-macos-arm64.zip").write_bytes(b"old-rc25")

            applied_rc26 = updates_dir / "v1.0.0-rc.26"
            applied_rc26.mkdir()
            (applied_rc26 / f"{PRODUCT_SLUG}-v1.0.0-rc.26-macos-arm64.zip").write_bytes(
                b"applied-rc26"
            )

            # Newer pending release directory (> current 1.0.0-rc.26) must stay intact.
            newer_rc27 = updates_dir / "v1.0.0-rc.27"
            newer_rc27.mkdir()
            newer_zip = newer_rc27 / f"{PRODUCT_SLUG}-v1.0.0-rc.27-macos-arm64.zip"
            newer_zip.write_bytes(b"pending-rc27")

            # Active/latest non-release cache state and non-canonical dir names must stay intact.
            plugins_file = updates_dir / "plugins" / "acme.pack" / "v1.0.0-abcd1234" / "acme.zip"
            plugins_file.parent.mkdir(parents=True)
            plugins_file.write_bytes(b"plugin-zip")
            catalog_cache = updates_dir / "plugin-catalog-cache.json"
            catalog_cache.write_text('{"schema_version": 1, "plugins": []}\n', encoding="utf-8")
            apply_log = updates_dir / "last-apply.log"
            apply_log.write_text("ok\n", encoding="utf-8")
            unrelated_dir = updates_dir / "notes"
            unrelated_dir.mkdir()
            (unrelated_dir / "keep.txt").write_text("keep", encoding="utf-8")
            bad_ver_dir = updates_dir / "v1.0"
            bad_ver_dir.mkdir()
            build_meta_dir = updates_dir / "v1.0.0+backup"
            build_meta_dir.mkdir()
            trailing_space_dir: Path | None = None
            if os.name != "nt":
                trailing_space_dir = updates_dir / "v1.0.0 "
                trailing_space_dir.mkdir()

            # Symlinked per-release entry must never be followed or deleted.
            outside = root / "outside_target"
            outside.mkdir()
            outside_sentinel = outside / "sentinel.txt"
            outside_sentinel.write_text("safe", encoding="utf-8")
            symlink_release = updates_dir / "v0.9.0"
            symlink_release.symlink_to(outside, target_is_directory=True)

            # Explicitly kept version is preserved while older dirs are still pruned.
            kept_only = updater.find_stale_update_cache_dirs(
                current_version="1.0.0-rc.26",
                staging_root=updates_dir,
                keep_versions=("v1.0.0-rc.26",),
            )
            self.assertEqual([p.name for p in kept_only], ["v1.0.0-rc.24", "v1.0.0-rc.25"])

            # Default prune removes <= current_version and logs concisely.
            records: list[logging.LogRecord] = []

            class _CaptureHandler(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    records.append(record)

            handler = _CaptureHandler()
            log = updater.LOG
            prev_level = log.level
            log.setLevel(logging.INFO)
            log.addHandler(handler)
            try:
                removed = updater.prune_stale_update_cache(
                    current_version="1.0.0-rc.26",
                    staging_root=updates_dir,
                )
            finally:
                log.removeHandler(handler)
                log.setLevel(prev_level)

            self.assertEqual(
                [p.name for p in removed],
                ["v1.0.0-rc.24", "v1.0.0-rc.25", "v1.0.0-rc.26"],
            )
            self.assertFalse(stale_rc24.exists())
            self.assertFalse(stale_rc25.exists())
            self.assertFalse(applied_rc26.exists())
            self.assertTrue(newer_zip.is_file())
            self.assertTrue(plugins_file.is_file())
            self.assertTrue(catalog_cache.is_file())
            self.assertTrue(apply_log.is_file())
            self.assertTrue((unrelated_dir / "keep.txt").is_file())
            self.assertTrue(bad_ver_dir.is_dir())
            self.assertTrue(build_meta_dir.is_dir())
            if trailing_space_dir is not None:
                self.assertTrue(trailing_space_dir.is_dir())
            self.assertTrue(symlink_release.is_symlink())
            self.assertEqual(outside_sentinel.read_text(encoding="utf-8"), "safe")
            self.assertTrue(any("pruned 3 stale update cache" in r.getMessage() for r in records))

            # Promoting from prerelease to stable 1.0.0 prunes v1.0.0-rc.27 as well.
            removed_stable = updater.prune_stale_update_cache(
                current_version="1.0.0",
                staging_root=updates_dir,
            )
            self.assertEqual([p.name for p in removed_stable], ["v1.0.0-rc.27"])
            self.assertFalse(newer_rc27.exists())

            # Zero dev version, invalid version, missing root, and symlinked root are safe no-ops.
            (updates_dir / "v0.0.0").mkdir()
            self.assertEqual(
                updater.prune_stale_update_cache(
                    current_version="0.0.0",
                    staging_root=updates_dir,
                ),
                (),
            )
            self.assertEqual(
                updater.prune_stale_update_cache(
                    current_version="not-a-semver",
                    staging_root=updates_dir,
                ),
                (),
            )
            self.assertEqual(
                updater.prune_stale_update_cache(
                    current_version="2.0.0",
                    staging_root=root / "does-not-exist",
                ),
                (),
            )
            symlink_root = root / "linked_updates"
            symlink_root.symlink_to(updates_dir, target_is_directory=True)
            self.assertEqual(
                updater.prune_stale_update_cache(
                    current_version="2.0.0",
                    staging_root=symlink_root,
                ),
                (),
            )
            self.assertTrue((updates_dir / "v0.0.0").is_dir())

            # Partial deletion failure returns only actually removed dirs and logs on DEBUG.
            locked_dir = updates_dir / "v0.8.0"
            locked_dir.mkdir()
            ok_dir = updates_dir / "v0.8.1"
            ok_dir.mkdir()
            real_rmtree = updater._rmtree_force

            def _partial_rmtree(path: Path) -> None:
                if path.name == "v0.8.0":
                    return
                real_rmtree(path)

            partial_records: list[logging.LogRecord] = []

            class _PartialCaptureHandler(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    partial_records.append(record)

            p_handler = _PartialCaptureHandler()
            p_prev = updater.LOG.level
            updater.LOG.setLevel(logging.DEBUG)
            updater.LOG.addHandler(p_handler)
            try:
                with mock.patch(
                    "nulz._updater_install._rmtree_force",
                    side_effect=_partial_rmtree,
                ):
                    partial_removed = updater.prune_stale_update_cache(
                        current_version="1.0.0",
                        staging_root=updates_dir,
                    )
            finally:
                updater.LOG.removeHandler(p_handler)
                updater.LOG.setLevel(p_prev)

            self.assertEqual([p.name for p in partial_removed], ["v0.0.0", "v0.8.1"])
            self.assertTrue(locked_dir.is_dir())
            self.assertTrue(
                any(
                    r.levelno == logging.DEBUG
                    and "could not prune 1 stale update cache dir(s): v0.8.0" in r.getMessage()
                    for r in partial_records
                )
            )

    def test_windows_junction_detection_and_nt_readonly_unlock(self) -> None:
        reparse_flag = mac_arch._FILE_ATTRIBUTE_REPARSE_POINT
        mount_tag = mac_arch._IO_REPARSE_TAG_MOUNT_POINT

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            updates_dir = root / "Updates"
            updates_dir.mkdir()
            junction_dir = updates_dir / "v1.0.0"
            junction_dir.mkdir()
            regular_dir = updates_dir / "v1.0.1"
            regular_dir.mkdir()
            regular_file = regular_dir / "setup.exe"
            regular_file.write_bytes(b"mz")
            junction_child = regular_dir / "linked_sub"
            junction_child.mkdir()

            def _fake_stat(path: Path) -> SimpleNamespace:
                if path.resolve() in {junction_dir.resolve(), junction_child.resolve()}:
                    return SimpleNamespace(
                        st_mode=stat.S_IFDIR | 0o700,
                        st_file_attributes=reparse_flag,
                        st_reparse_tag=mount_tag,
                    )
                return SimpleNamespace(
                    st_mode=stat.S_IFDIR | 0o700,
                    st_file_attributes=0,
                    st_reparse_tag=0,
                )

            orig_lstat = Path.lstat

            def _patched_lstat(self_path: Path) -> Any:
                if self_path.resolve() in {junction_dir.resolve(), junction_child.resolve()}:
                    return _fake_stat(self_path)
                return orig_lstat(self_path)

            # 1) _is_symlink_or_junction detects NTFS mount point reparse points only.
            with mock.patch.object(Path, "lstat", _patched_lstat):
                self.assertTrue(mac_arch._is_symlink_or_junction(junction_dir))
                self.assertFalse(mac_arch._is_symlink_or_junction(regular_dir))

            other_reparse = SimpleNamespace(
                st_mode=stat.S_IFDIR | 0o700,
                st_file_attributes=reparse_flag,
                st_reparse_tag=0x80000017,
            )
            with mock.patch.object(Path, "lstat", return_value=other_reparse):
                self.assertFalse(mac_arch._is_symlink_or_junction(regular_dir))

            # 2) find_stale_update_cache_dirs skips NTFS junctions and junctioned staging_root.
            def _is_junc(item: Any) -> bool:
                p = Path(item.path) if isinstance(item, os.DirEntry) else Path(item)
                return p.resolve() == junction_dir.resolve()

            with mock.patch("nulz._updater_install._is_symlink_or_junction", side_effect=_is_junc):
                stale = updater.find_stale_update_cache_dirs(
                    current_version="2.0.0",
                    staging_root=updates_dir,
                )
                self.assertEqual([p.name for p in stale], ["v1.0.1"])

            with mock.patch("nulz._updater_install._is_symlink_or_junction", return_value=True):
                self.assertEqual(
                    updater.find_stale_update_cache_dirs(
                        current_version="2.0.0",
                        staging_root=updates_dir,
                    ),
                    (),
                )

            # 3) On Windows (os.name == "nt"), _unlock_tree_permissions sets stat.S_IWRITE
            #    on regular files/dirs and skips junctions without calling chmod on them.
            chmod_calls: list[tuple[Path, int]] = []

            def _record_chmod(self_path: Path, mode: int) -> None:
                chmod_calls.append((self_path.resolve(), mode))

            def _is_child_junc(item: Any) -> bool:
                p = Path(item.path) if isinstance(item, os.DirEntry) else Path(item)
                return p.resolve() == junction_child.resolve()

            with (
                mock.patch.object(mac_arch, "_is_symlink_or_junction", side_effect=_is_child_junc),
                mock.patch.object(Path, "chmod", _record_chmod),
            ):
                mac_arch._unlock_tree_permissions(regular_dir, is_windows=True)

            self.assertIn((regular_dir.resolve(), stat.S_IWRITE), chmod_calls)
            self.assertIn((regular_file.resolve(), stat.S_IWRITE), chmod_calls)
            self.assertNotIn((junction_child.resolve(), stat.S_IWRITE), chmod_calls)

            # 4) _rmtree_force on an NTFS junction calls rmdir() without recursing or rmtree().
            rmdir_calls: list[Path] = []

            def _record_rmdir(self_path: Path) -> None:
                rmdir_calls.append(self_path)

            with (
                mock.patch.object(mac_arch, "_is_symlink_or_junction", return_value=True),
                mock.patch.object(Path, "is_symlink", return_value=False),
                mock.patch.object(Path, "rmdir", _record_rmdir),
                mock.patch.object(mac_arch.shutil, "rmtree") as mock_rmtree,
            ):
                mac_arch._rmtree_force(junction_dir)
            self.assertEqual(rmdir_calls, [junction_dir])
            mock_rmtree.assert_not_called()

    def test_should_prune_update_cache_gate(self) -> None:
        self.assertTrue(
            updater.should_prune_update_cache(smoke_test=False, qpa_platform="cocoa", packaged=True)
        )
        self.assertTrue(
            updater.should_prune_update_cache(
                smoke_test=False, qpa_platform="windows", packaged=True
            )
        )
        self.assertFalse(
            updater.should_prune_update_cache(smoke_test=True, qpa_platform="cocoa", packaged=True)
        )
        self.assertFalse(
            updater.should_prune_update_cache(
                smoke_test=False, qpa_platform="cocoa", packaged=False
            )
        )
        for qpa in ("offscreen", "minimal", "vnc"):
            self.assertFalse(
                updater.should_prune_update_cache(smoke_test=False, qpa_platform=qpa, packaged=True)
            )

    @unittest.skipIf(sys.platform == "win32", "POSIX shell script test runs on macOS/Linux")
    def test_macos_replace_script_prunes_cache_only_on_success_and_preserves_on_rollback(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            updates_dir = root / "nulz studio" / "Updates"
            updates_dir.mkdir(parents=True)

            stale_rc25 = updates_dir / "v15.0.0-rc.1"
            stale_rc25.mkdir()
            (stale_rc25 / f"{PRODUCT_SLUG}-v15.0.0-rc.1-macos-arm64.zip").write_bytes(b"old")

            applied_15 = updates_dir / "v15.0.0"
            applied_15.mkdir()
            zip_path = applied_15 / f"{PRODUCT_SLUG}-v15.0.0-macos-arm64.zip"
            _make_macos_zip(zip_path, version="15.0.0")

            newer_151 = updates_dir / "v15.1.0"
            newer_151.mkdir()
            (newer_151 / f"{PRODUCT_SLUG}-v15.1.0-macos-arm64.zip").write_bytes(b"future")

            plugins_dir = updates_dir / "plugins" / "acme.demo"
            plugins_dir.mkdir(parents=True)
            (plugins_dir / "acme.zip").write_bytes(b"plugin")
            catalog_cache = updates_dir / "plugin-catalog-cache.json"
            catalog_cache.write_text("{}\n", encoding="utf-8")
            apply_log = updates_dir / "last-apply.log"

            # Symlink passed into prune_cache_dirs must be ignored completely.
            outside = root / "outside_dir"
            outside.mkdir()
            (outside / "keep.txt").write_text("ok", encoding="utf-8")
            linked_v14 = updates_dir / "v14.0.0"
            linked_v14.symlink_to(outside, target_is_directory=True)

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

            exited = subprocess.Popen([sys.executable, "-c", "pass"])
            exited.wait()

            # 1) On rollback failure, stale Updates/ directories must remain untouched.
            rb_stage = root / "rb_stage"
            rb_staged_app = rb_stage / f"{PRODUCT_NAME}.app"
            rb_staged_app.mkdir(parents=True)
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            mv_wrapper = fake_bin / "mv"
            mv_wrapper.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "--" ]; then shift; fi\n'
                f'if [ "$1" = "{rb_staged_app}" ]; then exit 1; fi\n'
                'exec /bin/mv -- "$@"\n',
                encoding="utf-8",
            )
            mv_wrapper.chmod(0o755)
            rb_script = rb_stage / "apply_rb.sh"
            rb_script.write_text(
                updater.render_macos_replace_script(
                    parent_pid=exited.pid,
                    staged_app=rb_staged_app,
                    target_app=target_app,
                    stage_root=rb_stage,
                    relaunch=False,
                    path_env=f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
                    log_path=apply_log,
                    prune_cache_dirs=(stale_rc25, applied_15, linked_v14, updates_dir),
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
            self.assertTrue(stale_rc25.is_dir())
            self.assertTrue(applied_15.is_dir())
            self.assertTrue(zip_path.is_file())

            # 2) On successful swap, stale/applied dirs are removed while active state remains.
            ok_stage = root / "ok_stage"
            ok_staged_app = ok_stage / f"{PRODUCT_NAME}.app"
            (ok_staged_app / "Contents/Resources").mkdir(parents=True)
            (ok_staged_app / "Contents/Resources/marker.txt").write_text(
                "v15.0.0\n", encoding="utf-8"
            )
            ok_script = ok_stage / "apply_ok.sh"
            ok_script.write_text(
                updater.render_macos_replace_script(
                    parent_pid=exited.pid,
                    staged_app=ok_staged_app,
                    target_app=target_app,
                    stage_root=ok_stage,
                    relaunch=False,
                    log_path=apply_log,
                    prune_cache_dirs=(stale_rc25, applied_15, linked_v14, updates_dir),
                ),
                encoding="utf-8",
            )
            ok_script.chmod(0o700)
            ok_res = subprocess.run(
                ["/bin/sh", str(ok_script)],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(ok_res.returncode, 0, msg=ok_res.stderr)
            self.assertEqual(
                (target_app / "Contents/Resources/marker.txt").read_text(encoding="utf-8"),
                "v15.0.0\n",
            )
            self.assertFalse(stale_rc25.exists())
            self.assertFalse(applied_15.exists())
            self.assertTrue(newer_151.is_dir())
            self.assertTrue((plugins_dir / "acme.zip").is_file())
            self.assertTrue(catalog_cache.is_file())
            self.assertTrue(apply_log.is_file())
            self.assertTrue(linked_v14.is_symlink())
            self.assertTrue((outside / "keep.txt").is_file())

            # 3) Protected paths (e.g. a v<ver> dir containing log_path or target_app) are filtered.
            log_inside_ver = updates_dir / "v15.0.0"
            log_inside_ver.mkdir()
            app_inside_ver = root / "v15.0.1"
            nested_target = app_inside_ver / f"{PRODUCT_NAME}.app"
            nested_target.mkdir(parents=True)
            protected_script = updater.render_macos_replace_script(
                parent_pid=exited.pid,
                staged_app=ok_staged_app,
                target_app=nested_target,
                stage_root=ok_stage,
                relaunch=False,
                log_path=log_inside_ver / "last-apply.log",
                prune_cache_dirs=(log_inside_ver, app_inside_ver),
            )
            self.assertNotIn(
                f"rm -rf -- {shlex.quote(str(log_inside_ver.resolve()))}",
                protected_script,
            )
            self.assertNotIn(
                f"rm -rf -- {shlex.quote(str(app_inside_ver.resolve()))}",
                protected_script,
            )

            # 4) Post-render TOCTOU swap of prune_dir OR its parent Updates/ with a symlink
            #    must leave symlink targets completely untouched when apply_update.sh runs.
            toctou_parent = root / "toctou_updates"
            toctou_parent.mkdir()
            toctou_dir = toctou_parent / "v15.0.0"
            toctou_dir.mkdir()
            toctou_dir_target = root / "toctou_dir_target"
            toctou_dir_target.mkdir()
            (toctou_dir_target / "keep.txt").write_text("dir-safe", encoding="utf-8")

            toctou_parent_target = root / "toctou_parent_target"
            (toctou_parent_target / "v15.0.0").mkdir(parents=True)
            (toctou_parent_target / "v15.0.0" / "keep.txt").write_text(
                "parent-safe", encoding="utf-8"
            )

            for swap_mode in ("dir_symlink", "parent_symlink"):
                with self.subTest(toctou_swap=swap_mode):
                    if toctou_parent.is_symlink():
                        toctou_parent.unlink()
                    elif toctou_parent.exists():
                        updater._rmtree_force(toctou_parent)
                    toctou_dir.mkdir(parents=True)

                    stage_i = root / f"stage_{swap_mode}"
                    staged_app_i = stage_i / f"{PRODUCT_NAME}.app"
                    (staged_app_i / "Contents/Resources").mkdir(parents=True)
                    (staged_app_i / "Contents/Resources/marker.txt").write_text(
                        "v15.0.0\n", encoding="utf-8"
                    )
                    script_i = stage_i / "apply.sh"
                    script_i.write_text(
                        updater.render_macos_replace_script(
                            parent_pid=exited.pid,
                            staged_app=staged_app_i,
                            target_app=target_app,
                            stage_root=stage_i,
                            relaunch=False,
                            prune_cache_dirs=(toctou_dir,),
                        ),
                        encoding="utf-8",
                    )
                    script_i.chmod(0o700)

                    # Swap AFTER rendering script to simulate TOCTOU.
                    if swap_mode == "dir_symlink":
                        toctou_dir.rmdir()
                        toctou_dir.symlink_to(toctou_dir_target, target_is_directory=True)
                    else:
                        updater._rmtree_force(toctou_parent)
                        toctou_parent.symlink_to(toctou_parent_target, target_is_directory=True)

                    res_i = subprocess.run(
                        ["/bin/sh", str(script_i)],
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(res_i.returncode, 0, msg=res_i.stderr)
                    self.assertEqual(
                        (toctou_dir_target / "keep.txt").read_text(encoding="utf-8"),
                        "dir-safe",
                    )
                    self.assertEqual(
                        (toctou_parent_target / "v15.0.0" / "keep.txt").read_text(encoding="utf-8"),
                        "parent-safe",
                    )

    def test_prepare_macos_update_only_prunes_when_download_is_inside_staging_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "Updates"
            staging.mkdir()
            old_dir = staging / "v14.0.0"
            old_dir.mkdir()
            in_stage_dir = staging / "v15.0.0"
            in_stage_dir.mkdir()
            in_stage_zip = in_stage_dir / f"{PRODUCT_SLUG}-v15.0.0-macos-arm64.zip"
            in_stage_zip.write_bytes(b"zip-bytes")
            digest = hashlib.sha256(b"zip-bytes").hexdigest()

            outside_zip = root / f"{PRODUCT_SLUG}-v15.0.0-macos-arm64.zip"
            outside_zip.write_bytes(b"zip-bytes")

            target_app = root / f"{PRODUCT_NAME}.app"
            exe = target_app / "Contents" / "MacOS" / PRODUCT_NAME
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"bin")
            (target_app / "Contents" / "Info.plist").write_bytes(
                plistlib.dumps({"CFBundleIdentifier": updater.DEFAULT_MACOS_BUNDLE_ID})
            )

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
                    name=in_stage_zip.name,
                    download_url=(
                        f"https://github.com/nulz-org/studio/releases/download/v15.0.0/{in_stage_zip.name}"
                    ),
                    size=9,
                ),
                checksums_asset=None,
            )
            assert rel.platform_asset is not None
            captured: list[tuple[Path, ...]] = []

            def _fake_stage(
                _dl: updater.VerifiedDownload,
                _target: Path,
                *,
                log_path: Path | None = None,
                prune_cache_dirs: tuple[Path, ...] = (),
            ) -> Path:
                del log_path
                captured.append(tuple(prune_cache_dirs))
                return root / "stage" / "apply_update.sh"

            with (
                mock.patch("nulz._updater_install.default_staging_root", return_value=staging),
                mock.patch("nulz._updater_install.stage_macos_zip_update", side_effect=_fake_stage),
            ):
                updater.prepare_verified_update(
                    updater.VerifiedDownload(
                        release=rel,
                        asset=rel.platform_asset,
                        path=in_stage_zip,
                        sha256=digest,
                        size=9,
                    ),
                    safety=updater.InstallSafetyState(),
                    sys_platform="darwin",
                    packaged=True,
                    executable=exe,
                )
                updater.prepare_verified_update(
                    updater.VerifiedDownload(
                        release=rel,
                        asset=rel.platform_asset,
                        path=outside_zip,
                        sha256=digest,
                        size=9,
                    ),
                    safety=updater.InstallSafetyState(),
                    sys_platform="darwin",
                    packaged=True,
                    executable=exe,
                )

            self.assertEqual([p.name for p in captured[0]], ["v14.0.0", "v15.0.0"])
            self.assertEqual(captured[1], ())


if __name__ == "__main__":
    unittest.main()
