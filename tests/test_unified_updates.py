"""Unit tests for shared GitHub Releases transport, ETag cache, catalog, and two-phase apply."""

from __future__ import annotations

import hashlib
import io
import json
import threading
import urllib.error
import zipfile
from email.message import Message
from typing import TYPE_CHECKING, Any, Self

import pytest

if TYPE_CHECKING:
    from pathlib import Path

from nulz import GITHUB_REPO, PLUGIN_CATALOG_ASSET_NAME, PLUGIN_CATALOG_REMOTE_URL, updater
from nulz import _github_downloads as gh_dl
from nulz import _github_releases as gh_rel
from nulz import settings as dash_settings
from nulz.plugins import catalog as plugin_catalog
from nulz.plugins import catalog_apply, catalog_models, catalog_net, catalog_remote
from nulz.plugins.builtins import create_plugin_host
from nulz.plugins.catalog import recover_interrupted_plugin_swaps
from nulz.plugins.host import PluginHost
from nulz.services import DefaultPluginCatalogService


class _StubResponse:
    def __init__(
        self,
        body: bytes,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        url: str = "https://api.github.com/repos/acme-org/demo/releases",
    ) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.code = status
        self._url = url
        self.headers = Message()
        for k, v in (headers or {}).items():
            self.headers[k] = v

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def geturl(self) -> str:
        return self._url

    def close(self) -> None:
        self._buf.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        del args
        self.close()


def _make_plugin_zip(
    *,
    plugin_id: str = "acme.uni",
    name: str = "Acme Uni",
    version: str = "1.0.0",
    api_version: str = "1.0",
    marker: str = "v1",
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "plugin.toml",
            f'[plugin]\nid = "{plugin_id}"\nname = "{name}"\nversion = "{version}"\n'
            f'api_version = "{api_version}"\nentrypoint = "mod:create_plugin"\n',
        )
        zf.writestr(
            "mod.py",
            "from nulz_studio_sdk import PluginManifest\n"
            f"MARKER = {marker!r}\n"
            "class _P:\n"
            f"    manifest = PluginManifest(\n"
            f"        plugin_id={plugin_id!r}, name={name!r}, version={version!r}\n"
            "    )\n"
            "    marker = MARKER\n"
            "    def register_core(self, ctx): pass\n"
            "def create_plugin(): return _P()\n",
        )
    return buf.getvalue()


def _make_release(
    *,
    repo: str,
    tag: str,
    asset_name: str,
    asset_bytes: bytes,
    body: str = "",
    published_at: str = "2026-12-01T00:00:00Z",
    include_api_digest: bool = False,
    include_checksums: bool = True,
    checksums_override: bytes | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    sha = hashlib.sha256(asset_bytes).hexdigest()
    dl_url = f"https://github-releases.githubusercontent.com/{repo}/{tag}/{asset_name}"
    sums_url = f"https://github.com/{repo}/releases/download/{tag}/SHA256SUMS.txt"
    asset_obj: dict[str, Any] = {
        "name": asset_name,
        "browser_download_url": dl_url,
        "size": len(asset_bytes),
    }
    if include_api_digest:
        asset_obj["digest"] = f"sha256:{sha}"
    assets: list[dict[str, Any]] = [asset_obj]
    url_map: dict[str, bytes] = {dl_url: asset_bytes}
    if include_checksums:
        sums_bytes = (
            checksums_override
            if checksums_override is not None
            else f"{sha}  {asset_name}\n".encode()
        )
        assets.append(
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": sums_url,
                "size": len(sums_bytes),
            }
        )
        url_map[sums_url] = sums_bytes
    rel = {
        "tag_name": tag,
        "name": tag,
        "body": body,
        "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
        "draft": False,
        "prerelease": False,
        "published_at": published_at,
        "assets": assets,
    }
    return rel, url_map


def test_unified_host_allowlist_and_rate_limit_diagnostics() -> None:
    assert "github-releases.githubusercontent.com" in gh_rel.ALLOWED_DOWNLOAD_HOSTS
    assert "github-releases.githubusercontent.com" in catalog_net.ALLOWED_DOWNLOAD_HOSTS
    assert updater.is_allowed_download_host("github-releases.githubusercontent.com")
    assert "raw.githubusercontent.com" not in gh_rel.ALLOWED_DOWNLOAD_HOSTS
    assert "raw.githubusercontent.com" not in catalog_net.ALLOWED_DOWNLOAD_HOSTS
    assert gh_rel.is_allowed_download_host("github-releases.githubusercontent.com")
    assert not gh_rel.is_allowed_download_host("raw.githubusercontent.com")

    # HTTP 403 rate-limit diagnostics include actionable retry/reset hint.
    def _rate_limited_urlopen(req: Any, timeout: float = 0.0) -> Any:
        del timeout
        hdrs = Message()
        hdrs["X-RateLimit-Remaining"] = "0"
        hdrs["X-RateLimit-Reset"] = "1800000000"
        raise urllib.error.HTTPError(
            req.full_url, 403, "rate limit exceeded", hdrs, io.BytesIO(b"rate limit")
        )

    with pytest.raises(gh_rel.ReleaseNetworkError, match="rate limit"):
        gh_rel.open_https_request(
            "https://api.github.com/repos/acme-org/demo/releases",
            host_allowed=gh_rel.is_allowed_api_host,
            headers={"User-Agent": "test"},
            timeout=5.0,
            urlopen_fn=_rate_limited_urlopen,
            repo="acme-org/demo",
            label="releases",
        )

    # HTTP 429 Retry-After diagnostics.
    def _retry_after_urlopen(req: Any, timeout: float = 0.0) -> Any:
        del timeout
        hdrs = Message()
        hdrs["Retry-After"] = "45"
        raise urllib.error.HTTPError(
            req.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b"slow down")
        )

    with pytest.raises(gh_rel.ReleaseNetworkError, match="45s"):
        gh_rel.open_https_request(
            "https://api.github.com/repos/acme-org/demo/releases",
            host_allowed=gh_rel.is_allowed_api_host,
            headers={"User-Agent": "test"},
            timeout=5.0,
            urlopen_fn=_retry_after_urlopen,
            repo="acme-org/demo",
            label="releases",
        )


