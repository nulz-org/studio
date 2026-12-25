"""Unit tests for remote plugin catalog channel gating, SHA256SUMS verification, and ETag cache."""

from __future__ import annotations

import hashlib
import io
import json
import urllib.error
from email.message import Message
from typing import TYPE_CHECKING, Any, Self

from nulz import GITHUB_REPO, PLUGIN_CATALOG_ASSET_NAME
from nulz import _github_releases as gh_rel
from nulz.plugins import catalog_models, catalog_remote
from nulz.services import DefaultPluginCatalogService

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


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


def test_catalog_cache_blocks_prerelease_leak_into_stable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_path = tmp_path / "plugin-catalog-cache.json"
    bundled = catalog_models.load_bundled_catalog()
    pre_entry = catalog_models.CatalogEntry(
        plugin_id="acme.pre_only",
        name="Acme Pre",
        github_repo="acme-org/acme-pre",
        asset_prefix="acme-pre-",
    )
    catalog_remote.save_catalog_cache(
        (pre_entry,),
        cache_path=cache_path,
        source_version="1.1.0-rc.1",
        source_tag="v1.1.0-rc.1",
        source_sha256="a" * 64,
    )

    # Stable app v1.0.0 on stable channel must NOT load v1.1.0-rc.1 prerelease cache.
    assert (
        catalog_remote.load_cached_catalog(
            cache_path, current_app_version="1.0.0", include_prereleases=False
        )
        == bundled
    )
    # Dev 0.0.0 on stable channel must also reject prerelease cache.
    assert (
        catalog_remote.load_cached_catalog(
            cache_path, current_app_version="0.0.0", include_prereleases=False
        )
        == bundled
    )
    # Opting into prereleases or running a prerelease build itself allows the cache.
    assert any(
        e.plugin_id == "acme.pre_only"
        for e in catalog_remote.load_cached_catalog(
            cache_path, current_app_version="1.0.0", include_prereleases=True
        )
    )
    assert any(
        e.plugin_id == "acme.pre_only"
        for e in catalog_remote.load_cached_catalog(
            cache_path, current_app_version="1.1.0-rc.1", include_prereleases=False
        )
    )

    # DefaultPluginCatalogService respects include_prereleases locally on a stable app version.
    monkeypatch.setattr(catalog_remote, "__version__", "1.0.0")
    svc = DefaultPluginCatalogService(cache_path=cache_path)
    assert svc.load_entries() == bundled
    assert any(e.plugin_id == "acme.pre_only" for e in svc.load_entries(include_prereleases=True))

    # Offline fallback of refresh_catalog_from_github_releases on stable rejects prerelease cache.
    def _fail_net(req: Any, timeout: float = 0.0) -> Any:
        del req, timeout
        raise urllib.error.URLError("offline")

    assert (
        catalog_remote.refresh_catalog_from_github_releases(
            GITHUB_REPO,
            include_prereleases=False,
            cache_path=cache_path,
            urlopen_fn=_fail_net,
            current_app_version="1.0.0",
        )
        == bundled
    )


def test_remote_catalog_sha256sums_verification_and_fail_closed(tmp_path: Path) -> None:
    bundled = catalog_models.load_bundled_catalog()
    verified_entry = catalog_models.CatalogEntry(
        plugin_id="acme.verified_cat",
        name="Acme Verified",
        github_repo="acme-org/acme-verified",
        asset_prefix="acme-verified-",
    )
    cat_bytes = json.dumps({"schema_version": "1.0", "plugins": [verified_entry.to_dict()]}).encode(
        "utf-8"
    )
    cat_sha = hashlib.sha256(cat_bytes).hexdigest()
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=50"
    cat_url = (
        f"https://github.com/{GITHUB_REPO}/releases/download/v1.5.0/{PLUGIN_CATALOG_ASSET_NAME}"
    )
    sums_url = f"https://github.com/{GITHUB_REPO}/releases/download/v1.5.0/SHA256SUMS.txt"
    good_sums = f"{cat_sha}  {PLUGIN_CATALOG_ASSET_NAME}\n".encode()

    # 1. Release with SHA256SUMS.txt and NO asset.digest succeeds and caches; HTTP 304 does 0 dl.
    cache_ok = tmp_path / "cache-ok.json"
    rel_sums_only = json.dumps(
        [
            {
                "tag_name": "v1.5.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-01T00:00:00Z",
                "assets": [
                    {"name": PLUGIN_CATALOG_ASSET_NAME, "browser_download_url": cat_url},
                    {"name": "SHA256SUMS.txt", "browser_download_url": sums_url},
                ],
            }
        ]
    ).encode()
    hits: list[str] = []

    def _router_ok(req: Any, timeout: float = 0.0) -> Any:
        del timeout
        url = str(req.full_url)
        hits.append(url)
        if url == api_url:
            if req.get_header("If-none-match") == '"cat-v15"':
                raise urllib.error.HTTPError(url, 304, "Not Modified", Message(), None)
            return _StubResponse(rel_sums_only, headers={"ETag": '"cat-v15"'}, url=url)
        if url == sums_url:
            return _StubResponse(good_sums, url=url)
        if url == cat_url:
            return _StubResponse(cat_bytes, url=url)
        raise AssertionError(f"unexpected url: {url}")

    etag_cache = gh_rel.ReleaseETagCache()
    entries1 = catalog_remote.refresh_catalog_from_github_releases(
        GITHUB_REPO,
        cache_path=cache_ok,
        urlopen_fn=_router_ok,
        etag_cache=etag_cache,
        current_app_version="1.0.0",
    )
    assert any(e.plugin_id == "acme.verified_cat" for e in entries1)
    assert hits == [api_url, sums_url, cat_url]

    hits.clear()
    entries2 = catalog_remote.refresh_catalog_from_github_releases(
        GITHUB_REPO,
        cache_path=cache_ok,
        urlopen_fn=_router_ok,
        etag_cache=etag_cache,
        current_app_version="1.0.0",
    )
    assert any(e.plugin_id == "acme.verified_cat" for e in entries2)
    assert hits == [api_url]

    # 2. Release where SHA256SUMS.txt disagrees with asset.digest fails closed without caching.
    cache_bad = tmp_path / "cache-bad.json"
    rel_mismatch = json.dumps(
        [
            {
                "tag_name": "v1.5.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-01T00:00:00Z",
                "assets": [
                    {
                        "name": PLUGIN_CATALOG_ASSET_NAME,
                        "browser_download_url": cat_url,
                        "digest": f"sha256:{'0' * 64}",
                    },
                    {"name": "SHA256SUMS.txt", "browser_download_url": sums_url},
                ],
            }
        ]
    ).encode()

    def _router_mismatch(req: Any, timeout: float = 0.0) -> Any:
        del timeout
        url = str(req.full_url)
        if url == api_url:
            return _StubResponse(rel_mismatch, url=url)
        if url == sums_url:
            return _StubResponse(good_sums, url=url)
        raise AssertionError(f"must not download catalog on digest mismatch: {url}")

    assert (
        catalog_remote.refresh_catalog_from_github_releases(
            GITHUB_REPO,
            cache_path=cache_bad,
            urlopen_fn=_router_mismatch,
            current_app_version="1.0.0",
        )
        == bundled
    )
    assert not cache_bad.exists()

    # 3. Release with neither SHA256SUMS.txt nor asset.digest fails closed without downloading.
    cache_unsigned = tmp_path / "cache-unsigned.json"
    rel_unsigned = json.dumps(
        [
            {
                "tag_name": "v1.5.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-01T00:00:00Z",
                "assets": [
                    {"name": PLUGIN_CATALOG_ASSET_NAME, "browser_download_url": cat_url},
                ],
            }
        ]
    ).encode()

    def _router_unsigned(req: Any, timeout: float = 0.0) -> Any:
        del timeout
        url = str(req.full_url)
        if url == api_url:
            return _StubResponse(rel_unsigned, url=url)
        raise AssertionError(f"must not download unsigned catalog: {url}")

    assert (
        catalog_remote.refresh_catalog_from_github_releases(
            GITHUB_REPO,
            cache_path=cache_unsigned,
            urlopen_fn=_router_unsigned,
            current_app_version="1.0.0",
        )
        == bundled
    )
    assert not cache_unsigned.exists()


