"""Tests for per-release plugin catalog API compatibility (release_api_versions)."""

from __future__ import annotations

import hashlib
import io
import json
import unittest
from typing import Any

from nulz.plugins.api import PLUGIN_API_VERSION, is_api_compatible
from nulz.plugins.catalog import check_plugin_updates
from nulz.plugins.catalog_models import (
    CatalogEntry,
    PluginCatalogError,
    ReleaseApiVersionRule,
    _parse_catalog_payload,
    load_bundled_catalog,
    resolve_plugin_releases,
)
from nulz.plugins.catalog_remote import (
    _merge_catalog_entries,
    load_cached_catalog,
    refresh_catalog_from_github_releases,
    save_catalog_cache,
)
from scripts import check_hygiene


class _FakeHttpResponse(io.BytesIO):
    def __init__(self, body: bytes, *, status: int = 200, headers: dict[str, str] | None = None):
        super().__init__(body)
        self.status = status
        self.headers = headers or {}


def _release_payload(tag: str, asset_name: str, *, published_at: str) -> dict[str, Any]:
    return {
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "published_at": published_at,
        "html_url": f"https://github.com/acme/plug/releases/tag/{tag}",
        "body": f"Release {tag}",
        "assets": [
            {
                "name": asset_name,
                "browser_download_url": f"https://github.com/acme/plug/releases/download/{tag}/{asset_name}",
                "size": 1024,
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": f"https://github.com/acme/plug/releases/download/{tag}/SHA256SUMS.txt",
                "size": 128,
            },
        ],
    }