def test_etag_cache_304_preserves_link_and_page1_200_invalidates_tail() -> None:
    cache = gh_rel.ReleaseETagCache()
    page1_url = "https://api.github.com/repos/acme-org/demo/releases?per_page=30"
    page2_url = "https://api.github.com/repos/acme-org/demo/releases?per_page=30&page=2"
    seen_etags: list[tuple[str, str | None]] = []
    phase = {"step": 1}

    def _urlopen(req: Any, timeout: float = 0.0) -> _StubResponse:
        del timeout
        url = str(req.full_url)
        inm = req.get_header("If-none-match")
        seen_etags.append((url, inm))
        if phase["step"] == 1:
            if url == page1_url:
                return _StubResponse(
                    json.dumps([{"tag_name": "v2.0.0"}]).encode(),
                    headers={"ETag": '"p1-v1"', "Link": f'<{page2_url}>; rel="next"'},
                )
            return _StubResponse(
                json.dumps([{"tag_name": "v1.0.0"}]).encode(),
                headers={"ETag": '"p2-v1"'},
            )
        if phase["step"] == 2:
            # Both pages return 304 Not Modified -> cached bodies + Link next preserved!
            return _StubResponse(b"", status=304)
        # Step 3: page 1 returns 200 with a new ETag -> page 2 cached ETag MUST be invalidated!
        if url == page1_url:
            return _StubResponse(
                json.dumps([{"tag_name": "v3.0.0"}]).encode(),
                headers={"ETag": '"p1-v2"', "Link": f'<{page2_url}>; rel="next"'},
            )
        return _StubResponse(
            json.dumps([{"tag_name": "v2.0.0"}]).encode(),
            headers={"ETag": '"p2-v2"'},
        )

    p1, nm1 = gh_rel.fetch_paginated_releases_json(
        "acme-org/demo",
        per_page=30,
        max_pages=2,
        user_agent="test",
        timeout=5.0,
        urlopen_fn=_urlopen,
        etag_cache=cache,
    )
    assert not nm1
    assert [r["tag_name"] for r in p1 if isinstance(r, dict)] == ["v2.0.0", "v1.0.0"]

    phase["step"] = 2
    p2, nm2 = gh_rel.fetch_paginated_releases_json(
        "acme-org/demo",
        per_page=30,
        max_pages=2,
        user_agent="test",
        timeout=5.0,
        urlopen_fn=_urlopen,
        etag_cache=cache,
    )
    assert nm2
    assert [r["tag_name"] for r in p2 if isinstance(r, dict)] == ["v2.0.0", "v1.0.0"]
    assert seen_etags[-2] == (page1_url, '"p1-v1"')
    assert seen_etags[-1] == (page2_url, '"p2-v1"')

    phase["step"] = 3
    p3, nm3 = gh_rel.fetch_paginated_releases_json(
        "acme-org/demo",
        per_page=30,
        max_pages=2,
        user_agent="test",
        timeout=5.0,
        urlopen_fn=_urlopen,
        etag_cache=cache,
    )
    assert not nm3
    assert [r["tag_name"] for r in p3 if isinstance(r, dict)] == ["v3.0.0", "v2.0.0"]
    # Page 2 must NOT have sent stale ETag '"p2-v1"' after page 1 changed!
    assert seen_etags[-1] == (page2_url, None)

    cache.clear()
    assert cache.get(page1_url) is None


def test_download_bom_checksums_truncation_empty_and_digest_crosscheck(tmp_path: Path) -> None:
    payload = b"hello-verified-asset"
    sha = hashlib.sha256(payload).hexdigest()
    bom_text = "\ufeff" + f"{sha}  asset.zip\n"
    parsed = gh_dl.parse_sha256sums(bom_text)
    assert parsed["asset.zip"] == sha

    # API digest cross-check catches mismatch between GitHub API digest and SHA256SUMS.txt.
    with pytest.raises(gh_rel.ReleaseChecksumError, match="disagrees"):
        gh_dl.resolve_expected_sha256(
            bom_text,
            "asset.zip",
            api_digest="sha256:" + ("0" * 64),
        )

    # Truncated download (Content-Length disagrees with read bytes) fails and cleans up .part.
    dl_url = "https://github-releases.githubusercontent.com/acme/demo/asset.zip"
    target = tmp_path / "staging" / "asset.zip"

    def _truncated_urlopen(req: Any, timeout: float = 0.0) -> _StubResponse:
        del req, timeout
        return _StubResponse(b"short", headers={"Content-Length": "999"})

    with pytest.raises(gh_rel.ReleaseNetworkError, match="Incomplete download"):
        gh_dl.download_verified_file(
            dl_url,
            target,
            asset_name="asset.zip",
            asset_size=999,
            expected_sha256=sha,
            max_bytes=1024 * 1024,
            timeout=5.0,
            user_agent="test",
            urlopen_fn=_truncated_urlopen,
        )
    assert not target.exists()
    assert list(target.parent.glob("*.part")) == []

    # 0-byte download fails closed.
    def _empty_urlopen(req: Any, timeout: float = 0.0) -> _StubResponse:
        del req, timeout
        return _StubResponse(b"")

    with pytest.raises(gh_rel.ReleaseNetworkError, match="0 bytes"):
        gh_dl.download_verified_file(
            dl_url,
            target,
            asset_name="asset.zip",
            asset_size=0,
            expected_sha256=sha,
            max_bytes=1024 * 1024,
            timeout=5.0,
            user_agent="test",
            urlopen_fn=_empty_urlopen,
        )


