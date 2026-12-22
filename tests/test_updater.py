"""Unit tests for the toolkit-free GitHub Releases auto-updater."""

from __future__ import annotations

import hashlib
import http.client
import itertools
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

from nulz import PRODUCT_SLUG, updater
from tests._updater_helpers import (
    _FakeHttpResponse,
    _FakeOpener,
)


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
        for low, high in itertools.pairwise(parsed):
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
            with self.subTest(bad=bad), self.assertRaises(ValueError):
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
            with self.subTest(url=bad_url), self.assertRaises(updater.UpdateError):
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
            http.client.HTTPMessage(),
            "https://objects.githubusercontent.com/bucket/file.zip",
        )
        self.assertIsNotNone(redirected)
        assert redirected is not None
        self.assertFalse(redirected.has_header("Authorization"))

        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(
                req,
                None,
                302,
                "Found",
                http.client.HTTPMessage(),
                "http://objects.githubusercontent.com/bucket/file.zip",
            )
        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(
                req,
                None,
                302,
                "Found",
                http.client.HTTPMessage(),
                "https://evil.example.com/file.zip",
            )


class ReleaseParsingAndDiscoveryTest(unittest.TestCase):
    def _sample_releases(self) -> list[dict[str, Any]]:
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
        assert res_stable.latest is not None
        self.assertEqual(res_stable.latest.version, "15.0.0")
        self.assertIsNotNone(res_stable.latest.platform_asset)
        assert res_stable.latest.platform_asset is not None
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
        assert res_pre.latest is not None
        self.assertEqual(res_pre.latest.version, "15.1.0-rc.1")
        self.assertTrue(res_pre.latest.prerelease)
        assert res_pre.latest.platform_asset is not None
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

    def test_incomplete_newer_release_does_not_shadow_installable_release_and_pagination_works(
        self,
    ) -> None:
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
        assert result.latest is not None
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
        assert res_inc.latest is not None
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
            with self.subTest(bad=bad), self.assertRaises(updater.ChecksumError):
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


if __name__ == "__main__":
    unittest.main()