class CatalogReleaseCompatibilityTest(unittest.TestCase):
    def test_release_api_version_rule_parsing_sorting_and_resolution(self) -> None:
        payload = {
            "schema_version": "1.0",
            "plugins": [
                {
                    "plugin_id": "acme.multi",
                    "name": "Acme Multi",
                    "github_repo": "acme/multi",
                    "asset_prefix": "acme-multi-",
                    "asset_suffix": ".zip",
                    "api_version": "1.3",
                    "release_api_versions": [
                        {"min_version": "2.0.0", "api_version": "1.3"},
                        {"min_version": "1.0.0", "api_version": "1.0"},
                        {"min_version": "1.5.0", "api_version": "1.2"},
                    ],
                }
            ],
        }
        entries = _parse_catalog_payload(payload)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(
            [(r.min_version, r.api_version) for r in entry.release_api_versions],
            [("1.0.0", "1.0"), ("1.5.0", "1.2"), ("2.0.0", "1.3")],
        )
        self.assertEqual(entry.api_version_for_release("1.2.3"), "1.0")
        self.assertEqual(entry.api_version_for_release("1.5.0"), "1.2")
        self.assertEqual(entry.api_version_for_release("1.9.9"), "1.2")
        self.assertEqual(entry.api_version_for_release("2.0.0"), "1.3")
        # Below lowest min_version falls back to entry.api_version.
        self.assertEqual(entry.api_version_for_release("0.9.0"), "1.3")
        self.assertTrue(entry.has_compatible_api_version("1.2"))
        self.assertTrue(entry.has_compatible_api_version("1.0"))
        self.assertFalse(entry.has_compatible_api_version("2.0"))
        self.assertEqual(entry.min_api_version(), "1.0")

        # Round-trip via to_dict preserves release_api_versions cleanly.
        roundtrip = _parse_catalog_payload({"schema_version": "1.0", "plugins": [entry.to_dict()]})
        self.assertEqual(roundtrip[0].release_api_versions, entry.release_api_versions)

        # Invalid rule shape fails closed.
        bad_payload = {
            "schema_version": "1.0",
            "plugins": [
                {
                    "plugin_id": "acme.bad",
                    "name": "Bad",
                    "api_version": "1.0",
                    "release_api_versions": "not-a-list",
                }
            ],
        }
        with self.assertRaises(PluginCatalogError):
            _parse_catalog_payload(bad_payload)

    def test_resolve_plugin_releases_filters_by_host_api_across_pages(self) -> None:
        entry = CatalogEntry(
            plugin_id="acme.multi",
            name="Acme Multi",
            github_repo="acme/plug",
            asset_prefix="acme-plug-",
            asset_suffix=".zip",
            api_version="1.3",
            release_api_versions=(
                ReleaseApiVersionRule("1.0.0", "1.0"),
                ReleaseApiVersionRule("1.5.0", "1.2"),
                ReleaseApiVersionRule("2.0.0", "1.3"),
            ),
        )
        page1 = [
            _release_payload("v2.1.0", "acme-plug-v2.1.0.zip", published_at="2026-06-01T00:00:00Z"),
            _release_payload("v2.0.0", "acme-plug-v2.0.0.zip", published_at="2026-05-01T00:00:00Z"),
        ]
        page2 = [
            _release_payload("v1.8.0", "acme-plug-v1.8.0.zip", published_at="2026-04-01T00:00:00Z"),
            _release_payload("v1.2.0", "acme-plug-v1.2.0.zip", published_at="2026-03-01T00:00:00Z"),
        ]
        urls_requested: list[str] = []

        def _fake_urlopen(req: Any, timeout: float = 0.0) -> _FakeHttpResponse:
            del timeout
            url = req.full_url if hasattr(req, "full_url") else str(req)
            urls_requested.append(url)
            if "page=2" in url:
                return _FakeHttpResponse(json.dumps(page2).encode("utf-8"))
            next_link = (
                '<https://api.github.com/repos/acme/plug/releases?per_page=30&page=2>; rel="next"'
            )
            return _FakeHttpResponse(
                json.dumps(page1).encode("utf-8"),
                headers={"Link": next_link},
            )

        # Host API 1.2 skips v2.1.0/v2.0.0 on page 1, fetches page 2, and selects v1.8.0 (API 1.2).
        rels_12, _ = resolve_plugin_releases(
            entry, urlopen_fn=_fake_urlopen, host_api_version="1.2"
        )
        self.assertEqual([r.version for r in rels_12], ["1.8.0", "1.2.0"])
        self.assertEqual(rels_12[0].api_version, "1.2")
        self.assertEqual(rels_12[1].api_version, "1.0")
        self.assertEqual(len(urls_requested), 2)

        # Host API 1.1 skips v2.x and v1.8.0 (API 1.2) and selects v1.2.0 (API 1.0).
        rels_11, _ = resolve_plugin_releases(
            entry, urlopen_fn=_fake_urlopen, host_api_version="1.1"
        )
        self.assertEqual([r.version for r in rels_11], ["1.2.0"])
        self.assertEqual(rels_11[0].api_version, "1.0")

        # Entry with NO compatible rule fails BEFORE any HTTP request.
        strict_entry = CatalogEntry(
            plugin_id="acme.future",
            name="Future Only",
            github_repo="acme/plug",
            asset_prefix="acme-plug-",
            api_version="1.5",
            release_api_versions=(ReleaseApiVersionRule("1.0.0", "1.4"),),
        )
        called = False

        def _should_not_fetch(*_args: object, **_kwargs: object) -> _FakeHttpResponse:
            nonlocal called
            called = True
            return _FakeHttpResponse(b"[]")

        with self.assertRaises(PluginCatalogError):
            resolve_plugin_releases(
                strict_entry, urlopen_fn=_should_not_fetch, host_api_version="1.2"
            )
        self.assertFalse(called)

    def test_remote_catalog_does_not_overlay_incompatible_entry_over_bundled(self) -> None:
        import tempfile
        from pathlib import Path

        bundled = load_bundled_catalog()
        self.assertGreaterEqual(len(bundled), 1)
        bundled_first = bundled[0]

        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / "catalog-cache.json"

            # Remote catalog bumps bundled plugin to API 1.4 WITHOUT compatible rules.
            incompat_remote_doc = {
                "schema_version": "1.0",
                "plugins": [
                    {
                        "plugin_id": bundled_first.plugin_id,
                        "name": "Future Incompatible Override",
                        "github_repo": bundled_first.github_repo,
                        "asset_prefix": bundled_first.asset_prefix,
                        "asset_suffix": bundled_first.asset_suffix,
                        "api_version": "1.4",
                    }
                ],
            }
            cat_bytes = json.dumps(incompat_remote_doc).encode("utf-8")
            cat_sha = hashlib.sha256(cat_bytes).hexdigest()
            sums_bytes = f"{cat_sha}  plugin-catalog.json\n".encode()

            releases_json = json.dumps(
                [
                    {
                        "tag_name": "v2.0.0",
                        "draft": False,
                        "prerelease": False,
                        "published_at": "2026-10-01T00:00:00Z",
                        "assets": [
                            {
                                "name": "plugin-catalog.json",
                                "browser_download_url": "https://github.com/nulz-org/studio/releases/download/v2.0.0/plugin-catalog.json",
                                "digest": f"sha256:{cat_sha}",
                            },
                            {
                                "name": "SHA256SUMS.txt",
                                "browser_download_url": "https://github.com/nulz-org/studio/releases/download/v2.0.0/SHA256SUMS.txt",
                            },
                        ],
                    }
                ]
            ).encode("utf-8")

            def _urlopen(req: Any, timeout: float = 0.0) -> _FakeHttpResponse:
                del timeout
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "api.github.com" in url:
                    return _FakeHttpResponse(releases_json)
                if url.endswith("SHA256SUMS.txt"):
                    return _FakeHttpResponse(sums_bytes)
                return _FakeHttpResponse(cat_bytes)

            merged = refresh_catalog_from_github_releases(
                cache_path=cache_path,
                urlopen_fn=_urlopen,
                current_app_version="1.0.0",
                host_api_version="1.2",
            )
            by_id = {e.plugin_id: e for e in merged}
            self.assertEqual(by_id[bundled_first.plugin_id].api_version, bundled_first.api_version)
            self.assertEqual(by_id[bundled_first.plugin_id].name, bundled_first.name)

            # Local cache read also refuses to overlay incompatible cached entry over bundled.
            cached_merged = load_cached_catalog(
                cache_path,
                current_app_version="1.0.0",
                host_api_version="1.2",
            )
            by_id_cached = {e.plugin_id: e for e in cached_merged}
            self.assertEqual(
                by_id_cached[bundled_first.plugin_id].api_version,
                bundled_first.api_version,
            )

            # Conversely, a remote entry with API 1.4 AND a compatible 1.2 rule IS accepted.
            compat_entry = CatalogEntry(
                plugin_id=bundled_first.plugin_id,
                name="Multi-API Remote Entry",
                github_repo=bundled_first.github_repo,
                asset_prefix=bundled_first.asset_prefix,
                asset_suffix=bundled_first.asset_suffix,
                api_version="1.4",
                release_api_versions=(
                    ReleaseApiVersionRule("1.0.0", "1.2"),
                    ReleaseApiVersionRule("2.0.0", "1.4"),
                ),
            )
            save_catalog_cache((compat_entry,), cache_path=cache_path, source_version="2.0.0")
            merged_compat = load_cached_catalog(
                cache_path,
                current_app_version="1.0.0",
                host_api_version="1.2",
            )
            self.assertEqual(merged_compat[0].name, "Multi-API Remote Entry")
            self.assertTrue(merged_compat[0].has_compatible_api_version("1.2"))

    def test_check_plugin_updates_selects_newest_compatible_release(self) -> None:
        import tempfile
        from pathlib import Path

        entry = CatalogEntry(
            plugin_id="acme.upd",
            name="Acme Upd",
            github_repo="acme/plug",
            asset_prefix="acme-plug-",
            api_version="1.3",
            release_api_versions=(
                ReleaseApiVersionRule("1.0.0", "1.0"),
                ReleaseApiVersionRule("1.2.0", "1.2"),
                ReleaseApiVersionRule("2.0.0", "1.3"),
            ),
        )
        rels = [
            _release_payload("v2.0.0", "acme-plug-v2.0.0.zip", published_at="2026-06-01T00:00:00Z"),
            _release_payload("v1.4.0", "acme-plug-v1.4.0.zip", published_at="2026-05-01T00:00:00Z"),
        ]

        def _urlopen(req: Any, timeout: float = 0.0) -> _FakeHttpResponse:
            del req, timeout
            return _FakeHttpResponse(json.dumps(rels).encode("utf-8"))

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "acme.upd"
            pdir.mkdir()
            (pdir / "plugin.toml").write_text(
                '[plugin]\nid = "acme.upd"\nname = "Acme Upd"\nversion = "1.1.0"\n'
                'api_version = "1.0"\nentrypoint = "mod:create"\n',
                encoding="utf-8",
            )
            (pdir / "mod.py").write_text("def create(): pass\n", encoding="utf-8")

            updates = check_plugin_updates(
                td,
                (entry,),
                urlopen_fn=_urlopen,
                host_api_version="1.2",
            )
            self.assertEqual(len(updates), 1)
            self.assertEqual(updates[0].status, "update_available")
            self.assertEqual(updates[0].latest_version, "1.4.0")
            assert updates[0].release is not None
            self.assertEqual(updates[0].release.api_version, "1.2")

    def test_bundled_catalog_declares_api_1_6_capabilities_and_release_rules(self) -> None:
        self.assertEqual(check_hygiene.check_plugin_catalog(), [])
        bundled = load_bundled_catalog()
        self.assertGreaterEqual(len(bundled), 1)
        primary = bundled[0]
        self.assertEqual(primary.api_version, "1.6")
        self.assertTrue(is_api_compatible(primary.api_version, PLUGIN_API_VERSION))
        for expected_cap in (
            "dynamic_watch",
            "service_action",
            "rom_definition_source",
            "rom_overlay_provider",
            "rom_image_resolver",
            "rom_builder",
            "toolbar",
            "status_pill",
            "menu",
            "protocol_info_contributor",
        ):
            self.assertIn(expected_cap, primary.capabilities)
        self.assertTrue(primary.release_api_versions)
        self.assertTrue(primary.has_compatible_api_version("1.4"))
        self.assertTrue(primary.has_compatible_api_version("1.5"))
        self.assertTrue(primary.has_compatible_api_version("1.6"))
        self.assertEqual(primary.api_version_for_release("1.5.0"), "1.0")
        self.assertEqual(primary.api_version_for_release("1.7.1"), "1.0")
        self.assertEqual(primary.api_version_for_release("1.8.0"), "1.1")
        self.assertEqual(primary.api_version_for_release("1.9.0"), "1.1")
        self.assertEqual(primary.api_version_for_release("1.9.0-rc.1"), "1.1")
        self.assertEqual(primary.api_version_for_release("1.10.0"), "1.3")
        self.assertEqual(primary.api_version_for_release("1.10.0-rc.1"), "1.3")
        self.assertEqual(primary.api_version_for_release("1.13.2"), "1.3")
        self.assertEqual(primary.api_version_for_release("1.14.0-rc.1"), "1.5")
        self.assertEqual(primary.api_version_for_release("1.14.0"), "1.5")
        self.assertEqual(primary.api_version_for_release("1.14.1"), "1.5")
        self.assertEqual(primary.api_version_for_release("1.15.0"), "1.5")
        self.assertEqual(primary.api_version_for_release("1.24.9"), "1.5")
        self.assertEqual(primary.api_version_for_release("1.25.0-rc.1"), "1.6")
        self.assertEqual(primary.api_version_for_release("1.25.0"), "1.6")
        self.assertEqual(primary.api_version_for_release("1.25.1"), "1.6")
        self.assertEqual(primary.api_version_for_release("1.0.0-rc.1"), "1.0")

    def test_bundled_catalog_gates_1_14_plus_for_api_1_4_and_exposes_to_api_1_5(self) -> None:
        import tempfile
        from pathlib import Path

        primary = load_bundled_catalog()[0]
        rel_1_15 = _release_payload(
            "v1.15.0",
            f"{primary.asset_prefix}v1.15.0{primary.asset_suffix}",
            published_at="2026-12-30T07:00:00Z",
        )
        rel_1_14 = _release_payload(
            "v1.14.0",
            f"{primary.asset_prefix}v1.14.0{primary.asset_suffix}",
            published_at="2026-12-30T04:00:00Z",
        )
        rel_1_13 = _release_payload(
            "v1.13.2",
            f"{primary.asset_prefix}v1.13.2{primary.asset_suffix}",
            published_at="2026-12-29T12:00:00Z",
        )

        def _urlopen_all(req: Any, timeout: float = 0.0) -> _FakeHttpResponse:
            del req, timeout
            return _FakeHttpResponse(json.dumps([rel_1_15, rel_1_14, rel_1_13]).encode("utf-8"))

        def _urlopen_1_14(req: Any, timeout: float = 0.0) -> _FakeHttpResponse:
            del req, timeout
            return _FakeHttpResponse(json.dumps([rel_1_14, rel_1_13]).encode("utf-8"))

        # API 1.4 hosts upgrading from an older bundled API 1.3 entry accept the refreshed
        # API 1.5 entry because its release_api_versions preserve API 1.0/1.1/1.3 rules.
        stale_bundled = CatalogEntry(
            plugin_id=primary.plugin_id,
            name=primary.name,
            github_repo=primary.github_repo,
            asset_prefix=primary.asset_prefix,
            asset_suffix=primary.asset_suffix,
            api_version="1.3",
            release_api_versions=(
                ReleaseApiVersionRule("1.0.0", "1.0"),
                ReleaseApiVersionRule("1.8.0", "1.1"),
                ReleaseApiVersionRule("1.10.0", "1.3"),
            ),
        )
        merged_for_14 = _merge_catalog_entries(
            (stale_bundled,),
            (primary,),
            host_api_version="1.4",
        )
        self.assertEqual(merged_for_14[0], primary)

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / primary.plugin_id
            pdir.mkdir()
            (pdir / "mod.py").write_text("def create(): pass\n", encoding="utf-8")

            # Installed 1.13.2 on API 1.4 host: 1.14.0+ is NOT advertised as an update.
            (pdir / "plugin.toml").write_text(
                f'[plugin]\nid = "{primary.plugin_id}"\nname = "{primary.name}"\n'
                'version = "1.13.2"\napi_version = "1.3"\nentrypoint = "mod:create"\n',
                encoding="utf-8",
            )
            updates_14_current = check_plugin_updates(
                td,
                (primary,),
                urlopen_fn=_urlopen_all,
                host_api_version="1.4",
            )
            self.assertEqual(len(updates_14_current), 1)
            self.assertEqual(updates_14_current[0].status, "up_to_date")
            self.assertEqual(updates_14_current[0].latest_version, "1.13.2")

            # Installed 1.12.0 on API 1.4 host: updates cap at 1.13.2 (API 1.3), never 1.14.0+.
            (pdir / "plugin.toml").write_text(
                f'[plugin]\nid = "{primary.plugin_id}"\nname = "{primary.name}"\n'
                'version = "1.12.0"\napi_version = "1.3"\nentrypoint = "mod:create"\n',
                encoding="utf-8",
            )
            updates_14_older = check_plugin_updates(
                td,
                (primary,),
                urlopen_fn=_urlopen_all,
                host_api_version="1.4",
            )
            self.assertEqual(len(updates_14_older), 1)
            self.assertEqual(updates_14_older[0].status, "update_available")
            self.assertEqual(updates_14_older[0].latest_version, "1.13.2")
            assert updates_14_older[0].release is not None
            self.assertEqual(updates_14_older[0].release.api_version, "1.3")

            # Installed 1.13.2 on API 1.5 host: sees 1.14.x (and 1.15.0) as API 1.5 updates.
            (pdir / "plugin.toml").write_text(
                f'[plugin]\nid = "{primary.plugin_id}"\nname = "{primary.name}"\n'
                'version = "1.13.2"\napi_version = "1.3"\nentrypoint = "mod:create"\n',
                encoding="utf-8",
            )
            updates_15_114 = check_plugin_updates(
                td,
                (primary,),
                urlopen_fn=_urlopen_1_14,
                host_api_version="1.5",
            )
            self.assertEqual(len(updates_15_114), 1)
            self.assertEqual(updates_15_114[0].status, "update_available")
            self.assertEqual(updates_15_114[0].latest_version, "1.14.0")
            assert updates_15_114[0].release is not None
            self.assertEqual(updates_15_114[0].release.api_version, "1.5")

            updates_15_latest = check_plugin_updates(
                td,
                (primary,),
                urlopen_fn=_urlopen_all,
                host_api_version="1.5",
            )
            self.assertEqual(len(updates_15_latest), 1)
            self.assertEqual(updates_15_latest[0].status, "update_available")
            self.assertEqual(updates_15_latest[0].latest_version, "1.15.0")
            assert updates_15_latest[0].release is not None
            self.assertEqual(updates_15_latest[0].release.api_version, "1.5")

    def test_bundled_catalog_gates_1_25_plus_for_api_1_5_and_exposes_to_api_1_6(self) -> None:
        import tempfile
        from pathlib import Path

        primary = load_bundled_catalog()[0]
        rel_1_25_1 = _release_payload(
            "v1.25.1",
            f"{primary.asset_prefix}v1.25.1{primary.asset_suffix}",
            published_at="2027-01-02T07:00:00Z",
        )
        rel_1_25_0 = _release_payload(
            "v1.25.0",
            f"{primary.asset_prefix}v1.25.0{primary.asset_suffix}",
            published_at="2027-01-01T19:00:00Z",
        )
        rel_1_24_0 = _release_payload(
            "v1.24.0",
            f"{primary.asset_prefix}v1.24.0{primary.asset_suffix}",
            published_at="2026-12-31T12:00:00Z",
        )

        def _urlopen_all(req: Any, timeout: float = 0.0) -> _FakeHttpResponse:
            del req, timeout
            return _FakeHttpResponse(
                json.dumps([rel_1_25_1, rel_1_25_0, rel_1_24_0]).encode("utf-8")
            )

        def _urlopen_1_25(req: Any, timeout: float = 0.0) -> _FakeHttpResponse:
            del req, timeout
            return _FakeHttpResponse(json.dumps([rel_1_25_0, rel_1_24_0]).encode("utf-8"))

        # API 1.5 hosts upgrading from an older bundled API 1.5 entry accept the refreshed
        # API 1.6 entry because its release_api_versions preserve API 1.0/1.1/1.3/1.5 rules.
        stale_bundled = CatalogEntry(
            plugin_id=primary.plugin_id,
            name=primary.name,
            github_repo=primary.github_repo,
            asset_prefix=primary.asset_prefix,
            asset_suffix=primary.asset_suffix,
            api_version="1.5",
            release_api_versions=(
                ReleaseApiVersionRule("1.0.0", "1.0"),
                ReleaseApiVersionRule("1.8.0", "1.1"),
                ReleaseApiVersionRule("1.10.0", "1.3"),
                ReleaseApiVersionRule("1.14.0", "1.5"),
            ),
        )
        merged_for_15 = _merge_catalog_entries(
            (stale_bundled,),
            (primary,),
            host_api_version="1.5",
        )
        self.assertEqual(merged_for_15[0], primary)

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / primary.plugin_id
            pdir.mkdir()
            (pdir / "mod.py").write_text("def create(): pass\n", encoding="utf-8")

            # Installed 1.24.0 on API 1.5 host: 1.25.0+ is NOT advertised as an update.
            (pdir / "plugin.toml").write_text(
                f'[plugin]\nid = "{primary.plugin_id}"\nname = "{primary.name}"\n'
                'version = "1.24.0"\napi_version = "1.5"\nentrypoint = "mod:create"\n',
                encoding="utf-8",
            )
            updates_15_current = check_plugin_updates(
                td,
                (primary,),
                urlopen_fn=_urlopen_all,
                host_api_version="1.5",
            )
            self.assertEqual(len(updates_15_current), 1)
            self.assertEqual(updates_15_current[0].status, "up_to_date")
            self.assertEqual(updates_15_current[0].latest_version, "1.24.0")

            # Installed 1.23.0 on API 1.5 host: updates cap at 1.24.0 (API 1.5), never 1.25.0+.
            (pdir / "plugin.toml").write_text(
                f'[plugin]\nid = "{primary.plugin_id}"\nname = "{primary.name}"\n'
                'version = "1.23.0"\napi_version = "1.5"\nentrypoint = "mod:create"\n',
                encoding="utf-8",
            )
            updates_15_older = check_plugin_updates(
                td,
                (primary,),
                urlopen_fn=_urlopen_all,
                host_api_version="1.5",
            )
            self.assertEqual(len(updates_15_older), 1)
            self.assertEqual(updates_15_older[0].status, "update_available")
            self.assertEqual(updates_15_older[0].latest_version, "1.24.0")
            assert updates_15_older[0].release is not None
            self.assertEqual(updates_15_older[0].release.api_version, "1.5")

            # Installed 1.24.0 on API 1.6 host: sees 1.25.0 (and 1.25.1) as API 1.6 updates.
            (pdir / "plugin.toml").write_text(
                f'[plugin]\nid = "{primary.plugin_id}"\nname = "{primary.name}"\n'
                'version = "1.24.0"\napi_version = "1.5"\nentrypoint = "mod:create"\n',
                encoding="utf-8",
            )
            updates_16_125 = check_plugin_updates(
                td,
                (primary,),
                urlopen_fn=_urlopen_1_25,
                host_api_version="1.6",
            )
            self.assertEqual(len(updates_16_125), 1)
            self.assertEqual(updates_16_125[0].status, "update_available")
            self.assertEqual(updates_16_125[0].latest_version, "1.25.0")
            assert updates_16_125[0].release is not None
            self.assertEqual(updates_16_125[0].release.api_version, "1.6")

            updates_16_latest = check_plugin_updates(
                td,
                (primary,),
                urlopen_fn=_urlopen_all,
                host_api_version="1.6",
            )
            self.assertEqual(len(updates_16_latest), 1)
            self.assertEqual(updates_16_latest[0].status, "update_available")
            self.assertEqual(updates_16_latest[0].latest_version, "1.25.1")
            assert updates_16_latest[0].release is not None
            self.assertEqual(updates_16_latest[0].release.api_version, "1.6")

    def test_prerelease_version_matching_against_stable_and_mixed_rules(self) -> None:
        mixed = CatalogEntry(
            plugin_id="acme.mixed",
            name="Acme Mixed",
            api_version="1.2",
            release_api_versions=(
                ReleaseApiVersionRule("1.0.0", "1.0"),
                ReleaseApiVersionRule("1.8.0", "1.1"),
                ReleaseApiVersionRule("1.9.0-rc.2", "1.2"),
                ReleaseApiVersionRule("1.9.0", "1.2"),
            ),
        )
        # Explicit prerelease rule for 1.9.0 core preserves 1.9.0-rc.1 -> 1.1 and 1.9.0-rc.2 -> 1.2.
        self.assertEqual(mixed.api_version_for_release("1.9.0-rc.1"), "1.1")
        self.assertEqual(mixed.api_version_for_release("1.9.0-rc.2"), "1.2")
        self.assertEqual(mixed.api_version_for_release("1.9.0"), "1.2")
        # Stable-only core 1.8.0 maps 1.8.0-rc.1 -> 1.1; below lowest core falls back to entry.
        self.assertEqual(mixed.api_version_for_release("1.8.0-rc.1"), "1.1")
        self.assertEqual(mixed.api_version_for_release("0.9.0"), "1.2")


if __name__ == "__main__":
    unittest.main()
