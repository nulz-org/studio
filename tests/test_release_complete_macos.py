"""Offline unit tests for local-draft release workflow and macOS completion helper."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

from nulz import GITHUB_REPO, PRODUCT_NAME, PRODUCT_SLUG
from scripts import release_complete_macos as rcm

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RELEASE_DB_ID = 497198999


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    return env


def _git(root: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=root,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo_with_history(root: Path) -> tuple[str, str]:
    _git(root, "init", "-q")
    (root / ".gitignore").write_text("tmp/\n", encoding="utf-8")
    (root / "README.md").write_text("init\n", encoding="utf-8")
    _git(root, "add", ".gitignore", "README.md")
    _git(root, "commit", "-q", "-m", "chore(init): seed repository")
    _git(root, "tag", "v1.0.0-rc.10")
    sha1 = _git(root, "rev-parse", "HEAD")

    (root / "feature.txt").write_text("draft-fallback\n", encoding="utf-8")
    _git(root, "add", "feature.txt")
    _git(root, "commit", "-q", "-m", "feat(release): add local-draft macOS fallback")
    (root / "fix.txt").write_text("fix\n", encoding="utf-8")
    _git(root, "add", "fix.txt")
    _git(root, "commit", "-q", "-m", "fix(ui): stabilize panel sizing")
    sha2 = _git(root, "rev-parse", "HEAD")
    return sha1, sha2


def _make_fake_pcan_lib(directory: Path) -> Path:
    lib_path = directory / "libPCBUSB.dylib"
    lib_path.write_bytes(b"fake-macho-dylib")
    return lib_path


def _make_repo_and_pcan(td: str) -> tuple[Path, Path, str, str]:
    base = Path(td)
    root = base / "repo"
    root.mkdir()
    sha1, sha2 = _init_repo_with_history(root)
    pcan_lib = _make_fake_pcan_lib(base)
    return root, pcan_lib, sha1, sha2


def _fake_which(name: str) -> str | None:
    if name == "git":
        return subprocess.run(
            ["which", "git"], capture_output=True, text=True, check=True
        ).stdout.strip()
    if name in {"gh", "uv"}:
        return f"/fake/bin/{name}"
    return None


def _draft_payload(
    *,
    tag: str,
    target_commitish: str,
    database_id: int = DEFAULT_RELEASE_DB_ID,
    is_draft: bool = True,
    is_prerelease: bool = True,
    assets: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "databaseId": database_id,
        "tagName": tag,
        "targetCommitish": target_commitish,
        "isDraft": is_draft,
        "isPrerelease": is_prerelease,
        "assets": [] if assets is None else assets,
    }


def _asset_entry(name: str, payload: bytes, *, state: str | None = "uploaded") -> dict[str, object]:
    digest = hashlib.sha256(payload).hexdigest()
    entry: dict[str, object] = {
        "name": name,
        "size": len(payload),
        "digest": f"sha256:{digest}",
    }
    if state is not None:
        entry["state"] = state
    return entry


def _win_asset_entry(
    version: str, payload: bytes, *, state: str | None = "uploaded"
) -> dict[str, object]:
    return _asset_entry(f"{PRODUCT_SLUG}-v{version}-windows-x64-setup.exe", payload, state=state)


class _OfflineHarness:
    """Routes real git commands locally while simulating gh/uv/package_macos offline."""

    def __init__(
        self,
        *,
        release_view_payload: object = None,
        release_view_exit: int = 0,
        release_view_stderr: str = "",
        pre_upload_view_payload: object = None,
        post_upload_view_payload: object = None,
        published_releases: list[dict[str, object]] | None = None,
        remote_tags: Mapping[str, str] | None = None,
        remote_tag_errors: Mapping[str, tuple[int, str]] | None = None,
        windows_download_bytes: bytes = b"windows-installer-payload",
        macos_build_bytes: bytes = b"macos-zip-payload",
        probe_version_override: str | None = None,
        upload_exit: int = 0,
        patch_exit: int = 0,
    ) -> None:
        self._draft_state = copy.deepcopy(release_view_payload)
        self.release_view_exit = release_view_exit
        self.release_view_stderr = release_view_stderr
        self.pre_upload_view_payload = copy.deepcopy(pre_upload_view_payload)
        self.post_upload_view_payload = copy.deepcopy(post_upload_view_payload)
        self.published_releases: list[dict[str, object]] = (
            [] if published_releases is None else list(published_releases)
        )
        self.remote_tags: dict[str, str] = {} if remote_tags is None else dict(remote_tags)
        self.remote_tag_errors: dict[str, tuple[int, str]] = (
            {} if remote_tag_errors is None else dict(remote_tag_errors)
        )
        self.windows_download_bytes = windows_download_bytes
        self.macos_build_bytes = macos_build_bytes
        self.probe_version_override = probe_version_override
        self.upload_exit = upload_exit
        self.patch_exit = patch_exit

        self._view_count = 0
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []
        self.uploaded_files: dict[str, bytes] = {}
        self.patch_endpoint: str = ""
        self.patch_payload: dict[str, object] = {}

    def _current_view_payload(self) -> object:
        self._view_count += 1
        if self._view_count == 2 and self.pre_upload_view_payload is not None:
            return self.pre_upload_view_payload
        if self._view_count >= 3 and self.post_upload_view_payload is not None:
            return self.post_upload_view_payload
        return self._draft_state

    def _record_upload_into_draft_state(self, name: str, data: bytes) -> None:
        if not isinstance(self._draft_state, dict):
            return
        raw_assets = self._draft_state.get("assets")
        if not isinstance(raw_assets, list):
            return
        filtered = [a for a in raw_assets if not (isinstance(a, dict) and a.get("name") == name)]
        filtered.append(_asset_entry(name, data))
        self._draft_state["assets"] = filtered

    def _handle_gh_release(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        sub = cmd[2]
        if sub == "view":
            if self.release_view_exit != 0:
                return subprocess.CompletedProcess(
                    cmd, self.release_view_exit, "", self.release_view_stderr
                )
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self._current_view_payload()), "")
        if sub == "list":
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.published_releases), "")
        if sub == "download":
            pattern = cmd[cmd.index("--pattern") + 1]
            out_dir = Path(cmd[cmd.index("--dir") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / pattern).write_bytes(self.windows_download_bytes)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if sub == "upload":
            for arg in cmd[4:]:
                if arg.startswith("--"):
                    break
                file_path = Path(arg)
                data = file_path.read_bytes()
                self.uploaded_files[file_path.name] = data
                if self.upload_exit == 0:
                    self._record_upload_into_draft_state(file_path.name, data)
            err = "upload failed" if self.upload_exit else ""
            return subprocess.CompletedProcess(cmd, self.upload_exit, "", err)
        raise AssertionError(f"unexpected gh release subcommand: {cmd!r}")

    def _handle_gh_api(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if "--method" in cmd and cmd[cmd.index("--method") + 1] == "PATCH":
            endpoint = cmd[cmd.index("--method") + 2]
            input_path = Path(cmd[cmd.index("--input") + 1])
            self.patch_endpoint = endpoint
            self.patch_payload = json.loads(input_path.read_text(encoding="utf-8"))
            err = "patch failed" if self.patch_exit else ""
            return subprocess.CompletedProcess(cmd, self.patch_exit, "{}", err)

        endpoint = cmd[2]
        prefix = "/commits/refs/tags/"
        if prefix in endpoint:
            tag = endpoint.split(prefix, 1)[1]
            if tag in self.remote_tag_errors:
                rc, err = self.remote_tag_errors[tag]
                return subprocess.CompletedProcess(cmd, rc, "", err)
            if tag in self.remote_tags:
                return subprocess.CompletedProcess(cmd, 0, f"{self.remote_tags[tag]}\n", "")
            not_found_body = json.dumps(
                {"message": f"No commit found for SHA: refs/tags/{tag}", "status": "422"}
            )
            return subprocess.CompletedProcess(
                cmd,
                1,
                not_found_body,
                f"gh: No commit found for SHA: refs/tags/{tag} (HTTP 422)\n",
            )
        raise AssertionError(f"unexpected gh api call: {cmd!r}")

    def __call__(
        self,
        command: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
        capture: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(command)
        self.calls.append((cmd, dict(env) if env is not None else None))

        if Path(cmd[0]).name == "git":
            return subprocess.run(
                cmd,
                cwd=cwd,
                env=dict(env) if env is not None else None,
                capture_output=capture,
                text=True,
                check=False,
            )
        if cmd[:2] == ["/fake/bin/gh", "release"]:
            return self._handle_gh_release(cmd)
        if cmd[:2] == ["/fake/bin/gh", "api"]:
            return self._handle_gh_api(cmd)
        if cmd[0] == "/fake/bin/uv" and "--prepare-environment" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "status=PASS\n", "")
        if len(cmd) >= 3 and cmd[1] == "-c" and "__version__" in cmd[2]:
            ver = (
                self.probe_version_override
                if self.probe_version_override is not None
                else (env or {}).get("NULZ_VERSION", "")
            )
            return subprocess.CompletedProcess(cmd, 0, f"{ver}\n", "")
        if len(cmd) >= 2 and cmd[1] == "nulz/package_macos.py" and "--output" in cmd:
            out_path = Path(cmd[cmd.index("--output") + 1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(self.macos_build_bytes)
            return subprocess.CompletedProcess(cmd, 0, "status=PASS\n", "")
        raise AssertionError(f"unexpected command invoked by test harness: {cmd!r}")


class ReleaseCompletePrechecksTest(unittest.TestCase):
    def test_validate_release_tag_rules(self) -> None:
        self.assertEqual(
            rcm.validate_release_tag("v1.0.0-rc.11"),
            ("v1.0.0-rc.11", "1.0.0-rc.11", True),
        )
        self.assertEqual(
            rcm.validate_release_tag("v1.2.3"),
            ("v1.2.3", "1.2.3", False),
        )
        for bad in ("", "1.0.0", "v1.0.0+build.1", "v1.0.0-rc.01", "v1.0", "V1.0.0"):
            with self.subTest(tag=bad), self.assertRaises(ValueError):
                rcm.validate_release_tag(bad)

    def test_validate_host_environment_and_pcan_driver_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib_file = _make_fake_pcan_lib(root)
            lib_link = root / "libPCBUSB.link.dylib"
            lib_link.symlink_to(lib_file)

            rcm.validate_host_environment(
                sys_platform="darwin", machine="arm64", pcan_library=lib_file
            )
            rcm.validate_host_environment(
                sys_platform="darwin", machine="arm64", pcan_library=lib_link
            )

            for plat, mach in (("linux", "arm64"), ("win32", "AMD64"), ("darwin", "x86_64")):
                with self.subTest(platform=plat, machine=mach), self.assertRaises(RuntimeError):
                    rcm.validate_host_environment(
                        sys_platform=plat, machine=mach, pcan_library=lib_file
                    )

            with self.assertRaisesRegex(RuntimeError, "libPCBUSB"):
                rcm.validate_host_environment(
                    sys_platform="darwin",
                    machine="arm64",
                    pcan_library=root / "missing-libPCBUSB.dylib",
                )

            broken_link = root / "broken.dylib"
            broken_link.symlink_to(root / "does-not-exist.dylib")
            with self.assertRaisesRegex(RuntimeError, "libPCBUSB"):
                rcm.validate_host_environment(
                    sys_platform="darwin", machine="arm64", pcan_library=broken_link
                )

    def test_validate_local_version_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rcm.validate_local_version_parity("1.0.0-rc.11", repo_root=root, env={})
            rcm.validate_local_version_parity(
                "1.0.0-rc.11", repo_root=root, env={"NULZ_VERSION": "v1.0.0-rc.11"}
            )

            with self.assertRaisesRegex(RuntimeError, "NULZ_VERSION"):
                rcm.validate_local_version_parity(
                    "1.0.0-rc.11", repo_root=root, env={"NULZ_VERSION": "1.0.0-rc.10"}
                )
            with self.assertRaisesRegex(RuntimeError, "NULZ_VERSION"):
                rcm.validate_local_version_parity(
                    "1.0.0-rc.11", repo_root=root, env={"NULZ_VERSION": "not-semver"}
                )

            baked = root / "nulz" / "_version.txt"
            baked.parent.mkdir(parents=True)
            baked.write_text("1.0.0-rc.9\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "_version.txt"):
                rcm.validate_local_version_parity("1.0.0-rc.11", repo_root=root, env={})

            baked.write_text("1.0.0-rc.11\n", encoding="utf-8")
            rcm.validate_local_version_parity("1.0.0-rc.11", repo_root=root, env={})

    def test_prechecks_refuse_dirty_tree_and_never_call_gh_or_build(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, pcan_lib, _sha1, sha2 = _make_repo_and_pcan(td)
            win_bytes = b"win-exe"
            payload = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                assets=[_win_asset_entry("1.0.0-rc.11", win_bytes)],
            )

            (root / "untracked.txt").write_text("dirty\n", encoding="utf-8")
            harness = _OfflineHarness(release_view_payload=payload)
            cfg = rcm.ReleaseCompletionConfig(
                tag="v1.0.0-rc.11",
                repo_root=root,
                pcan_library=pcan_lib,
                sys_platform="darwin",
                machine="arm64",
                env={},
            )
            with self.assertRaisesRegex(RuntimeError, "working tree is dirty"):
                rcm.complete_macos_release(cfg, runner=harness, which=_fake_which)
            self.assertFalse(any(c[0][0] == "/fake/bin/gh" for c in harness.calls))

            (root / "untracked.txt").unlink()
            (root / "README.md").write_text("modified\n", encoding="utf-8")
            harness2 = _OfflineHarness(release_view_payload=payload)
            with self.assertRaisesRegex(RuntimeError, "working tree is dirty"):
                rcm.complete_macos_release(cfg, runner=harness2, which=_fake_which)
            self.assertFalse(any(c[0][0] == "/fake/bin/gh" for c in harness2.calls))

    def test_prechecks_refuse_tag_head_and_remote_tag_mismatches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, pcan_lib, sha1, sha2 = _make_repo_and_pcan(td)
            win_bytes = b"win-exe"
            cfg = rcm.ReleaseCompletionConfig(
                tag="v1.0.0-rc.11",
                repo_root=root,
                pcan_library=pcan_lib,
                sys_platform="darwin",
                machine="arm64",
                env={},
            )

            # Local tag points to an older commit (sha1 != HEAD sha2).
            _git(root, "tag", "v1.0.0-rc.11", sha1)
            payload = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                assets=[_win_asset_entry("1.0.0-rc.11", win_bytes)],
            )
            harness = _OfflineHarness(release_view_payload=payload)
            with self.assertRaisesRegex(RuntimeError, "refs/tags/v1.0.0-rc.11 points to"):
                rcm.complete_macos_release(cfg, runner=harness, which=_fake_which)
            self.assertFalse(any(c[0][0] == "/fake/bin/gh" for c in harness.calls))

            # Draft targetCommitish points to sha1 != HEAD sha2.
            _git(root, "tag", "-d", "v1.0.0-rc.11")
            wrong_target = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha1,
                assets=[_win_asset_entry("1.0.0-rc.11", win_bytes)],
            )
            harness2 = _OfflineHarness(release_view_payload=wrong_target)
            with self.assertRaisesRegex(RuntimeError, "does not match draft release"):
                rcm.complete_macos_release(cfg, runner=harness2, which=_fake_which)
            self.assertFalse(any(c[0][0] == "/fake/bin/uv" for c in harness2.calls))

            # Non-SHA branch targetCommitish fails closed.
            branch_target = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish="master",
                assets=[_win_asset_entry("1.0.0-rc.11", win_bytes)],
            )
            harness3 = _OfflineHarness(release_view_payload=branch_target)
            with self.assertRaisesRegex(RuntimeError, "full 40-char commit SHA"):
                rcm.complete_macos_release(cfg, runner=harness3, which=_fake_which)

            # Remote target tag points to another commit (split-brain protection).
            h_remote_mismatch = _OfflineHarness(
                release_view_payload=payload,
                remote_tags={"v1.0.0-rc.11": sha1, "v1.0.0-rc.10": sha1},
            )
            with self.assertRaisesRegex(RuntimeError, "remote tag refs/tags/v1.0.0-rc.11"):
                rcm.complete_macos_release(cfg, runner=h_remote_mismatch, which=_fake_which)
            self.assertFalse(any(c[0][0] == "/fake/bin/uv" for c in h_remote_mismatch.calls))

            # Remote tag API 500 error fails closed rather than treating the tag as missing.
            h_remote_500 = _OfflineHarness(
                release_view_payload=payload,
                remote_tag_errors={"v1.0.0-rc.11": (1, "gh: Internal Server Error (HTTP 500)")},
            )
            with self.assertRaisesRegex(RuntimeError, "failed to query remote tag"):
                rcm.complete_macos_release(cfg, runner=h_remote_500, which=_fake_which)

            # Latest published SemVer tag missing locally prompts git fetch --tags.
            h_stale_tags = _OfflineHarness(
                release_view_payload=payload,
                published_releases=[{"tagName": "v1.0.0-rc.10", "isDraft": False}],
                remote_tags={"v1.0.0-rc.10": sha2},
            )
            with self.assertRaisesRegex(RuntimeError, "git fetch --tags"):
                rcm.complete_macos_release(cfg, runner=h_stale_tags, which=_fake_which)
            self.assertFalse(any(c[0][0] == "/fake/bin/uv" for c in h_stale_tags.calls))

            _git(root, "tag", "-d", "v1.0.0-rc.10")
            h_missing_local_prev = _OfflineHarness(
                release_view_payload=payload,
                published_releases=[{"tagName": "v1.0.0-rc.10", "isDraft": False}],
                remote_tags={"v1.0.0-rc.10": sha1},
            )
            with self.assertRaisesRegex(RuntimeError, "git fetch --tags"):
                rcm.complete_macos_release(cfg, runner=h_missing_local_prev, which=_fake_which)

    def test_prechecks_enforce_strict_draft_metadata_and_asset_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, pcan_lib, _sha1, sha2 = _make_repo_and_pcan(td)
            win_bytes = b"win-exe"
            cfg = rcm.ReleaseCompletionConfig(
                tag="v1.0.0-rc.11",
                repo_root=root,
                pcan_library=pcan_lib,
                sys_platform="darwin",
                machine="arm64",
                env={},
            )

            # Missing release on GitHub.
            h_missing = _OfflineHarness(
                release_view_exit=1, release_view_stderr="release not found"
            )
            with self.assertRaisesRegex(RuntimeError, "release not found"):
                rcm.complete_macos_release(cfg, runner=h_missing, which=_fake_which)

            # Published release (isDraft=False) is refused.
            published = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                is_draft=False,
                assets=[_win_asset_entry("1.0.0-rc.11", win_bytes)],
            )
            with self.assertRaisesRegex(RuntimeError, "not in draft state"):
                rcm.complete_macos_release(
                    cfg, runner=_OfflineHarness(release_view_payload=published), which=_fake_which
                )

            # Missing/invalid databaseId fails closed.
            for bad_id in (None, 0, -1, True, "123"):
                bad_payload = _draft_payload(
                    tag="v1.0.0-rc.11",
                    target_commitish=sha2,
                    assets=[_win_asset_entry("1.0.0-rc.11", win_bytes)],
                )
                bad_payload["databaseId"] = bad_id
                with (
                    self.subTest(databaseId=bad_id),
                    self.assertRaisesRegex(RuntimeError, "databaseId"),
                ):
                    rcm.parse_draft_release(bad_payload, expected_tag="v1.0.0-rc.11")

            # Missing Windows installer asset.
            no_win = _draft_payload(tag="v1.0.0-rc.11", target_commitish=sha2, assets=[])
            with self.assertRaisesRegex(RuntimeError, "must contain Windows installer asset"):
                rcm.complete_macos_release(
                    cfg, runner=_OfflineHarness(release_view_payload=no_win), which=_fake_which
                )

            # Missing/empty/non-uploaded state fails closed (no silent 'uploaded' fallback).
            for bad_state in (None, "", "starter"):
                bad_state_asset = _win_asset_entry("1.0.0-rc.11", win_bytes, state=bad_state)
                if bad_state is None:
                    bad_state_asset.pop("state", None)
                bad_state_payload = _draft_payload(
                    tag="v1.0.0-rc.11", target_commitish=sha2, assets=[bad_state_asset]
                )
                with (
                    self.subTest(state=bad_state),
                    self.assertRaisesRegex(RuntimeError, "expected 'uploaded'"),
                ):
                    rcm.complete_macos_release(
                        cfg,
                        runner=_OfflineHarness(release_view_payload=bad_state_payload),
                        which=_fake_which,
                    )

            # Missing size or zero size fails closed.
            for bad_size in (None, 0):
                asset = _win_asset_entry("1.0.0-rc.11", win_bytes)
                asset["size"] = bad_size
                payload = _draft_payload(tag="v1.0.0-rc.11", target_commitish=sha2, assets=[asset])
                with (
                    self.subTest(size=bad_size),
                    self.assertRaisesRegex(RuntimeError, "positive size"),
                ):
                    rcm.complete_macos_release(
                        cfg,
                        runner=_OfflineHarness(release_view_payload=payload),
                        which=_fake_which,
                    )

            # Missing digest fails closed.
            for bad_digest in (None, ""):
                asset = _win_asset_entry("1.0.0-rc.11", win_bytes)
                asset["digest"] = bad_digest
                payload = _draft_payload(tag="v1.0.0-rc.11", target_commitish=sha2, assets=[asset])
                with (
                    self.subTest(digest=bad_digest),
                    self.assertRaisesRegex(RuntimeError, "SHA-256 digest"),
                ):
                    rcm.complete_macos_release(
                        cfg,
                        runner=_OfflineHarness(release_view_payload=payload),
                        which=_fake_which,
                    )

            # Unexpected stray asset fails closed.
            stray_payload = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                assets=[
                    _win_asset_entry("1.0.0-rc.11", win_bytes),
                    _asset_entry("debug-symbols.tar.gz", b"stray"),
                ],
            )
            with self.assertRaisesRegex(RuntimeError, "unexpected asset"):
                rcm.complete_macos_release(
                    cfg,
                    runner=_OfflineHarness(release_view_payload=stray_payload),
                    which=_fake_which,
                )

            # Duplicate asset names fail closed.
            dup_payload = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                assets=[
                    _win_asset_entry("1.0.0-rc.11", win_bytes),
                    _win_asset_entry("1.0.0-rc.11", win_bytes),
                ],
            )
            with self.assertRaisesRegex(RuntimeError, "duplicate asset name"):
                rcm.complete_macos_release(
                    cfg, runner=_OfflineHarness(release_view_payload=dup_payload), which=_fake_which
                )

    def test_download_windows_installer_fails_closed_without_size_or_digest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            harness = _OfflineHarness()
            win_name = f"{PRODUCT_SLUG}-v1.0.0-rc.11-windows-x64-setup.exe"
            mac_name = f"{PRODUCT_SLUG}-v1.0.0-rc.11-macos-arm64.zip"

            ctx_no_size = rcm.ValidatedReleaseContext(
                tag="v1.0.0-rc.11",
                version="1.0.0-rc.11",
                prerelease=True,
                repo=GITHUB_REPO,
                repo_root=root,
                head_sha="a" * 40,
                database_id=DEFAULT_RELEASE_DB_ID,
                windows_asset=rcm.ReleaseAssetInfo(
                    name=win_name, size=None, state="uploaded", digest_sha256="b" * 64
                ),
                macos_asset_name=mac_name,
                build_env=root / "tmp" / "macos-build",
            )
            with self.assertRaisesRegex(RuntimeError, "missing expected positive size"):
                rcm.download_windows_installer(
                    ctx_no_size, assets_dir=root / "out", runner=harness, gh_bin="/fake/bin/gh"
                )

            ctx_no_digest = rcm.ValidatedReleaseContext(
                tag="v1.0.0-rc.11",
                version="1.0.0-rc.11",
                prerelease=True,
                repo=GITHUB_REPO,
                repo_root=root,
                head_sha="a" * 40,
                database_id=DEFAULT_RELEASE_DB_ID,
                windows_asset=rcm.ReleaseAssetInfo(
                    name=win_name, size=10, state="uploaded", digest_sha256=None
                ),
                macos_asset_name=mac_name,
                build_env=root / "tmp" / "macos-build",
            )
            with self.assertRaisesRegex(RuntimeError, "missing expected SHA-256 digest"):
                rcm.download_windows_installer(
                    ctx_no_digest, assets_dir=root / "out", runner=harness, gh_bin="/fake/bin/gh"
                )
            self.assertEqual(harness.calls, [])


class ReleaseCompleteEndToEndOfflineTest(unittest.TestCase):
    def test_complete_prerelease_stages_unified_checksums_and_publishes_by_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, pcan_lib, sha1, sha2 = _make_repo_and_pcan(td)
            (root / "tmp").mkdir()
            (root / "tmp" / "scratch.txt").write_text("ignored\n", encoding="utf-8")

            win_bytes = b"MZ-windows-installer-binary-v1.0.0-rc.11"
            mac_bytes = b"PK-macos-arm64-zip-v1.0.0-rc.11"
            win_name = f"{PRODUCT_SLUG}-v1.0.0-rc.11-windows-x64-setup.exe"
            mac_name = f"{PRODUCT_SLUG}-v1.0.0-rc.11-macos-arm64.zip"

            # Include stale macOS archive + SHA256SUMS.txt to also verify idempotent resume.
            payload = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                database_id=5551234,
                is_draft=True,
                is_prerelease=True,
                assets=[
                    _win_asset_entry("1.0.0-rc.11", win_bytes),
                    _asset_entry(mac_name, b"stale-previous-mac-zip"),
                    _asset_entry("SHA256SUMS.txt", b"stale-checksums"),
                ],
            )
            harness = _OfflineHarness(
                release_view_payload=payload,
                published_releases=[
                    {"tagName": "nightly", "isDraft": False},
                    {"tagName": "v1.0.0-rc.10", "isDraft": False},
                ],
                remote_tags={"v1.0.0-rc.10": sha1},
                windows_download_bytes=win_bytes,
                macos_build_bytes=mac_bytes,
            )
            cfg = rcm.ReleaseCompletionConfig(
                tag="v1.0.0-rc.11",
                repo=GITHUB_REPO,
                repo_root=root,
                pcan_library=pcan_lib,
                sys_platform="darwin",
                machine="arm64",
                env={
                    "HOME": td,
                    "UV_NO_MANAGED_PYTHON": "1",
                    "UV_PYTHON": "/opt/homebrew/bin/python3.11",
                    "UV_PYTHON_PREFERENCE": "only-system",
                    "VIRTUAL_ENV": str(Path(td) / "stale-venv"),
                    "PYTHONPATH": str(Path(td) / "extra-py"),
                    "PYTHONHOME": str(Path(td) / "pyhome"),
                },
            )

            result = rcm.complete_macos_release(cfg, runner=harness, which=_fake_which)

            expected_win_sha = hashlib.sha256(win_bytes).hexdigest()
            expected_mac_sha = hashlib.sha256(mac_bytes).hexdigest()

            self.assertEqual(result.tag, "v1.0.0-rc.11")
            self.assertEqual(result.version, "1.0.0-rc.11")
            self.assertEqual(result.commit, sha2)
            self.assertTrue(result.prerelease)
            self.assertEqual(
                result.checksums,
                {win_name: expected_win_sha, mac_name: expected_mac_sha},
            )

            # Verify unified SHA256SUMS.txt uploaded alongside macOS .zip.
            self.assertEqual(set(harness.uploaded_files), {mac_name, "SHA256SUMS.txt"})
            self.assertEqual(harness.uploaded_files[mac_name], mac_bytes)
            sums_lines = harness.uploaded_files["SHA256SUMS.txt"].decode("ascii").splitlines()
            self.assertEqual(
                sums_lines,
                [
                    f"{expected_win_sha}  {win_name}",
                    f"{expected_mac_sha}  {mac_name}",
                ],
            )

            # Verify atomic PATCH publish targets immutable databaseId with exact metadata.
            self.assertEqual(harness.patch_endpoint, f"repos/{GITHUB_REPO}/releases/5551234")
            self.assertIs(harness.patch_payload["draft"], False)
            self.assertIs(harness.patch_payload["prerelease"], True)
            self.assertEqual(harness.patch_payload["tag_name"], "v1.0.0-rc.11")
            self.assertEqual(harness.patch_payload["target_commitish"], sha2)
            self.assertEqual(harness.patch_payload["name"], f"{PRODUCT_NAME} v1.0.0-rc.11")

            notes = str(harness.patch_payload["body"])
            self.assertIn(f"# {PRODUCT_NAME} v1.0.0-rc.11", notes)
            self.assertIn(f"Build from commit `{sha2}`.", notes)
            self.assertIn("Changes since `v1.0.0-rc.10`.", notes)
            self.assertIn("add local-draft macOS fallback", notes)
            self.assertIn(f"`{win_name}` | `{expected_win_sha}`", notes)
            self.assertIn(f"`{mac_name}` | `{expected_mac_sha}`", notes)

            # Verify exact gh command sequence including pre-upload and post-upload rechecks.
            gh_ops = [
                (cmd[1], cmd[2] if cmd[1] == "release" else cmd[3] if "--method" in cmd else "GET")
                for cmd, _env in harness.calls
                if cmd[0] == "/fake/bin/gh"
            ]
            self.assertEqual(
                gh_ops,
                [
                    ("release", "view"),
                    ("api", "GET"),
                    ("release", "list"),
                    ("api", "GET"),
                    ("release", "download"),
                    ("release", "view"),
                    ("api", "GET"),
                    ("release", "upload"),
                    ("release", "view"),
                    ("api", "PATCH"),
                ],
            )

            # Verify CI env parity on package_macos.py and version probe calls.
            build_calls = [
                (cmd, call_env)
                for cmd, call_env in harness.calls
                if "nulz/package_macos.py" in cmd or (len(cmd) >= 3 and "__version__" in cmd[2])
            ]
            self.assertEqual(len(build_calls), 3)
            for _cmd, call_env in build_calls:
                self.assertIsNotNone(call_env)
                assert call_env is not None
                self.assertEqual(call_env["UV_MANAGED_PYTHON"], "1")
                self.assertEqual(call_env["NULZ_VERSION"], "1.0.0-rc.11")
                self.assertEqual(call_env["HOME"], td)
                for forbidden in (
                    "UV_NO_MANAGED_PYTHON",
                    "UV_PYTHON",
                    "UV_PYTHON_PREFERENCE",
                    "VIRTUAL_ENV",
                    "PYTHONPATH",
                    "PYTHONHOME",
                ):
                    self.assertNotIn(forbidden, call_env)

            staging_leftovers = list((root / "tmp").glob("release-complete-*"))
            self.assertEqual(staging_leftovers, [])

    def test_complete_stable_release_with_matching_remote_tag_sets_prerelease_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, pcan_lib, sha1, sha2 = _make_repo_and_pcan(td)
            _git(root, "tag", "v1.0.0", sha2)
            win_bytes = b"win-stable-1.0.0"
            mac_bytes = b"mac-stable-1.0.0"
            payload = _draft_payload(
                tag="v1.0.0",
                target_commitish=sha2,
                database_id=777001,
                is_draft=True,
                is_prerelease=False,
                assets=[_win_asset_entry("1.0.0", win_bytes)],
            )
            harness = _OfflineHarness(
                release_view_payload=payload,
                published_releases=[{"tagName": "v1.0.0-rc.10", "isDraft": False}],
                remote_tags={"v1.0.0": sha2, "v1.0.0-rc.10": sha1},
                windows_download_bytes=win_bytes,
                macos_build_bytes=mac_bytes,
            )
            cfg = rcm.ReleaseCompletionConfig(
                tag="v1.0.0",
                repo_root=root,
                pcan_library=pcan_lib,
                sys_platform="darwin",
                machine="arm64",
                env={},
            )

            result = rcm.complete_macos_release(cfg, runner=harness, which=_fake_which)
            self.assertFalse(result.prerelease)
            self.assertEqual(harness.patch_endpoint, f"repos/{GITHUB_REPO}/releases/777001")
            self.assertIs(harness.patch_payload["draft"], False)
            self.assertIs(harness.patch_payload["prerelease"], False)

    def test_toctou_mutations_before_upload_or_before_publish_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, pcan_lib, _sha1, sha2 = _make_repo_and_pcan(td)
            win_bytes = b"original-windows-installer"
            mac_bytes = b"original-macos-zip"
            win_name = f"{PRODUCT_SLUG}-v1.0.0-rc.11-windows-x64-setup.exe"
            mac_name = f"{PRODUCT_SLUG}-v1.0.0-rc.11-macos-arm64.zip"
            base_payload = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                database_id=101,
                assets=[_win_asset_entry("1.0.0-rc.11", win_bytes)],
            )
            cfg = rcm.ReleaseCompletionConfig(
                tag="v1.0.0-rc.11",
                repo_root=root,
                pcan_library=pcan_lib,
                sys_platform="darwin",
                machine="arm64",
                env={},
            )

            # 1. Draft published concurrently before upload -> abort before upload.
            pub_pre_upload = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                database_id=101,
                is_draft=False,
                assets=[_win_asset_entry("1.0.0-rc.11", win_bytes)],
            )
            h_pub = _OfflineHarness(
                release_view_payload=base_payload,
                pre_upload_view_payload=pub_pre_upload,
                windows_download_bytes=win_bytes,
                macos_build_bytes=mac_bytes,
            )
            with self.assertRaisesRegex(RuntimeError, "not in draft state"):
                rcm.complete_macos_release(cfg, runner=h_pub, which=_fake_which)
            self.assertEqual(h_pub.uploaded_files, {})
            self.assertEqual(h_pub.patch_endpoint, "")

            # 2. Draft recreated with a different databaseId -> abort before upload.
            recreated = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                database_id=202,
                assets=[_win_asset_entry("1.0.0-rc.11", win_bytes)],
            )
            h_id = _OfflineHarness(
                release_view_payload=base_payload,
                pre_upload_view_payload=recreated,
                windows_download_bytes=win_bytes,
                macos_build_bytes=mac_bytes,
            )
            with self.assertRaisesRegex(RuntimeError, "databaseId changed"):
                rcm.complete_macos_release(cfg, runner=h_id, which=_fake_which)
            self.assertEqual(h_id.uploaded_files, {})
            self.assertEqual(h_id.patch_endpoint, "")

            # 3. Windows installer replaced concurrently before upload -> abort before upload.
            replaced_win = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                database_id=101,
                assets=[_win_asset_entry("1.0.0-rc.11", b"REPLACED-windows-installer")],
            )
            h_win = _OfflineHarness(
                release_view_payload=base_payload,
                pre_upload_view_payload=replaced_win,
                windows_download_bytes=win_bytes,
                macos_build_bytes=mac_bytes,
            )
            with self.assertRaisesRegex(RuntimeError, "changed between download and upload"):
                rcm.complete_macos_release(cfg, runner=h_win, which=_fake_which)
            self.assertEqual(h_win.uploaded_files, {})
            self.assertEqual(h_win.patch_endpoint, "")

            # 4. Post-upload verification sees mismatched digest -> abort before PATCH publish.
            bad_post_upload = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                database_id=101,
                assets=[
                    _asset_entry(win_name, win_bytes),
                    _asset_entry(mac_name, b"corrupted-after-upload"),
                    _asset_entry("SHA256SUMS.txt", b"wrong-sums"),
                ],
            )
            h_post = _OfflineHarness(
                release_view_payload=base_payload,
                post_upload_view_payload=bad_post_upload,
                windows_download_bytes=win_bytes,
                macos_build_bytes=mac_bytes,
            )
            with self.assertRaisesRegex(RuntimeError, "size mismatch|SHA-256 mismatch"):
                rcm.complete_macos_release(cfg, runner=h_post, which=_fake_which)
            self.assertEqual(h_post.patch_endpoint, "")

    def test_download_digest_mismatch_build_version_mismatch_and_upload_failure_fail_closed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, pcan_lib, _sha1, sha2 = _make_repo_and_pcan(td)
            win_bytes = b"good-windows-installer"
            payload = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=sha2,
                assets=[_win_asset_entry("1.0.0-rc.11", win_bytes)],
            )
            cfg = rcm.ReleaseCompletionConfig(
                tag="v1.0.0-rc.11",
                repo_root=root,
                pcan_library=pcan_lib,
                sys_platform="darwin",
                machine="arm64",
                env={},
            )

            h_bad_size = _OfflineHarness(
                release_view_payload=payload, windows_download_bytes=b"short"
            )
            with self.assertRaisesRegex(RuntimeError, "size mismatch"):
                rcm.complete_macos_release(cfg, runner=h_bad_size, which=_fake_which)
            self.assertFalse(any("nulz/package_macos.py" in cmd for cmd, _ in h_bad_size.calls))

            tampered = b"BAD!-windows-installer"
            assert len(tampered) == len(win_bytes)
            h_bad_sha = _OfflineHarness(
                release_view_payload=payload, windows_download_bytes=tampered
            )
            with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                rcm.complete_macos_release(cfg, runner=h_bad_sha, which=_fake_which)
            self.assertFalse(any("nulz/package_macos.py" in cmd for cmd, _ in h_bad_sha.calls))

            h_bad_ver = _OfflineHarness(
                release_view_payload=payload,
                windows_download_bytes=win_bytes,
                probe_version_override="0.0.0",
            )
            with self.assertRaisesRegex(RuntimeError, "resolved nulz.__version__"):
                rcm.complete_macos_release(cfg, runner=h_bad_ver, which=_fake_which)
            self.assertFalse(
                any(cmd[:3] == ["/fake/bin/gh", "release", "upload"] for cmd, _ in h_bad_ver.calls)
            )

            h_upload_fail = _OfflineHarness(
                release_view_payload=payload,
                windows_download_bytes=win_bytes,
                upload_exit=1,
            )
            with self.assertRaisesRegex(RuntimeError, "upload failed"):
                rcm.complete_macos_release(cfg, runner=h_upload_fail, which=_fake_which)
            self.assertEqual(h_upload_fail.patch_endpoint, "")

    def test_parse_and_verify_checksums_rejects_partial_or_corrupt_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            assets_dir = Path(td)
            win = assets_dir / "a.exe"
            mac = assets_dir / "b.zip"
            win.write_bytes(b"win-data")
            mac.write_bytes(b"mac-data")
            win_sha = hashlib.sha256(b"win-data").hexdigest()
            mac_sha = hashlib.sha256(b"mac-data").hexdigest()
            sums = assets_dir / "SHA256SUMS.txt"

            sums.write_text(f"{win_sha}  a.exe\n", encoding="ascii")
            with self.assertRaisesRegex(RuntimeError, "do not match expected"):
                rcm.parse_and_verify_checksums(
                    sums, assets_dir=assets_dir, expected_files=("a.exe", "b.zip")
                )

            sums.write_text(f"{win_sha}  a.exe\n{'0' * 64}  b.zip\n", encoding="ascii")
            with self.assertRaisesRegex(RuntimeError, "digest mismatch"):
                rcm.parse_and_verify_checksums(
                    sums, assets_dir=assets_dir, expected_files=("a.exe", "b.zip")
                )

            sums.write_text(f"{win_sha}  a.exe\n{mac_sha}  b.zip\n", encoding="ascii")
            parsed = rcm.parse_and_verify_checksums(
                sums, assets_dir=assets_dir, expected_files=("a.exe", "b.zip")
            )
            self.assertEqual(parsed, {"a.exe": win_sha, "b.zip": mac_sha})

    def test_main_cli_exit_codes_and_output(self) -> None:
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            rc = rcm.main(["--tag", "invalid-tag"])
        self.assertEqual(rc, 1)
        self.assertIn("release_complete_macos: ERROR:", err_buf.getvalue())

        fake_result = rcm.CompletionResult(
            tag="v1.0.0-rc.11",
            version="1.0.0-rc.11",
            commit="a" * 40,
            prerelease=True,
            windows_asset=f"{PRODUCT_SLUG}-v1.0.0-rc.11-windows-x64-setup.exe",
            macos_asset=f"{PRODUCT_SLUG}-v1.0.0-rc.11-macos-arm64.zip",
            checksums={},
        )
        out_buf = io.StringIO()
        with (
            mock.patch.object(rcm, "complete_macos_release", return_value=fake_result),
            redirect_stdout(out_buf),
        ):
            rc_ok = rcm.main(["--tag", "v1.0.0-rc.11"])
        self.assertEqual(rc_ok, 0)
        self.assertIn("PUBLISHED v1.0.0-rc.11", out_buf.getvalue())


class ReleaseWorkflowContractTest(unittest.TestCase):
    def test_release_workflow_supports_local_draft_fallback_contract(self) -> None:
        workflow_path = ROOT / ".github" / "workflows" / "release.yml"
        text = workflow_path.read_text(encoding="utf-8")

        macos_block = re.search(
            r"macos_runner:\n(?P<body>(?:        .*\n)+)",
            text,
        )
        self.assertIsNotNone(macos_block)
        assert macos_block is not None
        body = macos_block.group("body")
        self.assertIn('default: "macos-26"', body)
        self.assertIn("- macos-26", body)
        self.assertIn("- macos-15", body)
        self.assertIn("- local-draft", body)

        self.assertIn("if: ${{ success() && inputs.macos_runner != 'local-draft' }}", text)
        self.assertIn("needs.preflight.result == 'success'", text)
        self.assertIn("needs.package-windows.result == 'success'", text)
        self.assertIn(
            "(inputs.macos_runner == 'local-draft' && needs.package-macos.result == 'skipped')",
            text,
        )
        self.assertIn(
            "LOCAL_DRAFT: ${{ inputs.macos_runner == 'local-draft' && 'true' || 'false' }}",
            text,
        )
        self.assertIn("if: ${{ env.LOCAL_DRAFT != 'true' }}", text)
        self.assertIn('if [[ "${LOCAL_DRAFT}" == "true" ]]; then', text)
        self.assertIn("make release-complete-macos TAG=${TAG}", text)

        # Fail-closed gh release view error handling (no blanket 2>/dev/null || true).
        self.assertNotIn(
            'gh release view "${TAG}" --json isDraft --jq .isDraft 2>/dev/null || true',
            text,
        )
        self.assertIn('if [[ "${view_err}" == *"release not found"* ]]; then', text)
        self.assertIn('exit "${view_rc}"', text)
        self.assertNotIn(
            'delete-asset "${TAG}" SHA256SUMS.txt --yes 2>/dev/null || true',
            text,
        )

        # Existing draft update deletes existing assets before updating --target and uploading.
        local_draft_section = text.split('if [[ "${LOCAL_DRAFT}" == "true" ]]; then', 1)[1].split(
            'if [[ "${draft}" == "false" ]]; then', 2
        )[1]
        del_idx = local_draft_section.index(
            'gh release delete-asset "${TAG}" "${asset_name}" --yes'
        )
        edit_idx = local_draft_section.index('gh release edit "${TAG}" --target "${SOURCE_SHA}"')
        upload_idx = local_draft_section.rindex(
            'gh release upload "${TAG}" "${win_installer}" --clobber'
        )
        self.assertLess(del_idx, edit_idx)
        self.assertLess(edit_idx, upload_idx)

        makefile_text = (ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertIn("release-complete-macos:", makefile_text)
        self.assertIn("scripts/release_complete_macos.py", makefile_text)
        self.assertIn("nulz/plugins/plugin-catalog.json", text)
        self.assertIn("tmp/release/plugin-catalog.json", text)

    def test_complete_macos_release_publishes_plugin_catalog_asset_and_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, pcan_lib, sha1, sha2 = _make_repo_and_pcan(td)
            catalog_src = root / "nulz" / "plugins" / "plugin-catalog.json"
            catalog_src.parent.mkdir(parents=True, exist_ok=True)
            catalog_bytes = b'{"schema_version": "1.0", "plugins": []}\n'
            catalog_src.write_bytes(catalog_bytes)
            _git(root, "add", "nulz/plugins/plugin-catalog.json")
            _git(root, "commit", "-q", "-m", "chore(plugins): seed plugin catalog")
            head_sha = _git(root, "rev-parse", "HEAD")

            win_bytes = b"win-installer-v11"
            mac_bytes = b"mac-bundle-v11"
            draft = _draft_payload(
                tag="v1.0.0-rc.11",
                target_commitish=head_sha,
                assets=[_win_asset_entry("1.0.0-rc.11", win_bytes)],
            )
            harness = _OfflineHarness(
                release_view_payload=draft,
                published_releases=[{"tagName": "v1.0.0-rc.10", "isDraft": False}],
                remote_tags={"v1.0.0-rc.10": sha1},
                windows_download_bytes=win_bytes,
                macos_build_bytes=mac_bytes,
            )
            cfg = rcm.ReleaseCompletionConfig(
                tag="v1.0.0-rc.11",
                repo_root=root,
                pcan_library=pcan_lib,
                sys_platform="darwin",
                machine="arm64",
                env={},
            )
            res = rcm.complete_macos_release(cfg, runner=harness, which=_fake_which)

            self.assertIn("plugin-catalog.json", harness.uploaded_files)
            self.assertEqual(harness.uploaded_files["plugin-catalog.json"], catalog_bytes)
            self.assertIn("plugin-catalog.json", res.checksums)
            self.assertEqual(
                res.checksums["plugin-catalog.json"],
                hashlib.sha256(catalog_bytes).hexdigest(),
            )
            sums_text = harness.uploaded_files["SHA256SUMS.txt"].decode("utf-8")
            self.assertIn("plugin-catalog.json", sums_text)
            del sha2

    def test_release_complete_cli_is_stdlib_only(self) -> None:
        script = ROOT / "scripts" / "release_complete_macos.py"
        completed = subprocess.run(
            [sys.executable, "-I", "-S", str(script), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, msg=completed.stderr)
        self.assertIn("--tag", completed.stdout)


if __name__ == "__main__":
    unittest.main()
