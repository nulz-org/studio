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

from nulz import PRODUCT_NAME, PRODUCT_SLUG, updater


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
    bundle_id: str = updater.DEFAULT_MACOS_BUNDLE_ID,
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
                "https://api.github.com/repos/nulz-org/studio/releases",
                host_allowed=updater.is_allowed_api_host,
            ),
            "https://api.github.com/repos/nulz-org/studio/releases",
        )
        self.assertTrue(updater.is_allowed_download_host("release-assets.githubusercontent.com"))
        self.assertTrue(updater.is_allowed_download_host("objects.githubusercontent.com"))
        self.assertFalse(updater.is_allowed_download_host("githubusercontent.com"))
        self.assertFalse(updater.is_allowed_download_host("raw.githubusercontent.com"))
        self.assertFalse(updater.is_allowed_download_host("gist.githubusercontent.com"))
        self.assertFalse(updater.is_allowed_download_host("evil-githubusercontent.com"))

        for bad_url in (
            "http://api.github.com/repos/nulz-org/studio/releases",
            "file:///etc/passwd",
            "https://user:pass@api.github.com/repos/nulz-org/studio/releases",
            "https://api.github.com:8443/repos/nulz-org/studio/releases",
            "https://api.github.com:99999/repos/nulz-org/studio/releases",
            "https://api.github.com:abc/repos/nulz-org/studio/releases",
            "https://[api.github.com]/repos/nulz-org/studio/releases",
            "https://api.github.com/repos/nulz-org/studio\r\nX-Injected: 1",
            "https://evil.example.com/release.exe",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(updater.UpdateError):
                    updater.validate_https_url(
                        bad_url,
                        host_allowed=updater.is_allowed_download_host,
                    )

        # Packaged builds ignore NULZ_UPDATE_REPO; invalid env values fall back safely in dev mode.
        with mock.patch.dict(os.environ, {"NULZ_UPDATE_REPO": "attacker/evil"}):
            self.assertEqual(updater.resolve_update_repo(packaged=True), updater.GITHUB_REPO)
            self.assertEqual(updater.resolve_update_repo(packaged=False), "attacker/evil")
        with mock.patch.dict(os.environ, {"NULZ_UPDATE_REPO": "not a repo"}):
            self.assertEqual(updater.resolve_update_repo(packaged=False), updater.GITHUB_REPO)

        handler = updater._SafeHttpsRedirectHandler(updater.is_allowed_download_host)
        req = urllib.request.Request(
            "https://github.com/nulz-org/studio/releases/download/tag/file.zip",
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
                "html_url": "https://github.com/nulz-org/studio/releases/tag/v16.0.0",
                "body": "Draft",
                "assets": [],
            },
            {
                "tag_name": "v15.1.0-rc.1",
                "name": "v15.1.0-rc.1",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-12-14T09:00:00Z",
                "html_url": "https://github.com/nulz-org/studio/releases/tag/v15.1.0-rc.1",
                "body": "## Pre-release notes",
                "assets": [
                    {
                        "name": f"{PRODUCT_SLUG}-v15.1.0-rc.1-macos-arm64.zip",
                        "browser_download_url": f"https://github.com/nulz-org/studio/releases/download/v15.1.0-rc.1/{PRODUCT_SLUG}-v15.1.0-rc.1-macos-arm64.zip",
                        "size": 1024,
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": "https://github.com/nulz-org/studio/releases/download/v15.1.0-rc.1/SHA256SUMS.txt",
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
                "html_url": "https://github.com/nulz-org/studio/releases/tag/build-20261213-170443-565a3f26",
                "body": "## Features\n- Auto-update support",
                "assets": [
                    {
                        "name": f"{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe",
                        "browser_download_url": f"https://github.com/nulz-org/studio/releases/download/build-20261213-170443-565a3f26/{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe",
                        "size": 29_000_000,
                    },
                    {
                        "name": f"{PRODUCT_SLUG}-v15.0.0-macos-arm64.zip",
                        "browser_download_url": f"https://github.com/nulz-org/studio/releases/download/build-20261213-170443-565a3f26/{PRODUCT_SLUG}-v15.0.0-macos-arm64.zip",
                        "size": 28_000_000,
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": "https://github.com/nulz-org/studio/releases/download/build-20261213-170443-565a3f26/SHA256SUMS.txt",
                        "size": 307,
                    },
                ],
            },
        ]

    def test_channel_filtering_build_tag_extraction_and_skip_version(self) -> None:
        payload = json.dumps(self._sample_releases()).encode("utf-8")
        api_url = f"https://api.github.com/repos/nulz-org/studio/releases?per_page={updater.DEFAULT_RELEASES_PER_PAGE}"

        win_target = updater.PlatformTarget("windows", "x64", True, "Windows x64")
        win_client = updater.UpdateClient(
            repo="nulz-org/studio",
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
            repo="nulz-org/studio",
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
            repo="nulz-org/studio",
            current_version="15.0.0",
            platform_target=win_target,
            is_packaged=True,
            opener_factory=lambda _fn: _FakeOpener({api_url: payload}),
        ).check_for_updates(channel="stable")
        self.assertFalse(up_to_date.update_available)
        self.assertFalse(up_to_date.should_notify)

    def test_incomplete_newer_release_does_not_shadow_installable_release_and_pagination_works(self) -> None:
        page1_url = f"https://api.github.com/repos/nulz-org/studio/releases?per_page={updater.DEFAULT_RELEASES_PER_PAGE}"
        page2_url = f"https://api.github.com/repos/nulz-org/studio/releases?per_page={updater.DEFAULT_RELEASES_PER_PAGE}&page=2"
        # Page 1 has an incomplete v15.2.0 (missing macOS asset) and another tool's unrelated zip.
        page1_payload = json.dumps(
            [
                {
                    "tag_name": "v15.2.0",
                    "name": "v15.2.0",
                    "draft": False,
                    "prerelease": False,
                    "published_at": "2026-12-14T15:00:00Z",
                    "html_url": "https://github.com/nulz-org/studio/releases/tag/v15.2.0",
                    "body": "Windows only",
                    "assets": [
                        {
                            "name": "other-tool-v15.2.0-macos-arm64.zip",
                            "browser_download_url": "https://github.com/nulz-org/studio/releases/download/v15.2.0/other-tool-v15.2.0-macos-arm64.zip",
                            "size": 100,
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "browser_download_url": "https://github.com/nulz-org/studio/releases/download/v15.2.0/SHA256SUMS.txt",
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
            repo="nulz-org/studio",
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
            repo="nulz-org/studio",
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
        asset_url = f"https://github.com/nulz-org/studio/releases/download/v15.0.0/{asset_name}"
        sums_url = "https://github.com/nulz-org/studio/releases/download/v15.0.0/SHA256SUMS.txt"

        asset = updater.ReleaseAsset(name=asset_name, download_url=asset_url, size=len(asset_bytes))
        sums_asset = updater.ReleaseAsset(name="SHA256SUMS.txt", download_url=sums_url, size=100)

        # 1. Missing SHA256SUMS manifest fails before downloading binary.
        opener_no_sums = _FakeOpener({asset_url: asset_bytes})
        client_no_sums = updater.UpdateClient(
            repo="nulz-org/studio",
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
            repo="nulz-org/studio",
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
            repo="nulz-org/studio",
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
            repo="nulz-org/studio",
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
            repo="nulz-org/studio",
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
            repo="nulz-org/studio",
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
                    download_url=f"https://github.com/nulz-org/studio/releases/download/v15.0.0/{exe_path.name}",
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
                            os.symlink(zf.read(info).decode("utf-8"), dest)
                        elif info.is_dir():
                            dest.mkdir(parents=True, exist_ok=True)
                        else:
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_bytes(zf.read(info))
                            perm = mode & 0o777
                            if perm:
                                dest.chmod(perm)

            # Preserve an unrelated user backup bundle and verify stage_root lives on target's filesystem.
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
            res = subprocess.run(["/bin/sh", str(script_path)], capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(
                (target_app / "Contents/Resources/marker.txt").read_text(encoding="utf-8"),
                "v15.0.0\n",
            )
            self.assertTrue((user_backup / "keep.txt").is_file())
            self.assertFalse(script_path.parent.exists())

            # Rollback safety: even if a partial TARGET directory was left behind by a failed mv,
            # rollback deletes the partial TARGET, restores BACKUP, logs the failure, and cleans STAGE_ROOT.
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
            rb_res = subprocess.run(["/bin/sh", str(rb_script)], capture_output=True, text=True, timeout=15)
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
                zf.writestr("App.app/Contents/Frameworks/QtCore.framework/Versions/A/QtCore", b"bin")
                cur = zipfile.ZipInfo("App.app/Contents/Frameworks/QtCore.framework/Versions/Current")
                cur.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(cur, "A")
                top = zipfile.ZipInfo("App.app/Contents/Frameworks/QtCore.framework/QtCore")
                top.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(top, "Versions/Current/QtCore")
            self.assertEqual(updater.validate_macos_zip_archive(valid_fw), "App.app")

            # 2. Case-insensitive symlink traversal bypass (Contents/A -> .. + Contents/a/B -> ../..).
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
            # _rmtree_force removes both 0o555 and 0o000 directory trees without altering parent mode.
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

            # macOS replace script survives an unwritable/missing log_path and never follows symlink log_path.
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
                            os.symlink(sentinel, bad_log)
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
                        run_res = subprocess.run(["/bin/sh", str(sc)], capture_output=True, text=True, timeout=15)
                        self.assertEqual(run_res.returncode, 0, msg=run_res.stderr)
                        self.assertEqual((tgt / "Contents" / "v.txt").read_text(encoding="utf-8"), "new")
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
            with mock.patch(
                "nulz.updater.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="codesign", timeout=30),
            ):
                with self.assertRaises(updater.UpdateError):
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
        sums_text = f"{sha}  {PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe\n".encode("utf-8")

        routes = {
            sums_url: _FakeHttpResponse(sums_text),
            bin_url: _FakeHttpResponse(full_payload[:5], headers={"Content-Length": str(len(full_payload))}),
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
            bin_url: _FakeHttpResponse(full_payload, headers={"Content-Length": str(len(full_payload))}),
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
                return None

            def write(self, _data):
                raise OSError("No space left on device")

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("nulz.updater.os.fdopen", side_effect=lambda fd, _m: _FailingWriteFile(fd)):
                with self.assertRaises(updater.UpdateError) as disk_ctx:
                    disk_client.download_and_verify(rel, staging_root=Path(tmp))
                self.assertNotIsInstance(disk_ctx.exception, updater.NetworkUpdateError)
                self.assertIn("Failed to write", str(disk_ctx.exception))

        # 2. HTTP 429 is reported as rate limit and HTTPError is closed.
        closed_flag: list[bool] = []

        class _RateLimitOpener:
            def open(self, req, timeout=10.0):
                err = urllib.error.HTTPError(
                    req.full_url,
                    429,
                    "Too Many Requests",
                    {"Retry-After": "60"},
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
        self.assertEqual(next_link, "https://api.github.com/repos/nulz-org/studio/releases?per_page=50&page=2")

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
            {},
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
            "- **dashboard** – keep macOS File/App menu persistent across menubar rebuilds (`7b62e358f`)\r\n\r\n"
            "## Artifacts\r\n\r\n"
            "| Artifact | File | SHA-256 |\r\n"
            "| --- | --- | --- |\r\n"
            f"| macOS arm64 Dashboard v14.10.2 | `{PRODUCT_SLUG}-v14.10.2-macos-arm64.zip` | `9fa9004` |\r\n\r\n"
            "The checksums are also available in `SHA256SUMS.txt`.\r\n"
        )
        cleaned = updater.extract_changelog_markdown(ci_body)
        self.assertEqual(
            cleaned,
            "## Fixes\n\n- **dashboard** – keep macOS File/App menu persistent across menubar rebuilds",
        )

        # Hand-written release notes and fenced code blocks remain intact.
        manual_body = "## Highlights\n- Faster replay\n\n```markdown\n## Artifacts\nkeep inside fence\n```"
        self.assertEqual(updater.extract_changelog_markdown(manual_body), manual_body)

        # Inline triple-backtick code span does not trap parser in fence mode, and linked commit hashes strip cleanly.
        inline_and_linked = (
            "## Fixes\n"
            "- Keep ```inline``` code safe ([7b62e35](https://github.com/nulz-org/studio/commit/7b62e35))\n\n"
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
        def _mk_rel(ver: str, note: str, pub: str) -> dict:
            return {
                "tag_name": f"v{ver}",
                "name": f"v{ver}",
                "draft": False,
                "prerelease": False,
                "published_at": pub,
                "html_url": f"https://github.com/nulz-org/studio/releases/tag/v{ver}",
                "body": f"Build from commit `1111111`.\n\n## Changes\n- {note}\n\n## Artifacts\n| File |\n",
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
        self.assertEqual([r.version for r in res.releases_between], ["14.21.0", "14.20.1", "14.20.0"])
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
