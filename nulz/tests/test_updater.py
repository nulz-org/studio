"""Unit tests for the toolkit-free GitHub Releases auto-updater."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request
import zipfile

from tools.can_dashboard import PRODUCT_NAME, PRODUCT_SLUG, updater


class _FakeHttpResponse:
    def __init__(
        self,
        body: bytes,
        *,
        headers: dict[str, str] | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self._stream = io.BytesIO(body)
        self._read_error = read_error
        self.headers = headers if headers is not None else {"Content-Length": str(len(body))}

    def read(self, size: int = -1) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        return self._stream.read(size)

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_exc) -> None:
        self._stream.close()


class _FakeOpener:
    def __init__(self, routes: dict[str, bytes | Exception | _FakeHttpResponse]) -> None:
        self.routes = dict(routes)
        self.requested: list[str] = []

    def open(self, req: urllib.request.Request, timeout: float = 10.0) -> _FakeHttpResponse:
        self.requested.append(req.full_url)
        target = self.routes.get(req.full_url)
        if target is None:
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
        if isinstance(target, Exception):
            raise target
        if isinstance(target, _FakeHttpResponse):
            return target
        return _FakeHttpResponse(target)


def _make_macos_zip(
    zip_path: Path,
    *,
    app_name: str = f"{PRODUCT_NAME}.app",
    bundle_id: str = "com.github.irudoy.vhrev.vq-can-telemetry",
    version: str = "15.0.0",
    executable_name: str = PRODUCT_NAME,
    extra_entries: tuple[tuple[str, bytes, int], ...] = (),
) -> Path:
    plist_bytes = plistlib.dumps(
        {
            "CFBundleDisplayName": PRODUCT_NAME,
            "CFBundleExecutable": executable_name,
            "CFBundleIdentifier": bundle_id,
            "CFBundleName": PRODUCT_NAME,
            "CFBundleShortVersionString": version,
            "CFBundleVersion": version,
        }
    )

    def _info(name: str, mode: int) -> zipfile.ZipInfo:
        zi = zipfile.ZipInfo(name)
        zi.create_system = 3
        zi.external_attr = mode << 16
        return zi

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(_info(f"{app_name}/", stat.S_IFDIR | 0o755), b"")
        zf.writestr(_info(f"{app_name}/Contents/", stat.S_IFDIR | 0o755), b"")
        zf.writestr(_info(f"{app_name}/Contents/MacOS/", stat.S_IFDIR | 0o755), b"")
        zf.writestr(_info(f"{app_name}/Contents/Resources/", stat.S_IFDIR | 0o755), b"")
        zf.writestr(
            _info(f"{app_name}/Contents/Info.plist", stat.S_IFREG | 0o644),
            plist_bytes,
        )
        zf.writestr(
            _info(f"{app_name}/Contents/MacOS/{executable_name}", stat.S_IFREG | 0o755),
            b"#!/bin/sh\nexit 0\n",
        )
        zf.writestr(
            _info(f"{app_name}/Contents/Resources/marker.txt", stat.S_IFREG | 0o644),
            f"v{version}\n".encode("utf-8"),
        )
        for name, payload, mode in extra_entries:
            zf.writestr(_info(name, mode), payload)
    return zip_path


class SemVerAndUrlTest(unittest.TestCase):
    def test_semver_ordering_and_validation(self) -> None:
        ordered = [
            "14.8.3",
            "14.9.0-alpha.1",
            "14.9.0-alpha.2",
            "14.9.0-alpha.10",
            "14.9.0-alpha.beta",
            "14.9.0-beta.1",
            "14.9.0-rc.1",
            "14.9.0",
            "15.0.0",
        ]
        parsed = [updater.parse_semver(v) for v in ordered]
        for low, high in zip(parsed, parsed[1:]):
            self.assertLess(low, high)
            self.assertTrue(updater.is_newer_version(str(high), str(low)))
            self.assertFalse(updater.is_newer_version(str(low), str(high)))

        # Build metadata does not change SemVer precedence.
        self.assertEqual(
            updater.parse_semver("v14.9.0+build.1"),
            updater.parse_semver("14.9.0+build.2"),
        )
        self.assertTrue(updater.versions_equal("v14.9.0", "14.9.0"))
        self.assertTrue(updater.parse_semver("14.9.0-rc.1").is_prerelease)
        self.assertFalse(updater.parse_semver("14.9.0").is_prerelease)

        for bad in ("", "14.9", "14.9.0.1", "01.2.3", "1.2.3-01", "build-20261211"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    updater.parse_semver(bad)

    def test_https_url_and_redirect_validation_rejects_downgrades_and_untrusted_hosts(self) -> None:
        self.assertEqual(
            updater.validate_https_url(
                "https://api.github.com/repos/irudoy/v/releases",
                host_allowed=updater.is_allowed_api_host,
            ),
            "https://api.github.com/repos/irudoy/v/releases",
        )
        self.assertTrue(updater.is_allowed_download_host("release-assets.githubusercontent.com"))
        self.assertTrue(updater.is_allowed_download_host("objects.githubusercontent.com"))
        self.assertFalse(updater.is_allowed_download_host("githubusercontent.com"))
        self.assertFalse(updater.is_allowed_download_host("raw.githubusercontent.com"))
        self.assertFalse(updater.is_allowed_download_host("gist.githubusercontent.com"))
        self.assertFalse(updater.is_allowed_download_host("evil-githubusercontent.com"))

        for bad_url in (
            "http://api.github.com/repos/irudoy/v/releases",
            "file:///etc/passwd",
            "https://user:pass@api.github.com/repos/irudoy/v/releases",
            "https://api.github.com:8443/repos/irudoy/v/releases",
            "https://api.github.com:99999/repos/irudoy/v/releases",
            "https://api.github.com:abc/repos/irudoy/v/releases",
            "https://[api.github.com]/repos/irudoy/v/releases",
            "https://api.github.com/repos/irudoy/v\r\nX-Injected: 1",
            "https://evil.example.com/release.exe",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(updater.UpdateError):
                    updater.validate_https_url(
                        bad_url,
                        host_allowed=updater.is_allowed_download_host,
                    )

        # Packaged builds ignore VQ_UPDATE_REPO; invalid env values fall back safely in dev mode.
        with mock.patch.dict(os.environ, {"VQ_UPDATE_REPO": "attacker/evil"}):
            self.assertEqual(updater.resolve_update_repo(packaged=True), updater.GITHUB_REPO)
            self.assertEqual(updater.resolve_update_repo(packaged=False), "attacker/evil")
        with mock.patch.dict(os.environ, {"VQ_UPDATE_REPO": "not a repo"}):
            self.assertEqual(updater.resolve_update_repo(packaged=False), updater.GITHUB_REPO)

        handler = updater._SafeHttpsRedirectHandler(updater.is_allowed_download_host)
        req = urllib.request.Request(
            "https://github.com/irudoy/v/releases/download/tag/file.zip",
            headers={"Authorization": "Bearer secret"},
        )
        redirected = handler.redirect_request(
            req,
            None,
            302,
            "Found",
            {},
            "https://objects.githubusercontent.com/bucket/file.zip",
        )
        self.assertIsNotNone(redirected)
        self.assertFalse(redirected.has_header("Authorization"))

        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(
                req,
                None,
                302,
                "Found",
                {},
                "http://objects.githubusercontent.com/bucket/file.zip",
            )
        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(
                req,
                None,
                302,
                "Found",
                {},
                "https://evil.example.com/file.zip",
            )


class ReleaseParsingAndDiscoveryTest(unittest.TestCase):
    def _sample_releases(self) -> list[dict]:
        return [
            {
                "tag_name": "v16.0.0",
                "name": "Draft release",
                "draft": True,
                "prerelease": False,
                "published_at": "2026-12-14T10:00:00Z",
                "html_url": "https://github.com/irudoy/v/releases/tag/v16.0.0",
                "body": "Draft",
                "assets": [],
            },
            {
                "tag_name": "v15.1.0-rc.1",
                "name": "v15.1.0-rc.1",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-12-14T09:00:00Z",
                "html_url": "https://github.com/irudoy/v/releases/tag/v15.1.0-rc.1",
                "body": "## Pre-release notes",
                "assets": [
                    {
                        "name": f"{PRODUCT_SLUG}-v15.1.0-rc.1-macos-arm64.zip",
                        "browser_download_url": f"https://github.com/irudoy/v/releases/download/v15.1.0-rc.1/{PRODUCT_SLUG}-v15.1.0-rc.1-macos-arm64.zip",
                        "size": 1024,
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": "https://github.com/irudoy/v/releases/download/v15.1.0-rc.1/SHA256SUMS.txt",
                        "size": 128,
                    },
                ],
            },
            {
                "tag_name": "build-20261213-170443-565a3f26",
                "name": "build-20261213-170443-565a3f26",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-13T17:26:27Z",
                "html_url": "https://github.com/irudoy/v/releases/tag/build-20261213-170443-565a3f26",
                "body": "## Features\n- Auto-update support",
                "assets": [
                    {
                        "name": f"{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe",
                        "browser_download_url": f"https://github.com/irudoy/v/releases/download/build-20261213-170443-565a3f26/{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe",
                        "size": 29_000_000,
                    },
                    {
                        "name": f"{PRODUCT_SLUG}-v15.0.0-macos-arm64.zip",
                        "browser_download_url": f"https://github.com/irudoy/v/releases/download/build-20261213-170443-565a3f26/{PRODUCT_SLUG}-v15.0.0-macos-arm64.zip",
                        "size": 28_000_000,
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": "https://github.com/irudoy/v/releases/download/build-20261213-170443-565a3f26/SHA256SUMS.txt",
                        "size": 307,
                    },
                ],
            },
        ]

    def test_channel_filtering_build_tag_extraction_and_skip_version(self) -> None:
        payload = json.dumps(self._sample_releases()).encode("utf-8")
        api_url = f"https://api.github.com/repos/irudoy/v/releases?per_page={updater.DEFAULT_RELEASES_PER_PAGE}"

        win_target = updater.PlatformTarget("windows", "x64", True, "Windows x64")
        win_client = updater.UpdateClient(
            repo="irudoy/v",
            current_version="14.9.0",
            platform_target=win_target,
            is_packaged=True,
            opener_factory=lambda _fn: _FakeOpener({api_url: payload}),
        )

        # Stable channel ignores draft and prerelease, extracts 15.0.0 from build-* release assets.
        res_stable = win_client.check_for_updates(channel="stable")
        self.assertTrue(res_stable.update_available)
        self.assertTrue(res_stable.should_notify)
        self.assertIsNotNone(res_stable.latest)
        self.assertEqual(res_stable.latest.version, "15.0.0")
        self.assertIsNotNone(res_stable.latest.platform_asset)
        self.assertTrue(res_stable.latest.platform_asset.name.endswith("-windows-x64-setup.exe"))
        self.assertIsNotNone(res_stable.latest.checksums_asset)

        # Skipped version suppresses background notification while keeping update_available True.
        res_skipped = win_client.check_for_updates(channel="stable", skipped_version="15.0.0")
        self.assertTrue(res_skipped.update_available)
        self.assertTrue(res_skipped.skipped)
        self.assertFalse(res_skipped.should_notify)

        # Prerelease channel discovers v15.1.0-rc.1 on macOS arm64.
        mac_target = updater.PlatformTarget("macos", "arm64", True, "macOS arm64")
        mac_client = updater.UpdateClient(
            repo="irudoy/v",
            current_version="15.0.0",
            platform_target=mac_target,
            is_packaged=True,
            opener_factory=lambda _fn: _FakeOpener({api_url: payload}),
        )
        res_pre = mac_client.check_for_updates(channel="prerelease")
        self.assertTrue(res_pre.update_available)
        self.assertEqual(res_pre.latest.version, "15.1.0-rc.1")
        self.assertTrue(res_pre.latest.prerelease)
        self.assertTrue(res_pre.latest.platform_asset.name.endswith("-macos-arm64.zip"))

        # Up-to-date version yields update_available=False.
        up_to_date = updater.UpdateClient(
            repo="irudoy/v",
            current_version="15.0.0",
            platform_target=win_target,
            is_packaged=True,
            opener_factory=lambda _fn: _FakeOpener({api_url: payload}),
        ).check_for_updates(channel="stable")
        self.assertFalse(up_to_date.update_available)
        self.assertFalse(up_to_date.should_notify)

    def test_incomplete_newer_release_does_not_shadow_installable_release_and_pagination_works(self) -> None:
        page1_url = f"https://api.github.com/repos/irudoy/v/releases?per_page={updater.DEFAULT_RELEASES_PER_PAGE}"
        page2_url = f"https://api.github.com/repos/irudoy/v/releases?per_page={updater.DEFAULT_RELEASES_PER_PAGE}&page=2"
        # Page 1 has an incomplete v15.2.0 (missing macOS asset) and another tool's unrelated zip.
        page1_payload = json.dumps(
            [
                {
                    "tag_name": "v15.2.0",
                    "name": "v15.2.0",
                    "draft": False,
                    "prerelease": False,
                    "published_at": "2026-12-14T15:00:00Z",
                    "html_url": "https://github.com/irudoy/v/releases/tag/v15.2.0",
                    "body": "Windows only",
                    "assets": [
                        {
                            "name": "other-tool-v15.2.0-macos-arm64.zip",
                            "browser_download_url": "https://github.com/irudoy/v/releases/download/v15.2.0/other-tool-v15.2.0-macos-arm64.zip",
                            "size": 100,
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "browser_download_url": "https://github.com/irudoy/v/releases/download/v15.2.0/SHA256SUMS.txt",
                            "size": 100,
                        },
                    ],
                }
            ]
        ).encode("utf-8")
        # Page 2 has the installable macOS arm64 release v15.0.0.
        page2_payload = json.dumps(self._sample_releases()).encode("utf-8")
        mac_target = updater.PlatformTarget("macos", "arm64", True, "macOS arm64")
        opener = _FakeOpener(
            {
                page1_url: _FakeHttpResponse(
                    page1_payload,
                    headers={"Link": f'<{page2_url}>; rel="next"'},
                ),
                page2_url: _FakeHttpResponse(page2_payload, headers={}),
            }
        )
        client = updater.UpdateClient(
            repo="irudoy/v",
            current_version="14.9.0",
            platform_target=mac_target,
            is_packaged=True,
            opener_factory=lambda _fn: opener,
        )
        result = client.check_for_updates(channel="stable")
        self.assertTrue(result.update_available)
        self.assertTrue(result.should_notify)
        self.assertIsNotNone(result.latest)
        self.assertEqual(result.latest.version, "15.0.0")
        self.assertEqual(opener.requested, [page1_url, page2_url])

        # If ONLY the incomplete release exists, should_notify must stay False.
        only_incomplete_client = updater.UpdateClient(
            repo="irudoy/v",
            current_version="14.9.0",
            platform_target=mac_target,
            is_packaged=True,
            opener_factory=lambda _fn: _FakeOpener({page1_url: page1_payload}),
        )
        res_inc = only_incomplete_client.check_for_updates(channel="stable")
        self.assertTrue(res_inc.update_available)
        self.assertFalse(res_inc.should_notify)
        self.assertIsNone(res_inc.latest.platform_asset)


class ChecksumAndDownloadTest(unittest.TestCase):
    def test_parse_sha256sums_valid_and_fail_closed_cases(self) -> None:
        digest = "a" * 64
        parsed = updater.parse_sha256sums(f"\ufeff# comment\n{digest}  ./app.zip\n")
        self.assertEqual(parsed, {"app.zip": digest})

        for bad in (
            "",
            "not-a-hash  app.zip\n",
            f"{digest}  ../escape.zip\n",
            f"{digest}  subdir/app.zip\n",
            f"{'a' * 64}  app.zip\n{'b' * 64}  app.zip\n",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(updater.ChecksumError):
                    updater.parse_sha256sums(bad)

    def test_download_fails_closed_on_missing_manifest_or_digest_mismatch(self) -> None:
        asset_bytes = b"installer-payload-bytes-12345"
        good_digest = hashlib.sha256(asset_bytes).hexdigest()
        bad_digest = "0" * 64
        asset_name = f"{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe"
        asset_url = f"https://github.com/irudoy/v/releases/download/v15.0.0/{asset_name}"
        sums_url = "https://github.com/irudoy/v/releases/download/v15.0.0/SHA256SUMS.txt"

        asset = updater.ReleaseAsset(name=asset_name, download_url=asset_url, size=len(asset_bytes))
        sums_asset = updater.ReleaseAsset(name="SHA256SUMS.txt", download_url=sums_url, size=100)

        # 1. Missing SHA256SUMS manifest fails before downloading binary.
        opener_no_sums = _FakeOpener({asset_url: asset_bytes})
        client_no_sums = updater.UpdateClient(
            repo="irudoy/v",
            current_version="14.9.0",
            platform_target=updater.PlatformTarget("windows", "x64", True, "Windows x64"),
            opener_factory=lambda _fn: opener_no_sums,
        )
        rel_no_sums = updater.ReleaseInfo(
            tag_name="v15.0.0",
            name="v15.0.0",
            version="15.0.0",
            semver=updater.parse_semver("15.0.0"),
            prerelease=False,
            published_at="",
            html_url="",
            body="",
            platform_asset=asset,
            checksums_asset=None,
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(updater.ChecksumError):
                client_no_sums.download_and_verify(rel_no_sums, staging_root=Path(tmp))
            self.assertEqual(opener_no_sums.requested, [])

        # 2. Mismatched SHA-256 deletes temporary .part file and never writes final file.
        rel_with_sums = updater.ReleaseInfo(
            tag_name="v15.0.0",
            name="v15.0.0",
            version="15.0.0",
            semver=updater.parse_semver("15.0.0"),
            prerelease=False,
            published_at="",
            html_url="",
            body="",
            platform_asset=asset,
            checksums_asset=sums_asset,
        )
        opener_bad = _FakeOpener(
            {
                sums_url: f"{bad_digest}  {asset_name}\n".encode("ascii"),
                asset_url: asset_bytes,
            }
        )
        client_bad = updater.UpdateClient(
            repo="irudoy/v",
            current_version="14.9.0",
            platform_target=updater.PlatformTarget("windows", "x64", True, "Windows x64"),
            opener_factory=lambda _fn: opener_bad,
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(updater.ChecksumError):
                client_bad.download_and_verify(rel_with_sums, staging_root=Path(tmp))
            self.assertEqual(list(Path(tmp).rglob("*setup.exe*")), [])

        # 3. API digest disagreeing with SHA256SUMS fails closed before binary download.
        asset_conflict = updater.ReleaseAsset(
            name=asset_name,
            download_url=asset_url,
            size=len(asset_bytes),
            api_digest=f"sha256:{bad_digest}",
        )
        rel_conflict = updater.ReleaseInfo(
            tag_name="v15.0.0",
            name="v15.0.0",
            version="15.0.0",
            semver=updater.parse_semver("15.0.0"),
            prerelease=False,
            published_at="",
            html_url="",
            body="",
            platform_asset=asset_conflict,
            checksums_asset=sums_asset,
        )
        opener_conflict = _FakeOpener(
            {
                sums_url: f"{good_digest}  {asset_name}\n".encode("ascii"),
                asset_url: asset_bytes,
            }
        )
        client_conflict = updater.UpdateClient(
            repo="irudoy/v",
            current_version="14.9.0",
            platform_target=updater.PlatformTarget("windows", "x64", True, "Windows x64"),
            opener_factory=lambda _fn: opener_conflict,
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(updater.ChecksumError):
                client_conflict.download_and_verify(rel_conflict, staging_root=Path(tmp))
            self.assertEqual(opener_conflict.requested, [sums_url])

        # 4. Valid download verifies SHA-256 and reports progress; cancellation cleans up.
        progress_events: list[tuple[int, int]] = []
        opener_ok = _FakeOpener(
            {
                sums_url: f"{good_digest}  {asset_name}\n".encode("ascii"),
                asset_url: asset_bytes,
            }
        )
        client_ok = updater.UpdateClient(
            repo="irudoy/v",
            current_version="14.9.0",
            platform_target=updater.PlatformTarget("windows", "x64", True, "Windows x64"),
            opener_factory=lambda _fn: opener_ok,
        )
        with tempfile.TemporaryDirectory() as tmp:
            verified = client_ok.download_and_verify(
                rel_with_sums,
                staging_root=Path(tmp),
                on_progress=lambda done, total: progress_events.append((done, total)),
            )
            self.assertEqual(verified.sha256, good_digest)
            self.assertTrue(verified.path.is_file())
            self.assertEqual(verified.path.read_bytes(), asset_bytes)
            self.assertGreaterEqual(len(progress_events), 1)
            self.assertEqual(progress_events[-1], (len(asset_bytes), len(asset_bytes)))

        cancel_ev = threading.Event()
        cancel_ev.set()
        opener_cancel = _FakeOpener(
            {
                sums_url: f"{good_digest}  {asset_name}\n".encode("ascii"),
                asset_url: asset_bytes,
            }
        )
        client_cancel = updater.UpdateClient(
            repo="irudoy/v",
            current_version="14.9.0",
            platform_target=updater.PlatformTarget("windows", "x64", True, "Windows x64"),
            opener_factory=lambda _fn: opener_cancel,
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(updater.UpdateCancelledError):
                client_cancel.download_and_verify(
                    rel_with_sums,
                    staging_root=Path(tmp),
                    cancel_event=cancel_ev,
                )
            # Pre-cancelled download must make zero network requests.
            self.assertEqual(opener_cancel.requested, [])

        # 5. Mid-stream network error maps to NetworkUpdateError and cleans up .part file.
        opener_mid_err = _FakeOpener(
            {
                sums_url: f"{good_digest}  {asset_name}\n".encode("ascii"),
                asset_url: _FakeHttpResponse(
                    b"",
                    read_error=http.client.IncompleteRead(b"partial", 100),
                ),
            }
        )
        client_mid_err = updater.UpdateClient(
            repo="irudoy/v",
            current_version="14.9.0",
            platform_target=updater.PlatformTarget("windows", "x64", True, "Windows x64"),
            opener_factory=lambda _fn: opener_mid_err,
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(updater.NetworkUpdateError):
                client_mid_err.download_and_verify(rel_with_sums, staging_root=Path(tmp))
            self.assertEqual(list(Path(tmp).rglob("*.part")), [])

        # 6. verify_file_sha256 refuses symlinks (fail-closed).
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.bin"
            real.write_bytes(asset_bytes)
            link = Path(tmp) / "link.bin"
            link.symlink_to(real)
            with self.assertRaises(updater.ChecksumError):
                updater.verify_file_sha256(link, good_digest)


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
                    download_url=f"https://github.com/irudoy/v/releases/download/v15.0.0/{exe_path.name}",
                    size=exe_path.stat().st_size,
                ),
                checksums_asset=None,
            )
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
                extra_entries=((f"{PRODUCT_NAME}.app/Contents/info.plist", b"dup", stat.S_IFREG | 0o644),),
            )
            with self.assertRaises(updater.UpdateError):
                updater.validate_macos_zip_archive(dup_zip)

            fifo_zip = root / "fifo.zip"
            _make_macos_zip(
                fifo_zip,
                extra_entries=((f"{PRODUCT_NAME}.app/Contents/Resources/pipe", b"", stat.S_IFIFO | 0o644),),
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
                        "CFBundleIdentifier": "com.github.irudoy.vhrev.vq-can-telemetry",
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
                    download_url=f"https://github.com/irudoy/v/releases/download/v15.0.0/{zip_path.name}",
                    size=zip_path.stat().st_size,
                ),
                checksums_asset=None,
            )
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
                        if info.is_dir():
                            dest.mkdir(parents=True, exist_ok=True)
                        else:
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_bytes(zf.read(info))
                            mode = (info.external_attr >> 16) & 0o777
                            if mode:
                                dest.chmod(mode)

            # Preserve an unrelated user backup bundle and verify stage_root lives on target's filesystem.
            user_backup = target_app.with_name(f"{target_app.stem}.backup{target_app.suffix}")
            user_backup.mkdir()
            (user_backup / "keep.txt").write_text("user-copy", encoding="utf-8")

            # Use a child process that exits immediately so the helper script doesn't wait 30s.
            exited = subprocess.Popen([sys.executable, "-c", "pass"])
            exited.wait()
            script_path = updater.stage_macos_zip_update(
                dl,
                target_app,
                parent_pid=exited.pid,
                verify_codesign=True,
                extractor=_extract,
                codesign_runner=lambda _cmd: None,
                relaunch=False,
            )
            self.assertEqual(script_path.parent.parent, target_app.parent.resolve())
            res = subprocess.run(["/bin/sh", str(script_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(
                (target_app / "Contents/Resources/marker.txt").read_text(encoding="utf-8"),
                "v15.0.0\n",
            )
            self.assertTrue((user_backup / "keep.txt").is_file())
            self.assertFalse(script_path.parent.exists())

            # Rollback safety: even if a partial TARGET directory was left behind by a failed mv,
            # rollback deletes the partial TARGET, restores BACKUP, and cleans up STAGE_ROOT via trap.
            rollback_stage = root / "rollback_stage"
            rollback_stage.mkdir()
            missing_staged = rollback_stage / "missing.app"
            rb_script = rollback_stage / "rb.sh"
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            mv_wrapper = fake_bin / "mv"
            mv_wrapper.write_text(
                "#!/bin/sh\n"
                f'if [ "$1" = "{missing_staged}" ]; then mkdir -p "$2/partial"; exit 1; fi\n'
                'exec /bin/mv "$@"\n',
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
                ),
                encoding="utf-8",
            )
            rb_script.chmod(0o700)
            env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
            rb_res = subprocess.run(["/bin/sh", str(rb_script)], env=env, capture_output=True, text=True, timeout=15)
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


if __name__ == "__main__":
    unittest.main()