def test_plugin_rolling_digest_check_skip_changelogs_and_release_reuse(tmp_path: Path) -> None:
    entry = catalog_models.CatalogEntry(
        plugin_id="acme.uni",
        name="Acme Uni",
        github_repo="acme-org/acme-uni",
        asset_prefix="acme-uni-",
    )
    plugins_dir = tmp_path / "plugins"
    staging_root = tmp_path / "staging"
    api_url = "https://api.github.com/repos/acme-org/acme-uni/releases?per_page=30"

    zip_b1 = _make_plugin_zip(version="1.0.0", marker="b1")
    rel_b1, urls = _make_release(
        repo=entry.github_repo,
        tag="build-1",
        asset_name="acme-uni-1.0.0.zip",
        asset_bytes=zip_b1,
        body="Initial rolling build",
        published_at="2026-12-01T00:00:00Z",
        include_api_digest=True,
    )
    urls[api_url] = json.dumps([rel_b1]).encode()
    requests_log: list[str] = []

    def _router(req: Any, timeout: float = 0.0) -> _StubResponse:
        del timeout
        url = str(req.full_url)
        requests_log.append(url)
        return _StubResponse(urls[url], headers={"ETag": f'"{len(urls[url])}"'})

    res1 = plugin_catalog.install_from_catalog(
        entry,
        plugins_dir,
        urlopen_fn=_router,
        staging_root=staging_root,
    )
    assert res1.ok
    assert res1.meta.release_tag == "build-1"

    # Now publish two newer rolling builds (same SemVer 1.0.0, different release_tag + api digest).
    zip_b2 = _make_plugin_zip(version="1.0.0", marker="b2")
    rel_b2, urls2 = _make_release(
        repo=entry.github_repo,
        tag="build-2",
        asset_name="acme-uni-1.0.0.zip",
        asset_bytes=zip_b2,
        body="## Highlights\n- Fix #2",
        published_at="2026-12-02T00:00:00Z",
        include_api_digest=True,
    )
    zip_b3 = _make_plugin_zip(version="1.0.0", marker="b3")
    rel_b3, urls3 = _make_release(
        repo=entry.github_repo,
        tag="build-3",
        asset_name="acme-uni-1.0.0.zip",
        asset_bytes=zip_b3,
        body="## Highlights\n- Fix #3",
        published_at="2026-12-03T00:00:00Z",
        include_api_digest=True,
    )
    urls.update(urls2)
    urls.update(urls3)
    urls[api_url] = json.dumps([rel_b3, rel_b2, rel_b1]).encode()

    # Check updates with api digest -> MUST NOT fetch SHA256SUMS.txt during check!
    requests_log.clear()
    etag_cache = gh_rel.ReleaseETagCache()
    infos = plugin_catalog.check_plugin_updates(
        plugins_dir,
        (entry,),
        urlopen_fn=_router,
        etag_cache=etag_cache,
    )
    assert len(infos) == 1
    info = infos[0]
    assert info.status == "update_available"
    assert info.release is not None and info.release.tag_name == "build-3"
    assert [r.tag_name for r in info.releases_between] == ["build-3", "build-2"]
    assert "Fix #3" in info.changelog_markdown and "Fix #2" in info.changelog_markdown
    assert not any("SHA256SUMS" in u for u in requests_log)

    # Skip key distinguishes rolling builds at the same SemVer via release_tag.
    key_b2 = catalog_models.plugin_skip_key(version="1.0.0", release_tag="build-2")
    key_b3 = catalog_models.plugin_skip_key(version="1.0.0", release_tag="build-3")
    assert key_b2 != key_b3
    assert not catalog_models.is_plugin_release_skipped(
        "acme.uni", version="1.0.0", release_tag="build-3", skipped_releases={"acme.uni": key_b2}
    )
    assert catalog_models.is_plugin_release_skipped(
        "acme.uni", version="1.0.0", release_tag="build-3", skipped_releases={"acme.uni": key_b3}
    )

    # Settings persistence for skipped_plugin_releases keeps SETTINGS_VERSION == 2.
    settings_path = tmp_path / "settings.json"
    dash_settings.save(
        settings_path,
        dash_settings.Settings(skipped_plugin_releases={"acme.uni": key_b3}),
    )
    raw_json = json.loads(settings_path.read_text(encoding="utf-8"))
    assert raw_json["version"] == 2
    reloaded_settings = dash_settings.load(settings_path)
    assert reloaded_settings.skipped_plugin_releases == {"acme.uni": key_b3}

    # Passing already-resolved release to update_installed_plugin avoids a duplicate /releases call!
    requests_log.clear()
    res3 = plugin_catalog.update_installed_plugin(
        "acme.uni",
        plugins_dir,
        (entry,),
        release=info.release,
        urlopen_fn=_router,
        staging_root=staging_root,
    )
    assert res3.ok and res3.meta.release_tag == "build-3"
    assert api_url not in requests_log

    # Staging cache layout separates plugin_id + safe_tag; second download reuses cached zip!
    expected_staged = catalog_apply.plugin_staging_path(
        "acme.uni", "build-3", "acme-uni-1.0.0.zip", staging_root=staging_root
    )
    assert expected_staged.is_file()
    requests_log.clear()
    verified_cached = catalog_apply.download_and_verify_plugin(
        entry,
        release=info.release,
        urlopen_fn=_router,
        staging_root=staging_root,
    )
    assert verified_cached.package_path == expected_staged
    assert not any(u.endswith(".zip") for u in requests_log)