def test_etag_cache_partial_304_preserves_pagination_chain() -> None:
    cache = gh_rel.ReleaseETagCache()
    repo = "acme-org/paged"
    p1 = f"https://api.github.com/repos/{repo}/releases?per_page=50"
    p2 = f"https://api.github.com/repos/{repo}/releases?per_page=50&page=2"
    p3 = f"https://api.github.com/repos/{repo}/releases?per_page=50&page=3"

    state: dict[str, Any] = {"p1_etag": '"p1-v1"', "p1_body": b'[{"tag_name": "v3.0.0"}]'}

    def _router(req: Any, timeout: float = 0.0) -> Any:
        del timeout
        url = str(req.full_url)
        inm = req.get_header("If-none-match")
        if url == p1:
            if inm == state["p1_etag"]:
                raise urllib.error.HTTPError(url, 304, "Not Modified", Message(), None)
            return _StubResponse(
                state["p1_body"],
                headers={"ETag": state["p1_etag"], "Link": f'<{p2}>; rel="next"'},
                url=url,
            )
        if url == p2:
            if inm == '"p2-v1"':
                raise urllib.error.HTTPError(url, 304, "Not Modified", Message(), None)
            return _StubResponse(
                b'[{"tag_name": "v2.0.0"}]',
                headers={"ETag": '"p2-v1"', "Link": f'<{p3}>; rel="next"'},
                url=url,
            )
        if url == p3:
            if inm == '"p3-v1"':
                raise urllib.error.HTTPError(url, 304, "Not Modified", Message(), None)
            return _StubResponse(
                b'[{"tag_name": "v1.0.0"}]',
                headers={"ETag": '"p3-v1"'},
                url=url,
            )
        raise AssertionError(f"unexpected url: {url}")

    # Full 4-page traversal warms p1 -> p2 -> p3 chain.
    items1, not_mod1 = gh_rel.fetch_paginated_releases_json(
        repo,
        per_page=50,
        max_pages=4,
        user_agent="test",
        timeout=5.0,
        urlopen_fn=_router,
        etag_cache=cache,
    )
    assert len(items1) == 3
    assert not not_mod1
    assert cache.get(p2) is not None
    assert cache.get(p3) is not None

    # Partial 2-page 304 traversal must NOT truncate p3 from the recorded chain.
    items2, not_mod2 = gh_rel.fetch_paginated_releases_json(
        repo,
        per_page=50,
        max_pages=2,
        user_agent="test",
        timeout=5.0,
        urlopen_fn=_router,
        etag_cache=cache,
    )
    assert len(items2) == 2
    assert not_mod2

    # When page 1 changes (HTTP 200) and stops after page 1, BOTH p2 and p3 must be invalidated.
    state["p1_etag"] = '"p1-v2"'
    state["p1_body"] = b'[{"tag_name": "v4.0.0"}]'
    items3, not_mod3 = gh_rel.fetch_paginated_releases_json(
        repo,
        per_page=50,
        max_pages=1,
        user_agent="test",
        timeout=5.0,
        urlopen_fn=_router,
        etag_cache=cache,
    )
    assert len(items3) == 1
    assert not not_mod3
    assert cache.get(p2) is None
    assert cache.get(p3) is None