def test_provenance_pinning_incompatible_status_cancellation_and_remote_catalog(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    # Install plugin from repo A.
    orig_dir = plugins_dir / "acme.pinned"
    orig_dir.mkdir(parents=True)
    (orig_dir / "plugin.toml").write_text(
        '[plugin]\nid = "acme.pinned"\nname = "Pinned"\nversion = "1.0.0"\n'
        'api_version = "1.0"\nentrypoint = "mod:create_plugin"\n',
        encoding="utf-8",
    )
    catalog_models.write_install_meta(
        orig_dir,
        catalog_models.PluginInstallMeta(
            plugin_id="acme.pinned",
            version="1.0.0",
            github_repo="acme-org/original-repo",
            release_tag="v1.0.0",
            asset_name="acme-pinned-1.0.0.zip",
            sha256="a" * 64,
            source="catalog",
        ),
    )

    # Catalog entry now points to a DIFFERENT repo -> provenance pinning keeps original-repo!
    hijacked_entry = catalog_models.CatalogEntry(
        plugin_id="acme.pinned",
        name="Pinned",
        github_repo="other-org/hijacked-repo",
        asset_prefix="acme-pinned-",
    )
    resolved_entry, _pre = plugin_catalog.resolve_installed_plugin_entry(
        "acme.pinned", plugins_dir, (hijacked_entry,)
    )
    assert resolved_entry.github_repo == "acme-org/original-repo"

    # Incompatible catalog api_version reports status="incompatible" gracefully (not generic error).
    future_entry = catalog_models.CatalogEntry(
        plugin_id="acme.pinned",
        name="Pinned",
        github_repo="acme-org/original-repo",
        asset_prefix="acme-pinned-",
        api_version="2.0",
    )
    infos_incompat = plugin_catalog.check_plugin_updates(
        plugins_dir,
        (future_entry,),
        host_api_version="1.0",
    )
    assert len(infos_incompat) == 1
    assert infos_incompat[0].status == "incompatible"

    # Cancellation during check raises PluginCatalogCancelledError immediately.
    cancel_ev = threading.Event()
    cancel_ev.set()
    with pytest.raises(catalog_net.PluginCatalogCancelledError):
        plugin_catalog.check_plugin_updates(
            plugins_dir,
            (hijacked_entry,),
            cancel_event=cancel_ev,
        )

    # Remote catalog cache: local load is zero-network; corrupt/symlink cache falls back to bundled.
    cache_path = tmp_path / "cache" / "plugin-catalog.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text("{corrupt json", encoding="utf-8")
    bundled = catalog_models.load_bundled_catalog()
    assert catalog_remote.load_cached_catalog(cache_path=cache_path) == bundled

    # Refresh remote catalog merges remote entries, writes cache, and falls back when offline.
    remote_payload = json.dumps(
        {
            "schema_version": "1.0",
            "plugins": [
                {
                    "plugin_id": "acme.remote_pack",
                    "name": "Acme Remote Pack",
                    "github_repo": "acme-org/remote-pack",
                    "asset_prefix": "acme-remote-",
                    "api_version": "1.0",
                }
            ],
        }
    ).encode("utf-8")

    def _remote_urlopen(req: Any, timeout: float = 0.0) -> _StubResponse:
        del req, timeout
        return _StubResponse(remote_payload, headers={"ETag": '"cat-1"'})

    merged = catalog_remote.refresh_remote_catalog_cache(
        PLUGIN_CATALOG_REMOTE_URL,
        cache_path=cache_path,
        urlopen_fn=_remote_urlopen,
    )
    assert any(e.plugin_id == "acme.remote_pack" for e in merged)
    # Local-only DefaultPluginCatalogService.load_entries() reads disk cache with zero network!
    svc = DefaultPluginCatalogService(
        cache_path=cache_path,
        urlopen_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no network allowed")),
    )
    assert any(e.plugin_id == "acme.remote_pack" for e in svc.load_entries())

    # Offline refresh falls back gracefully to cached entries without raising.
    def _offline_urlopen(req: Any, timeout: float = 0.0) -> Any:
        del req, timeout
        raise urllib.error.URLError("offline")

    offline_entries = catalog_remote.refresh_remote_catalog_cache(
        PLUGIN_CATALOG_REMOTE_URL,
        cache_path=cache_path,
        urlopen_fn=_offline_urlopen,
    )
    assert any(e.plugin_id == "acme.remote_pack" for e in offline_entries)


def test_two_phase_apply_toctou_rollback_and_startup_backup_recovery(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    staging_root = tmp_path / "staging"
    entry = catalog_models.CatalogEntry(
        plugin_id="acme.tx",
        name="Acme TX",
        github_repo="acme-org/acme-tx",
        asset_prefix="acme-tx-",
    )
    api_url = "https://api.github.com/repos/acme-org/acme-tx/releases?per_page=30"

    # Install v1 via two-phase download + apply + commit.
    z1 = _make_plugin_zip(plugin_id="acme.tx", name="Acme TX", version="1.0.0", marker="v1")
    rel1, u1 = _make_release(
        repo=entry.github_repo, tag="v1.0.0", asset_name="acme-tx-1.0.0.zip", asset_bytes=z1
    )
    u1[api_url] = json.dumps([rel1]).encode()
    v1_pkg = catalog_apply.download_and_verify_plugin(
        entry,
        urlopen_fn=lambda req, timeout=0.0: _StubResponse(u1[str(req.full_url)]),
        staging_root=staging_root,
    )
    tx1 = catalog_apply.apply_verified_plugin(v1_pkg, plugins_dir, overwrite=True)
    res1 = tx1.commit()
    assert res1.version == "1.0.0"

    # TOCTOU re-verification rejects tampered staged archive before touching plugins_dir.
    z2 = _make_plugin_zip(plugin_id="acme.tx", name="Acme TX", version="2.0.0", marker="v2")
    rel2, u2 = _make_release(
        repo=entry.github_repo, tag="v2.0.0", asset_name="acme-tx-2.0.0.zip", asset_bytes=z2
    )
    u2[api_url] = json.dumps([rel2]).encode()
    v2_pkg = catalog_apply.download_and_verify_plugin(
        entry,
        urlopen_fn=lambda req, timeout=0.0: _StubResponse(u2[str(req.full_url)]),
        staging_root=staging_root,
    )
    v2_pkg.package_path.write_bytes(b"tampered-after-phase-a")
    with pytest.raises(catalog_net.PluginCatalogError, match="SHA-256"):
        catalog_apply.apply_verified_plugin(v2_pkg, plugins_dir, overwrite=True)
    untouched_meta = catalog_models.read_install_meta(plugins_dir / "acme.tx")
    assert untouched_meta is not None and untouched_meta.version == "1.0.0"

    # Restore valid v2 archive, swap, verify backup survives load_core(), then rollback!
    v2_pkg.package_path.write_bytes(z2)
    tx2 = catalog_apply.apply_verified_plugin(v2_pkg, plugins_dir, overwrite=True)
    assert tx2.backup_path is not None and tx2.backup_path.is_dir()
    host = PluginHost()
    host.load_core(include_entry_points=False, plugin_dirs=(plugins_dir,))
    # Active transaction backup MUST survive load_core() while target exists!
    assert tx2.backup_path.is_dir()
    host.unload_plugin("acme.tx")
    tx2.rollback()
    assert not tx2.backup_path.exists()
    restored_meta = catalog_models.read_install_meta(plugins_dir / "acme.tx")
    assert restored_meta is not None and restored_meta.version == "1.0.0"

    # Startup recovery restores orphaned .plugin_backup_<pid>_* when target dir is missing.
    backup_orphan = plugins_dir / ".plugin_backup_acme.tx_999"
    (plugins_dir / "acme.tx").rename(backup_orphan)
    assert not (plugins_dir / "acme.tx").exists()
    recovered = recover_interrupted_plugin_swaps(plugins_dir)
    assert recovered == ["acme.tx"]
    assert (plugins_dir / "acme.tx" / "plugin.toml").is_file()
    assert not backup_orphan.exists()


def test_rolling_update_without_api_digest_survives_304_and_digest_skip_key(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    staging_root = tmp_path / "staging"
    entry = catalog_models.CatalogEntry(
        plugin_id="acme.fix",
        name="Acme Fix",
        github_repo="acme-org/acme-fix",
        asset_prefix="acme-fix-",
    )
    api_url = "https://api.github.com/repos/acme-org/acme-fix/releases?per_page=30"

    # Install initial v1.0.0 build #1 under fixed tag "v1.0.0".
    zip_b1 = _make_plugin_zip(plugin_id="acme.fix", name="Acme Fix", version="1.0.0", marker="b1")
    rel_b1, urls = _make_release(
        repo=entry.github_repo,
        tag="v1.0.0",
        asset_name="acme-fix-1.0.0.zip",
        asset_bytes=zip_b1,
        include_api_digest=False,
    )
    urls[api_url] = json.dumps([rel_b1]).encode()
    plugin_catalog.install_from_catalog(
        entry,
        plugins_dir,
        urlopen_fn=lambda req, timeout=0.0: _StubResponse(urls[str(req.full_url)]),
        staging_root=staging_root,
    )

    # Publish rolling build #2 on the SAME tag without asset.digest and without SHA256SUMS ETag.
    zip_b2 = _make_plugin_zip(plugin_id="acme.fix", name="Acme Fix", version="1.0.0", marker="b2")
    sha_b2 = hashlib.sha256(zip_b2).hexdigest()
    rel_b2, urls_b2 = _make_release(
        repo=entry.github_repo,
        tag="v1.0.0",
        asset_name="acme-fix-1.0.0.zip",
        asset_bytes=zip_b2,
        include_api_digest=False,
    )
    cur_etag = '"rel-b2"'
    cur_body = json.dumps([rel_b2]).encode()
    cur_routes: dict[str, bytes] = dict(urls_b2)
    requests_log: list[str] = []

    def _router(req: Any, timeout: float = 0.0) -> Any:
        del timeout
        url = str(req.full_url)
        requests_log.append(url)
        if url == api_url:
            if req.get_header("If-none-match") == cur_etag:
                raise urllib.error.HTTPError(url, 304, "Not Modified", Message(), None)
            return _StubResponse(cur_body, headers={"ETag": cur_etag}, url=url)
        return _StubResponse(cur_routes[url], url=url)

    cache = gh_rel.ReleaseETagCache()
    # First check (HTTP 200): fetches SHA256SUMS.txt and detects rolling update + caches manifest.
    infos1 = plugin_catalog.check_plugin_updates(
        plugins_dir, (entry,), urlopen_fn=_router, etag_cache=cache
    )
    assert len(infos1) == 1
    assert infos1[0].status == "update_available"
    assert infos1[0].effective_remote_sha256 == sha_b2
    assert infos1[0].skip_key == f"1.0.0@v1.0.0#{sha_b2[:12]}"
    assert any("SHA256SUMS" in u for u in requests_log)

    # Second check (HTTP 304): zero SHA256SUMS requests, rolling update stays update_available!
    requests_log.clear()
    infos2 = plugin_catalog.check_plugin_updates(
        plugins_dir,
        (entry,),
        urlopen_fn=_router,
        etag_cache=cache,
        skipped_releases={"acme.fix": infos1[0].skip_key},
    )
    assert len(infos2) == 1
    assert infos2[0].status == "update_available"
    assert infos2[0].skipped is True
    assert not any("SHA256SUMS" in u for u in requests_log)

    # Publish rolling build #3 on the SAME tag with a new SHA-256: old digest-scoped skip does NOT
    # suppress the new build!
    zip_b3 = _make_plugin_zip(plugin_id="acme.fix", name="Acme Fix", version="1.0.0", marker="b3")
    sha_b3 = hashlib.sha256(zip_b3).hexdigest()
    rel_b3, urls_b3 = _make_release(
        repo=entry.github_repo,
        tag="v1.0.0",
        asset_name="acme-fix-1.0.0.zip",
        asset_bytes=zip_b3,
        include_api_digest=False,
    )
    cur_etag = '"rel-b3"'
    cur_body = json.dumps([rel_b3]).encode()
    cur_routes = dict(urls_b3)
    infos3 = plugin_catalog.check_plugin_updates(
        plugins_dir,
        (entry,),
        urlopen_fn=_router,
        etag_cache=cache,
        skipped_releases={"acme.fix": infos1[0].skip_key},
    )
    assert len(infos3) == 1
    assert infos3[0].status == "update_available"
    assert infos3[0].effective_remote_sha256 == sha_b3
    assert infos3[0].skipped is False

    # Legacy tokens without #sha remain backward compatible.
    assert catalog_models.is_plugin_release_skipped(
        "acme.fix", "1.0.0", "v1.0.0", {"acme.fix": "1.0.0@v1.0.0"}, sha256=sha_b3
    )
    assert catalog_models.is_plugin_release_skipped(
        "acme.fix", "1.0.0", "v1.0.0", {"acme.fix": "v1.0.0"}, sha256=sha_b3
    )
    assert catalog_models.is_plugin_release_skipped(
        "acme.fix", "1.0.0", "", {"acme.fix": "1.0.0"}, sha256=sha_b3
    )
    cache.clear()
    assert infos1[0].release is not None
    assert cache.get_checksum_manifest(infos1[0].release.checksums_url) is None


def test_zip_plugin_swap_backup_preserves_zip_suffix_and_recovers(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    src_dir = tmp_path / "src"
    src_dir.mkdir()

    z1_path = src_dir / "acme.zipper-v1.zip"
    z1_path.write_bytes(
        _make_plugin_zip(plugin_id="acme.zipper", name="Acme Zipper", version="1.0.0", marker="v1")
    )
    z2_path = src_dir / "acme.zipper-v2.zip"
    z2_path.write_bytes(
        _make_plugin_zip(plugin_id="acme.zipper", name="Acme Zipper", version="2.0.0", marker="v2")
    )

    pkg1 = catalog_apply.prepare_local_plugin_package(z1_path)
    tx1 = catalog_apply.apply_verified_plugin(pkg1, plugins_dir, overwrite=True)
    tx1.commit()
    assert (plugins_dir / "acme.zipper.zip").is_file()

    # Overwriting .zip plugin retains backup with .zip extension.
    pkg2 = catalog_apply.prepare_local_plugin_package(z2_path)
    tx2 = catalog_apply.apply_verified_plugin(pkg2, plugins_dir, overwrite=True)
    assert tx2.backup_path is not None
    assert tx2.backup_path.suffix == ".zip"
    # Simulate crash after moving backup and deleting target before swap completed.
    (plugins_dir / "acme.zipper.zip").unlink()
    recovered = recover_interrupted_plugin_swaps(plugins_dir)
    assert recovered == ["acme.zipper"]
    assert (plugins_dir / "acme.zipper.zip").is_file()
    assert not tx2.backup_path.exists()

    # Legacy extensionless backup of a zip plugin is also recovered via zipfile.is_zipfile().
    legacy_backup = plugins_dir / ".plugin_backup_acme.zipper_legacy_no_ext"
    (plugins_dir / "acme.zipper.zip").rename(legacy_backup)
    recovered_legacy = recover_interrupted_plugin_swaps(plugins_dir)
    assert recovered_legacy == ["acme.zipper"]
    assert (plugins_dir / "acme.zipper.zip").is_file()
    assert not legacy_backup.exists()


def test_has_installed_external_plugins_detects_dirs_and_zips(tmp_path: Path) -> None:
    assert not plugin_catalog.has_installed_external_plugins(None)
    assert not plugin_catalog.has_installed_external_plugins(tmp_path / "missing")

    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    (plugins_dir / "empty_folder").mkdir()
    (plugins_dir / ".hidden.zip").write_bytes(b"zip")
    (plugins_dir / "_ignored.zip").write_bytes(b"zip")
    (plugins_dir / "notes.txt").write_text("hi", encoding="utf-8")
    assert not plugin_catalog.has_installed_external_plugins(plugins_dir)

    # Regular .zip plugin counts as an installed external plugin.
    zip_plugin = plugins_dir / "acme.zip.zip"
    zip_plugin.write_bytes(_make_plugin_zip(plugin_id="acme.zip", version="1.0.0"))
    assert plugin_catalog.has_installed_external_plugins(plugins_dir)
    zip_plugin.unlink()
    assert not plugin_catalog.has_installed_external_plugins(plugins_dir)

    # Directory plugin with plugin.toml counts too.
    dir_plugin = plugins_dir / "acme.dir"
    dir_plugin.mkdir()
    (dir_plugin / "plugin.toml").write_text('[plugin]\nid = "acme.dir"\n', encoding="utf-8")
    assert plugin_catalog.has_installed_external_plugins(plugins_dir)


def test_update_installed_plugin_rechecks_safety_before_swap(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    staging_root = tmp_path / "staging"
    entry = catalog_models.CatalogEntry(
        plugin_id="acme.safe",
        name="Acme Safe",
        github_repo="acme-org/acme-safe",
        asset_prefix="acme-safe-",
    )
    api_url = "https://api.github.com/repos/acme-org/acme-safe/releases?per_page=30"

    z1 = _make_plugin_zip(plugin_id="acme.safe", name="Acme Safe", version="1.0.0", marker="v1")
    rel1, u1 = _make_release(
        repo=entry.github_repo, tag="v1.0.0", asset_name="acme-safe-1.0.0.zip", asset_bytes=z1
    )
    u1[api_url] = json.dumps([rel1]).encode()
    plugin_catalog.install_from_catalog(
        entry,
        plugins_dir,
        urlopen_fn=lambda req, timeout=0.0: _StubResponse(u1[str(req.full_url)]),
        staging_root=staging_root,
    )

    z2 = _make_plugin_zip(plugin_id="acme.safe", name="Acme Safe", version="2.0.0", marker="v2")
    rel2, u2 = _make_release(
        repo=entry.github_repo, tag="v2.0.0", asset_name="acme-safe-2.0.0.zip", asset_bytes=z2
    )
    u2[api_url] = json.dumps([rel2]).encode()

    calls = {"n": 0}

    def _safety_becomes_active() -> tuple[str, ...]:
        calls["n"] += 1
        return () if calls["n"] == 1 else ("Live CAN session active",)

    with pytest.raises(catalog_net.PluginCatalogError, match="Live CAN session active"):
        plugin_catalog.update_installed_plugin(
            "acme.safe",
            plugins_dir,
            (entry,),
            safety_check=_safety_becomes_active,
            urlopen_fn=lambda req, timeout=0.0: _StubResponse(u2[str(req.full_url)]),
            staging_root=staging_root,
        )
    assert calls["n"] >= 2
    meta = catalog_models.read_install_meta(plugins_dir / "acme.safe")
    assert meta is not None and meta.version == "1.0.0"


def test_create_plugin_host_recovers_orphaned_swaps_on_startup(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    src_zip = tmp_path / "acme.boot-1.0.0.zip"
    src_zip.write_bytes(
        _make_plugin_zip(plugin_id="acme.boot", name="Acme Boot", version="1.0.0", marker="v1")
    )
    pkg = catalog_apply.prepare_local_plugin_package(src_zip)
    tx = catalog_apply.apply_verified_plugin(pkg, plugins_dir, overwrite=True)
    tx.commit()
    orphan = plugins_dir / ".plugin_backup_acme.boot_crash.zip"
    (plugins_dir / "acme.boot.zip").rename(orphan)

    host = create_plugin_host(include_entry_points=False, plugin_dirs=(plugins_dir,))
    rec = host.status("acme.boot")
    assert rec is not None
    assert rec.state == "loaded"
    assert (plugins_dir / "acme.boot.zip").is_file()
    assert not orphan.exists()


def test_catalog_cache_version_gating_and_github_releases_refresh(tmp_path: Path) -> None:
    cache_path = tmp_path / "plugin-catalog-cache.json"
    bundled = catalog_models.load_bundled_catalog()
    stale_entry = catalog_models.CatalogEntry(
        plugin_id="acme.stale",
        name="Acme Stale",
        github_repo="acme-org/acme-stale",
        asset_prefix="acme-stale-",
    )
    fresh_entry = catalog_models.CatalogEntry(
        plugin_id="acme.fresh",
        name="Acme Fresh",
        github_repo="acme-org/acme-fresh",
        asset_prefix="acme-fresh-",
    )

    # 1. Unversioned legacy disk cache is ignored on a real app version, accepted on dev 0.0.0.
    catalog_remote.save_catalog_cache((stale_entry,), cache_path=cache_path)
    assert catalog_remote.load_cached_catalog(cache_path, current_app_version="1.2.0") == bundled
    assert any(
        e.plugin_id == "acme.stale"
        for e in catalog_remote.load_cached_catalog(cache_path, current_app_version="0.0.0")
    )

    # 2. Older source_version cache does not roll back bundled catalog after app upgrade.
    catalog_remote.save_catalog_cache(
        (stale_entry,),
        cache_path=cache_path,
        source_version="1.1.0",
        source_tag="v1.1.0",
    )
    assert catalog_remote.load_cached_catalog(cache_path, current_app_version="1.2.0") == bundled
    assert any(
        e.plugin_id == "acme.stale"
        for e in catalog_remote.load_cached_catalog(cache_path, current_app_version="1.1.0")
    )

    # 3. GitHub Releases API refresh respects channel (stable vs prerelease), verifies digest,
    #    rejects older remote releases, and uses real api.github.com ETag/304 with 0 downloads.
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=50"
    pre_dl = f"https://github.com/{GITHUB_REPO}/releases/download/v2.0.0-rc.2/{PLUGIN_CATALOG_ASSET_NAME}"
    stable_dl = (
        f"https://github.com/{GITHUB_REPO}/releases/download/v1.5.0/{PLUGIN_CATALOG_ASSET_NAME}"
    )
    pre_payload = json.dumps({"schema_version": "1.0", "plugins": [fresh_entry.to_dict()]}).encode(
        "utf-8"
    )
    pre_sha = hashlib.sha256(pre_payload).hexdigest()
    stable_payload = json.dumps(
        {"schema_version": "1.0", "plugins": [stale_entry.to_dict()]}
    ).encode("utf-8")
    stable_sha = hashlib.sha256(stable_payload).hexdigest()

    releases_body = json.dumps(
        [
            {
                "tag_name": "sdk-v1.0.0",
                "draft": False,
                "prerelease": False,
                "assets": [],
            },
            {
                "tag_name": "v2.0.0-rc.2",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-12-05T00:00:00Z",
                "assets": [
                    {
                        "name": PLUGIN_CATALOG_ASSET_NAME,
                        "browser_download_url": pre_dl,
                        "digest": f"sha256:{pre_sha}",
                    }
                ],
            },
            {
                "tag_name": "v1.5.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-01T00:00:00Z",
                "assets": [
                    {
                        "name": PLUGIN_CATALOG_ASSET_NAME,
                        "browser_download_url": stable_dl,
                        "digest": f"sha256:{stable_sha}",
                    }
                ],
            },
        ]
    ).encode("utf-8")

    requests_seen: list[tuple[str, str | None]] = []

    def _router(req: Any, timeout: float = 0.0) -> Any:
        del timeout
        url = str(req.full_url)
        inm = req.get_header("If-none-match")
        requests_seen.append((url, inm))
        if url == api_url:
            if inm == '"studio-rel-1"':
                raise urllib.error.HTTPError(url, 304, "Not Modified", Message(), None)
            return _StubResponse(releases_body, headers={"ETag": '"studio-rel-1"'}, url=url)
        if url == pre_dl:
            return _StubResponse(pre_payload, url=url)
        if url == stable_dl:
            return _StubResponse(stable_payload, url=url)
        raise AssertionError(f"unexpected url: {url}")

    etag_cache = gh_rel.ReleaseETagCache()
    # App on v2.0.0-rc.1 refreshes against prerelease v2.0.0-rc.2 (not older v1.5.0 stable).
    entries1 = catalog_remote.refresh_catalog_from_github_releases(
        GITHUB_REPO,
        include_prereleases=True,
        cache_path=cache_path,
        urlopen_fn=_router,
        etag_cache=etag_cache,
        current_app_version="2.0.0-rc.1",
    )
    assert any(e.plugin_id == "acme.fresh" for e in entries1)
    assert not any(e.plugin_id == "acme.stale" for e in entries1)

    # Second refresh hits HTTP 304 on api.github.com and performs ZERO asset downloads.
    requests_seen.clear()
    entries2 = catalog_remote.refresh_catalog_from_github_releases(
        GITHUB_REPO,
        include_prereleases=True,
        cache_path=cache_path,
        urlopen_fn=_router,
        etag_cache=etag_cache,
        current_app_version="2.0.0-rc.1",
    )
    assert any(e.plugin_id == "acme.fresh" for e in entries2)
    assert requests_seen == [(api_url, '"studio-rel-1"')]

    # App on v3.0.0 ignores older v1.5.0/v2.0.0-rc.2 releases without downloading any asset.
    requests_seen.clear()
    entries3 = catalog_remote.refresh_catalog_from_github_releases(
        GITHUB_REPO,
        include_prereleases=False,
        cache_path=cache_path,
        urlopen_fn=_router,
        etag_cache=etag_cache,
        current_app_version="3.0.0",
    )
    assert entries3 == bundled
    assert all(url == api_url for url, _ in requests_seen)


def test_rolling_304_cache_miss_recovery_and_checksum_invalidation(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    staging_root = tmp_path / "staging"
    entry = catalog_models.CatalogEntry(
        plugin_id="acme.miss",
        name="Acme Miss",
        github_repo="acme-org/acme-miss",
        asset_prefix="acme-miss-",
    )
    api_url = "https://api.github.com/repos/acme-org/acme-miss/releases?per_page=30"

    z1 = _make_plugin_zip(plugin_id="acme.miss", name="Acme Miss", version="1.0.0", marker="b1")
    rel1, u1 = _make_release(
        repo=entry.github_repo,
        tag="v1.0.0",
        asset_name="acme-miss-1.0.0.zip",
        asset_bytes=z1,
        include_api_digest=False,
    )
    u1[api_url] = json.dumps([rel1]).encode()
    plugin_catalog.install_from_catalog(
        entry,
        plugins_dir,
        urlopen_fn=lambda req, timeout=0.0: _StubResponse(u1[str(req.full_url)]),
        staging_root=staging_root,
    )

    z2 = _make_plugin_zip(plugin_id="acme.miss", name="Acme Miss", version="1.0.0", marker="b2")
    sha2 = hashlib.sha256(z2).hexdigest()
    rel2, u2 = _make_release(
        repo=entry.github_repo,
        tag="v1.0.0",
        asset_name="acme-miss-1.0.0.zip",
        asset_bytes=z2,
        include_api_digest=False,
    )
    sums_url = f"https://github.com/{entry.github_repo}/releases/download/v1.0.0/SHA256SUMS.txt"
    state: dict[str, Any] = {
        "etag": '"m-b2"',
        "rel_body": json.dumps([rel2]).encode(),
        "sums_body": u2[sums_url],
        "fail_sums": False,
        "sums_hits": 0,
    }

    def _router(req: Any, timeout: float = 0.0) -> Any:
        del timeout
        url = str(req.full_url)
        if url == api_url:
            if req.get_header("If-none-match") == state["etag"]:
                raise urllib.error.HTTPError(url, 304, "Not Modified", Message(), None)
            return _StubResponse(state["rel_body"], headers={"ETag": state["etag"]}, url=url)
        if url == sums_url:
            state["sums_hits"] += 1
            if state["fail_sums"]:
                raise urllib.error.URLError("transient checksum outage")
            return _StubResponse(state["sums_body"], url=url)
        raise AssertionError(f"unexpected url {url}")

    cache = gh_rel.ReleaseETagCache()
    # Warm /releases ETag via resolve_latest_release() WITHOUT populating _checksum_manifests.
    catalog_models.resolve_latest_release(entry, urlopen_fn=_router, etag_cache=cache)
    assert cache.get_checksum_manifest(sums_url) is None

    # check_plugin_updates gets HTTP 304 on /releases -> cache miss fetches SHA256SUMS once.
    infos1 = plugin_catalog.check_plugin_updates(
        plugins_dir, (entry,), urlopen_fn=_router, etag_cache=cache
    )
    assert infos1[0].status == "update_available"
    assert infos1[0].effective_remote_sha256 == sha2
    assert state["sums_hits"] == 1

    # Publish rolling build #3 on same tag, but fail SHA256SUMS transiently on HTTP 200.
    z3 = _make_plugin_zip(plugin_id="acme.miss", name="Acme Miss", version="1.0.0", marker="b3")
    sha3 = hashlib.sha256(z3).hexdigest()
    rel3, u3 = _make_release(
        repo=entry.github_repo,
        tag="v1.0.0",
        asset_name="acme-miss-1.0.0.zip",
        asset_bytes=z3,
        include_api_digest=False,
    )
    state["etag"] = '"m-b3"'
    state["rel_body"] = json.dumps([rel3]).encode()
    state["sums_body"] = u3[sums_url]
    state["fail_sums"] = True

    infos2 = plugin_catalog.check_plugin_updates(
        plugins_dir, (entry,), urlopen_fn=_router, etag_cache=cache
    )
    # Old build #2 checksum manifest must have been invalidated (never stuck on stale sha2).
    assert cache.get_checksum_manifest(sums_url) is None
    assert infos2[0].status == "up_to_date"

    # Next check gets HTTP 304 on /releases and retries SHA256SUMS successfully -> detects sha3!
    state["fail_sums"] = False
    infos3 = plugin_catalog.check_plugin_updates(
        plugins_dir, (entry,), urlopen_fn=_router, etag_cache=cache
    )
    assert infos3[0].status == "update_available"
    assert infos3[0].effective_remote_sha256 == sha3


def test_fetch_bytes_conditional_rejects_truncated_and_invalid_200_from_etag_cache() -> None:
    cache = gh_rel.ReleaseETagCache()
    api_url = "https://api.github.com/repos/acme-org/demo/releases?per_page=30"

    # 1. Truncated HTTP 200 (Content-Length mismatch) raises and is NOT cached under ETag.
    def _truncated_urlopen(req: Any, timeout: float = 0.0) -> _StubResponse:
        del req, timeout
        return _StubResponse(
            b'[{"tag_name": "v1.0.0"',
            headers={"ETag": '"trunc-1"', "Content-Length": "512"},
            url=api_url,
        )

    with pytest.raises(gh_rel.ReleaseNetworkError, match="Incomplete response"):
        gh_rel.fetch_bytes_conditional(
            api_url,
            max_bytes=4096,
            timeout=5.0,
            host_allowed=gh_rel.is_allowed_api_host,
            headers={"User-Agent": "test"},
            urlopen_fn=_truncated_urlopen,
            etag_cache=cache,
            label="releases",
        )
    assert cache.get(api_url) is None

    # 2. Invalid JSON HTTP 200 fails validation before caching under ETag.
    def _corrupt_json_urlopen(req: Any, timeout: float = 0.0) -> _StubResponse:
        del req, timeout
        body = b"{not-a-json-array"
        return _StubResponse(
            body,
            headers={"ETag": '"bad-json"', "Content-Length": str(len(body))},
            url=api_url,
        )

    with pytest.raises(gh_rel.ReleaseTransportError, match="parse"):
        gh_rel.fetch_paginated_releases_json(
            "acme-org/demo",
            per_page=30,
            max_pages=1,
            user_agent="test",
            timeout=5.0,
            urlopen_fn=_corrupt_json_urlopen,
            etag_cache=cache,
        )
    assert cache.get(api_url) is None

    # 3. Invalid SHA256SUMS manifest under valid ETag is not cached in etag_cache.
    sums_url = "https://github.com/acme-org/demo/releases/download/v1.0.0/SHA256SUMS.txt"

    def _bad_sums_urlopen(req: Any, timeout: float = 0.0) -> _StubResponse:
        del req, timeout
        body = b"not a valid checksum line\n"
        return _StubResponse(
            body,
            headers={"ETag": '"bad-sums"', "Content-Length": str(len(body))},
            url=sums_url,
        )

    with pytest.raises(catalog_net.PluginCatalogError, match="malformed"):
        catalog_net._fetch_bytes(
            sums_url,
            max_bytes=4096,
            timeout=5.0,
            allowed_hosts=catalog_net.ALLOWED_DOWNLOAD_HOSTS,
            urlopen_fn=_bad_sums_urlopen,
            etag_cache=cache,
            validate_fn=lambda data: catalog_net.parse_sha256sums(data.decode("utf-8-sig")),
            label="SHA256SUMS.txt",
        )
    assert cache.get(sums_url) is None
