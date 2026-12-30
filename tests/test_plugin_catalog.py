"""Unit tests for the toolkit-free plugin catalog, fail-closed SHA-256 installer, and updater."""

from __future__ import annotations

import hashlib
import io
import json
import urllib.error
import zipfile
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

from nulz.plugins import (
    ALLOWED_API_HOSTS,
    ALLOWED_DOWNLOAD_HOSTS,
    CATALOG_SCHEMA_VERSION,
    INSTALL_META_FILENAME,
    PLUGIN_API_VERSION,
    CatalogEntry,
    PluginCatalogError,
    PluginHost,
    PluginInstallMeta,
    check_plugin_updates,
    compute_file_sha256,
    fetch_remote_catalog,
    install_from_catalog,
    is_api_compatible,
    load_bundled_catalog,
    parse_api_version,
    parse_semver,
    parse_sha256sums,
    read_install_meta,
    resolve_latest_release,
    update_installed_plugin,
    verify_file_sha256,
    write_install_meta,
)
from nulz.plugins.sdk import _CAPABILITY_OWNED_KEYS
from scripts import check_hygiene


class _FakeHttpResponse:
    """Minimal file-like HTTP response object for mocked urlopen_fn calls."""

    def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(body)
        self.headers = dict(headers or {"Content-Length": str(len(body))})
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def close(self) -> None:
        self.closed = True


def _build_valid_plugin_zip_bytes(
    *,
    plugin_id: str = "acme.demo",
    name: str = "Acme Demo Plugin",
    version: str = "1.0.0",
    api_version: str = PLUGIN_API_VERSION,
    marker_value: str = "v1",
    break_contract: bool = False,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "plugin.toml",
            f"[plugin]\n"
            f'id = "{plugin_id}"\n'
            f'name = "{name}"\n'
            f'version = "{version}"\n'
            f'api_version = "{api_version}"\n'
            f'entrypoint = "demo_mod:create_plugin"\n'
            f'capabilities = ["axis_binding"]\n',
        )
        if break_contract:
            zf.writestr(
                "demo_mod.py",
                "from nulz_studio_sdk import PluginManifest\n"
                "class DemoPlugin:\n"
                f"    manifest = PluginManifest(\n"
                f"        plugin_id={plugin_id!r}, name={name!r}, version={version!r}\n"
                "    )\n"
                "    register_ui = 'not-callable'\n"
                "    def register_core(self, ctx):\n"
                "        pass\n"
                "def create_plugin():\n"
                "    return DemoPlugin()\n",
            )
        else:
            zf.writestr(
                "demo_mod.py",
                "from nulz_studio_sdk import AxisBindingRule, PluginManifest\n"
                "class DemoPlugin:\n"
                f"    manifest = PluginManifest(\n"
                f"        plugin_id={plugin_id!r},\n"
                f"        name={name!r},\n"
                f"        version={version!r},\n"
                f"        api_version={api_version!r},\n"
                f"        capabilities=('axis_binding',),\n"
                f"    )\n"
                f"    marker = {marker_value!r}\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_axis_binding(\n"
                f"            AxisBindingRule(\n"
                f"                '{plugin_id}.flow', 'demo_flow', units_all=('demo flow',)\n"
                "            )\n"
                "        )\n"
                "def create_plugin():\n"
                "    return DemoPlugin()\n",
            )
    return buf.getvalue()


def _make_release_payload(
    *,
    repo: str,
    tag: str,
    asset_name: str,
    asset_bytes: bytes,
    checksums_name: str = "SHA256SUMS.txt",
    include_checksums: bool = True,
    checksum_override: str | None = None,
    prerelease: bool = False,
    draft: bool = False,
) -> tuple[dict[str, Any], dict[str, bytes | Exception]]:
    asset_url = f"https://github.com/{repo}/releases/download/{tag}/{asset_name}"
    checksums_url = f"https://github.com/{repo}/releases/download/{tag}/{checksums_name}"
    digest = checksum_override or hashlib.sha256(asset_bytes).hexdigest()
    checksums_body = f"{digest}  {asset_name}\n".encode()

    assets = [
        {
            "name": asset_name,
            "size": len(asset_bytes),
            "browser_download_url": asset_url,
        }
    ]
    url_map: dict[str, bytes | Exception] = {asset_url: asset_bytes}
    if include_checksums:
        assets.append(
            {
                "name": checksums_name,
                "size": len(checksums_body),
                "browser_download_url": checksums_url,
            }
        )
        url_map[checksums_url] = checksums_body

    release_obj = {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "published_at": "2026-01-01T00:00:00Z",
        "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
        "body": f"Release {tag}",
        "assets": assets,
    }
    return release_obj, url_map


def _make_router_urlopen(url_map: Mapping[str, bytes | Exception]):
    calls: list[str] = []

    def _urlopen(req, timeout=None):
        del timeout
        url = req.full_url if hasattr(req, "full_url") else str(req)
        calls.append(url)
        if url not in url_map:
            raise urllib.error.URLError(f"unexpected URL in test mock: {url}")
        target = url_map[url]
        if isinstance(target, Exception):
            raise target
        return _FakeHttpResponse(target)

    return _urlopen, calls


def test_load_bundled_catalog_schema_and_entries() -> None:
    assert check_hygiene.check_plugin_catalog() == []
    entries = load_bundled_catalog()
    assert len(entries) >= 1
    assert "api.github.com" in ALLOWED_API_HOSTS
    assert "github.com" in ALLOWED_DOWNLOAD_HOSTS
    valid_capabilities = frozenset(_CAPABILITY_OWNED_KEYS)
    for entry in entries:
        assert isinstance(entry, CatalogEntry)
        assert entry.plugin_id
        assert entry.name
        assert entry.github_repo and "/" in entry.github_repo
        assert entry.asset_suffix.endswith(".zip")
        assert parse_api_version(entry.api_version) >= (1, 0)
        assert is_api_compatible(entry.api_version, PLUGIN_API_VERSION)
        assert len(entry.capabilities) >= 1
        assert len(set(entry.capabilities)) == len(entry.capabilities)
        assert set(entry.capabilities) <= valid_capabilities


def test_semver_and_sha256sums_helpers(tmp_path: Path) -> None:
    assert parse_semver("v1.2.3") > parse_semver("1.2.3-rc.1")
    assert parse_semver("1.2.3-rc.2") > parse_semver("1.2.3-rc.1")
    assert parse_semver("2.0.0") > parse_semver("1.9.9")
    with pytest.raises(ValueError):
        parse_semver("not-a-version")

    sample = tmp_path / "sample.bin"
    sample.write_bytes(b"hello-nulz")
    digest = compute_file_sha256(sample)
    assert verify_file_sha256(sample, digest) == digest
    with pytest.raises(PluginCatalogError, match="SHA-256 mismatch"):
        verify_file_sha256(sample, "0" * 64)

    parsed = parse_sha256sums(f"# comment\n{digest}  *plugin-1.0.0.zip\n")
    assert parsed == {"plugin-1.0.0.zip": digest}
    with pytest.raises(PluginCatalogError):
        parse_sha256sums("malformed-line")
    with pytest.raises(PluginCatalogError):
        parse_sha256sums(f"{digest}  ../escape.zip\n")


def test_fetch_remote_catalog_merge_offline_fallback_and_host_allowlist() -> None:
    bundled = load_bundled_catalog()
    first_bundled_id = bundled[0].plugin_id

    remote_payload = {
        "schema_version": CATALOG_SCHEMA_VERSION,
        "plugins": [
            {
                "plugin_id": first_bundled_id,
                "name": "Updated Official Entry",
                "github_repo": bundled[0].github_repo,
                "asset_prefix": bundled[0].asset_prefix,
                "asset_suffix": ".zip",
                "api_version": PLUGIN_API_VERSION,
                "capabilities": ["protocol"],
            },
            {
                "plugin_id": "acme.remote_extra",
                "name": "Acme Remote Plugin",
                "github_repo": "acme-org/acme-plugin",
                "asset_prefix": "acme-plugin-",
                "asset_suffix": ".zip",
                "api_version": PLUGIN_API_VERSION,
                "capabilities": ["can_decoder"],
            },
        ],
    }
    remote_url = "https://github.com/nulz-org/studio/releases/download/catalog/plugin-catalog.json"
    urlopen_ok, calls = _make_router_urlopen(
        {remote_url: json.dumps(remote_payload).encode("utf-8")}
    )

    merged = fetch_remote_catalog(remote_url, urlopen_fn=urlopen_ok)
    assert calls == [remote_url]
    by_id = {e.plugin_id: e for e in merged}
    assert by_id[first_bundled_id].name == "Updated Official Entry"
    assert "acme.remote_extra" in by_id
    assert by_id["acme.remote_extra"].github_repo == "acme-org/acme-plugin"

    # Offline / network error falls back cleanly to bundled catalog.
    urlopen_offline, _ = _make_router_urlopen({remote_url: urllib.error.URLError("offline")})
    fallback = fetch_remote_catalog(remote_url, urlopen_fn=urlopen_offline)
    assert fallback == bundled

    # Host allowlist rejection (fail-closed): non-HTTPS and untrusted hosts raise error.
    for bad_url in (
        "http://github.com/nulz-org/studio/releases/download/v1/catalog.json",
        "https://evil.example.com/plugin-catalog.json",
        "https://github.com:8443/nulz-org/studio/catalog.json",
        "https://user:pass@github.com/nulz-org/studio/catalog.json",
    ):
        with pytest.raises(PluginCatalogError):
            fetch_remote_catalog(bad_url, urlopen_fn=urlopen_ok)


def test_fail_closed_sha256_verification_and_corrupt_zip(tmp_path: Path) -> None:
    entry = CatalogEntry(
        plugin_id="acme.demo",
        name="Acme Demo",
        github_repo="acme-org/acme-demo",
        asset_prefix="acme-demo-",
        asset_suffix=".zip",
    )
    api_url = "https://api.github.com/repos/acme-org/acme-demo/releases?per_page=30"
    valid_zip = _build_valid_plugin_zip_bytes(plugin_id="acme.demo", version="1.0.0")

    # 1. Missing SHA256SUMS.txt -> resolve_latest_release rejects release (fail-closed).
    rel_no_sums, urls_no_sums = _make_release_payload(
        repo="acme-org/acme-demo",
        tag="v1.0.0",
        asset_name="acme-demo-1.0.0.zip",
        asset_bytes=valid_zip,
        include_checksums=False,
    )
    urls_no_sums[api_url] = json.dumps([rel_no_sums]).encode("utf-8")
    urlopen_no_sums, _ = _make_router_urlopen(urls_no_sums)
    with pytest.raises(PluginCatalogError, match="SHA256SUMS"):
        resolve_latest_release(entry, urlopen_fn=urlopen_no_sums)

    # 2. Digest mismatch -> install_from_catalog fails closed and leaves target_root empty.
    rel_bad_sha, urls_bad_sha = _make_release_payload(
        repo="acme-org/acme-demo",
        tag="v1.0.0",
        asset_name="acme-demo-1.0.0.zip",
        asset_bytes=valid_zip,
        checksum_override="a" * 64,
    )
    urls_bad_sha[api_url] = json.dumps([rel_bad_sha]).encode("utf-8")
    urlopen_bad_sha, _ = _make_router_urlopen(urls_bad_sha)
    with pytest.raises(PluginCatalogError, match="SHA-256 mismatch"):
        install_from_catalog(
            entry,
            tmp_path / "p_mismatch",
            urlopen_fn=urlopen_bad_sha,
            staging_root=tmp_path / "stage_mismatch",
        )
    assert not (tmp_path / "p_mismatch").exists()

    # 3. Corrupt zip (even with matching SHA-256) -> fails package inspection cleanly.
    corrupt_bytes = b"not-a-valid-zip-archive"
    rel_corrupt, urls_corrupt = _make_release_payload(
        repo="acme-org/acme-demo",
        tag="v1.0.0",
        asset_name="acme-demo-1.0.0.zip",
        asset_bytes=corrupt_bytes,
    )
    urls_corrupt[api_url] = json.dumps([rel_corrupt]).encode("utf-8")
    urlopen_corrupt, _ = _make_router_urlopen(urls_corrupt)
    with pytest.raises(PluginCatalogError, match="package inspection"):
        install_from_catalog(
            entry,
            tmp_path / "p_corrupt",
            urlopen_fn=urlopen_corrupt,
            staging_root=tmp_path / "stage_corrupt",
        )
    assert not (tmp_path / "p_corrupt").exists()


def test_install_from_catalog_end_to_end_meta_and_plugin_host_load(tmp_path: Path) -> None:
    entry = CatalogEntry(
        plugin_id="acme.demo",
        name="Acme Demo Plugin",
        github_repo="acme-org/acme-demo",
        asset_prefix="acme-demo-",
        asset_suffix=".zip",
    )
    api_url = "https://api.github.com/repos/acme-org/acme-demo/releases?per_page=30"
    zip_v1 = _build_valid_plugin_zip_bytes(
        plugin_id="acme.demo", version="1.0.0", marker_value="installed-v1"
    )
    rel_v1, url_map = _make_release_payload(
        repo="acme-org/acme-demo",
        tag="v1.0.0",
        asset_name="acme-demo-1.0.0.zip",
        asset_bytes=zip_v1,
    )
    url_map[api_url] = json.dumps([rel_v1]).encode("utf-8")
    urlopen_fn, _ = _make_router_urlopen(url_map)

    stages: list[str] = []
    plugins_root = tmp_path / "installed_plugins"
    # verify_contract is retained as a compatibility no-op (defaults to False and never executes
    # verify_plugin_contract() inside install workers).
    with mock.patch(
        "nulz.plugins.sdk.verify_plugin_contract",
        side_effect=AssertionError("verify_plugin_contract must not run during install"),
    ):
        result = install_from_catalog(
            entry,
            plugins_root,
            verify_contract=True,
            urlopen_fn=urlopen_fn,
            progress_cb=lambda stage, cur, tot: stages.append(stage),
        )

    assert result.ok is True
    assert result.plugin_id == "acme.demo"
    assert result.version == "1.0.0"
    assert result.upgraded is False
    assert result.sha256 == hashlib.sha256(zip_v1).hexdigest()
    assert result.install_path == (plugins_root / "acme.demo").resolve()
    assert (result.install_path / INSTALL_META_FILENAME).is_file()
    assert "checksums" in stages
    assert "verify_sha256" in stages
    assert "verify_contract" not in stages
    assert "install" in stages

    meta = read_install_meta(result.install_path)
    assert meta is not None
    assert meta.plugin_id == "acme.demo"
    assert meta.version == "1.0.0"
    assert meta.github_repo == "acme-org/acme-demo"
    assert meta.release_tag == "v1.0.0"
    assert meta.sha256 == result.sha256

    # write_install_meta / read_install_meta roundtrip check.
    meta_dir = tmp_path / "meta_roundtrip"
    write_install_meta(meta_dir, PluginInstallMeta(plugin_id="acme.meta", version="0.1.0"))
    loaded_meta = read_install_meta(meta_dir)
    assert loaded_meta is not None and loaded_meta.plugin_id == "acme.meta"

    # Installed plugin loads cleanly into PluginHost and contributes its capability.
    host = PluginHost()
    host.load_core(include_entry_points=False, plugin_dirs=(plugins_root,))
    rec = host.status("acme.demo")
    assert rec is not None
    assert rec.state == "loaded"
    plugin_obj = host.get_plugin("acme.demo")
    assert plugin_obj is not None
    assert plugin_obj.marker == "installed-v1"
    assert len(host.axis_bindings.all()) == 1


def test_check_plugin_updates_and_safe_upgrade_with_rollback(tmp_path: Path) -> None:
    entry_a = CatalogEntry(
        plugin_id="acme.alpha",
        name="Acme Alpha",
        github_repo="acme-org/acme-alpha",
        asset_prefix="acme-alpha-",
        asset_suffix=".zip",
    )
    entry_b = CatalogEntry(
        plugin_id="acme.beta",
        name="Acme Beta",
        github_repo="acme-org/acme-beta",
        asset_prefix="acme-beta-",
        asset_suffix=".zip",
    )
    entry_c = CatalogEntry(
        plugin_id="acme.gamma",
        name="Acme Gamma",
        github_repo="acme-org/acme-gamma",
        asset_prefix="acme-gamma-",
        asset_suffix=".zip",
    )
    catalog = (entry_a, entry_b, entry_c)
    plugins_root = tmp_path / "plugins"

    # Install v1.0.0 for all three plugins.
    for entry, ver in ((entry_a, "1.0.0"), (entry_b, "1.0.0"), (entry_c, "1.0.0")):
        zbytes = _build_valid_plugin_zip_bytes(
            plugin_id=entry.plugin_id,
            name=entry.name,
            version=ver,
            marker_value=f"{entry.plugin_id}-v1",
        )
        rel, umap = _make_release_payload(
            repo=entry.github_repo,
            tag=f"v{ver}",
            asset_name=f"{entry.asset_prefix}{ver}.zip",
            asset_bytes=zbytes,
        )
        umap[f"https://api.github.com/repos/{entry.github_repo}/releases?per_page=30"] = json.dumps(
            [rel]
        ).encode("utf-8")
        urlopen_init, _ = _make_router_urlopen(umap)
        install_from_catalog(entry, plugins_root, urlopen_fn=urlopen_init)

    # Now mock remote state:
    # - acme.alpha -> update_available (1.2.0)
    # - acme.beta  -> up_to_date (1.0.0)
    # - acme.gamma -> error (network failure)
    zip_a_v2 = _build_valid_plugin_zip_bytes(
        plugin_id="acme.alpha", name="Acme Alpha", version="1.2.0", marker_value="alpha-v2"
    )
    rel_a_v2, umap_check = _make_release_payload(
        repo=entry_a.github_repo,
        tag="v1.2.0",
        asset_name="acme-alpha-1.2.0.zip",
        asset_bytes=zip_a_v2,
    )
    zip_b_v1 = _build_valid_plugin_zip_bytes(
        plugin_id="acme.beta", name="Acme Beta", version="1.0.0", marker_value="acme.beta-v1"
    )
    rel_b_v1, umap_b = _make_release_payload(
        repo=entry_b.github_repo,
        tag="v1.0.0",
        asset_name="acme-beta-1.0.0.zip",
        asset_bytes=zip_b_v1,
    )
    umap_check.update(umap_b)
    umap_check[f"https://api.github.com/repos/{entry_a.github_repo}/releases?per_page=30"] = (
        json.dumps([rel_a_v2]).encode("utf-8")
    )
    umap_check[f"https://api.github.com/repos/{entry_b.github_repo}/releases?per_page=30"] = (
        json.dumps([rel_b_v1]).encode("utf-8")
    )
    umap_check[f"https://api.github.com/repos/{entry_c.github_repo}/releases?per_page=30"] = (
        urllib.error.URLError("simulated outage")
    )
    urlopen_check, _ = _make_router_urlopen(umap_check)

    updates = check_plugin_updates(plugins_root, catalog, urlopen_fn=urlopen_check)
    by_id = {u.plugin_id: u for u in updates}
    assert by_id["acme.alpha"].status == "update_available"
    assert by_id["acme.alpha"].installed_version == "1.0.0"
    assert by_id["acme.alpha"].latest_version == "1.2.0"
    assert by_id["acme.beta"].status == "up_to_date"
    assert by_id["acme.gamma"].status == "error"
    assert "simulated outage" in by_id["acme.gamma"].error

    # 1. update_installed_plugin blocks when safety_check refuses (bool False, str reason, or list).
    for blocker in (
        lambda: False,
        lambda: "ECU flashing session is active",
        lambda: ["CAN recording in progress"],
    ):
        with pytest.raises(PluginCatalogError, match="blocked"):
            update_installed_plugin(
                "acme.alpha",
                plugins_root,
                catalog,
                safety_check=blocker,
                urlopen_fn=urlopen_check,
            )
    # Still at v1.0.0 after blocked update.
    meta_blocked = read_install_meta(plugins_root / "acme.alpha")
    assert meta_blocked is not None
    assert meta_blocked.version == "1.0.0"

    # 2. If new archive fails static package inspection (e.g. manifest/plugin_id mismatch),
    # existing v1.0.0 remains completely intact.
    zip_a_wrong_id = _build_valid_plugin_zip_bytes(
        plugin_id="acme.other",
        name="Acme Other",
        version="1.3.0",
    )
    rel_a_broken, umap_broken = _make_release_payload(
        repo=entry_a.github_repo,
        tag="v1.3.0",
        asset_name="acme-alpha-1.3.0.zip",
        asset_bytes=zip_a_wrong_id,
    )
    umap_broken[f"https://api.github.com/repos/{entry_a.github_repo}/releases?per_page=30"] = (
        json.dumps([rel_a_broken]).encode("utf-8")
    )
    urlopen_broken, _ = _make_router_urlopen(umap_broken)
    with pytest.raises(PluginCatalogError, match="does not match catalog entry"):
        update_installed_plugin(
            "acme.alpha",
            plugins_root,
            catalog,
            safety_check=lambda: (),
            verify_contract=True,
            urlopen_fn=urlopen_broken,
        )
    # Original v1.0.0 installation is untouched.
    meta_still_v1 = read_install_meta(plugins_root / "acme.alpha")
    assert meta_still_v1 is not None and meta_still_v1.version == "1.0.0"

    # 3. Clean upgrade when safety_check passes and new archive is verified.
    upgrade_res = update_installed_plugin(
        "acme.alpha",
        plugins_root,
        catalog,
        safety_check=lambda: True,
        verify_contract=True,
        urlopen_fn=urlopen_check,
    )
    assert upgrade_res.ok is True
    assert upgrade_res.upgraded is True
    assert upgrade_res.previous_version == "1.0.0"
    assert upgrade_res.version == "1.2.0"
    meta_v2 = read_install_meta(plugins_root / "acme.alpha")
    assert meta_v2 is not None and meta_v2.version == "1.2.0"

    # Verify upgraded plugin loads cleanly in PluginHost with updated marker.
    host = PluginHost()
    host.load_core(include_entry_points=False, plugin_dirs=(plugins_root,))
    upgraded_plugin = host.get_plugin("acme.alpha")
    assert upgraded_plugin is not None
    assert upgraded_plugin.marker == "alpha-v2"


def test_check_plugin_updates_detects_rolling_release_tag_and_sha256_at_same_semver(
    tmp_path: Path,
) -> None:
    entry = CatalogEntry(
        plugin_id="acme.rolling",
        name="Acme Rolling",
        github_repo="acme-org/acme-rolling",
        asset_prefix="acme-rolling-",
        asset_suffix=".zip",
    )
    plugins_root = tmp_path / "plugins"

    zip_b1 = _build_valid_plugin_zip_bytes(
        plugin_id="acme.rolling",
        name="Acme Rolling",
        version="1.0.0",
        marker_value="build-1",
    )
    rel_b1, umap_install = _make_release_payload(
        repo=entry.github_repo,
        tag="build-20261221-100000-aaaa1111",
        asset_name="acme-rolling-v1.0.0.zip",
        asset_bytes=zip_b1,
    )
    rel_b1["published_at"] = "2026-12-21T10:00:00Z"
    umap_install[f"https://api.github.com/repos/{entry.github_repo}/releases?per_page=30"] = (
        json.dumps([rel_b1]).encode("utf-8")
    )
    urlopen_install, _ = _make_router_urlopen(umap_install)
    res = install_from_catalog(entry, plugins_root, urlopen_fn=urlopen_install)
    assert res.ok is True
    assert res.meta.release_tag == "build-20261221-100000-aaaa1111"

    # 1. Identical release_tag and SHA-256 -> up_to_date.
    updates_same = check_plugin_updates(plugins_root, (entry,), urlopen_fn=urlopen_install)
    assert len(updates_same) == 1
    assert updates_same[0].status == "up_to_date"

    # 2. Newer rolling release_tag with the same SemVer (1.0.0) -> update_available.
    zip_b2 = _build_valid_plugin_zip_bytes(
        plugin_id="acme.rolling",
        name="Acme Rolling",
        version="1.0.0",
        marker_value="build-2",
    )
    rel_b2, umap_b2 = _make_release_payload(
        repo=entry.github_repo,
        tag="build-20261221-140000-bbbb2222",
        asset_name="acme-rolling-v1.0.0.zip",
        asset_bytes=zip_b2,
    )
    rel_b2["published_at"] = "2026-12-21T14:00:00Z"
    umap_b2[f"https://api.github.com/repos/{entry.github_repo}/releases?per_page=30"] = json.dumps(
        [rel_b1, rel_b2]
    ).encode("utf-8")
    urlopen_b2, _ = _make_router_urlopen(umap_b2)
    updates_tag = check_plugin_updates(plugins_root, (entry,), urlopen_fn=urlopen_b2)
    assert len(updates_tag) == 1
    assert updates_tag[0].status == "update_available"
    assert updates_tag[0].release is not None
    assert updates_tag[0].release.tag_name == "build-20261221-140000-bbbb2222"

    # 3. Re-uploaded asset under the same release_tag with different SHA-256 -> update_available.
    rel_reupload, umap_reupload = _make_release_payload(
        repo=entry.github_repo,
        tag="build-20261221-100000-aaaa1111",
        asset_name="acme-rolling-v1.0.0.zip",
        asset_bytes=zip_b2,
    )
    umap_reupload[f"https://api.github.com/repos/{entry.github_repo}/releases?per_page=30"] = (
        json.dumps([rel_reupload]).encode("utf-8")
    )
    urlopen_reupload, _ = _make_router_urlopen(umap_reupload)
    updates_sha = check_plugin_updates(plugins_root, (entry,), urlopen_fn=urlopen_reupload)
    assert len(updates_sha) == 1
    assert updates_sha[0].status == "update_available"


def test_check_and_update_prerelease_plugins_with_channel_and_auto_opt_in(
    tmp_path: Path,
) -> None:
    entry = CatalogEntry(
        plugin_id="acme.pre",
        name="Acme Pre",
        github_repo="acme-org/acme-pre",
        asset_prefix="acme-pre-",
        asset_suffix=".zip",
    )
    plugins_root = tmp_path / "plugins"

    zip_v1 = _build_valid_plugin_zip_bytes(
        plugin_id="acme.pre", name="Acme Pre", version="1.0.0", marker_value="v1"
    )
    rel_v1, umap_v1 = _make_release_payload(
        repo=entry.github_repo,
        tag="v1.0.0",
        asset_name="acme-pre-v1.0.0.zip",
        asset_bytes=zip_v1,
    )
    zip_rc1 = _build_valid_plugin_zip_bytes(
        plugin_id="acme.pre", name="Acme Pre", version="1.1.0-rc.1", marker_value="rc1"
    )
    rel_rc1, umap_rc1 = _make_release_payload(
        repo=entry.github_repo,
        tag="v1.1.0-rc.1",
        asset_name="acme-pre-v1.1.0-rc.1.zip",
        asset_bytes=zip_rc1,
        prerelease=True,
    )
    zip_rc2 = _build_valid_plugin_zip_bytes(
        plugin_id="acme.pre", name="Acme Pre", version="1.1.0-rc.2", marker_value="rc2"
    )
    rel_rc2, umap_rc2 = _make_release_payload(
        repo=entry.github_repo,
        tag="v1.1.0-rc.2",
        asset_name="acme-pre-v1.1.0-rc.2.zip",
        asset_bytes=zip_rc2,
        prerelease=True,
    )

    # Install stable v1.0.0 first.
    umap_init = dict(umap_v1)
    umap_init[f"https://api.github.com/repos/{entry.github_repo}/releases?per_page=30"] = (
        json.dumps([rel_rc1, rel_v1]).encode("utf-8")
    )
    urlopen_init, _ = _make_router_urlopen(umap_init)
    res_v1 = install_from_catalog(entry, plugins_root, urlopen_fn=urlopen_init)
    assert res_v1.version == "1.0.0"

    # 1. Stable plugin + include_prereleases=False -> skips rc.1, reports up_to_date.
    upd_stable = check_plugin_updates(
        plugins_root, (entry,), urlopen_fn=urlopen_init, include_prereleases=False
    )
    assert upd_stable[0].status == "up_to_date"

    # 2. Stable plugin + include_prereleases=True -> sees rc.1 and upgrades to rc.1.
    umap_pre = {**umap_v1, **umap_rc1}
    umap_pre[f"https://api.github.com/repos/{entry.github_repo}/releases?per_page=30"] = json.dumps(
        [rel_rc1, rel_v1]
    ).encode("utf-8")
    urlopen_pre, _ = _make_router_urlopen(umap_pre)
    upd_pre = check_plugin_updates(
        plugins_root, (entry,), urlopen_fn=urlopen_pre, include_prereleases=True
    )
    assert upd_pre[0].status == "update_available"
    assert upd_pre[0].latest_version == "1.1.0-rc.1"
    res_rc1 = update_installed_plugin(
        "acme.pre",
        plugins_root,
        (entry,),
        urlopen_fn=urlopen_pre,
        include_prereleases=True,
    )
    assert res_rc1.version == "1.1.0-rc.1"

    # 3. Once installed on prerelease 1.1.0-rc.1, even include_prereleases=False
    # automatically tracks newer 1.1.0-rc.2 and upgrades cleanly without downgrading.
    umap_rc2_all = {**umap_v1, **umap_rc1, **umap_rc2}
    umap_rc2_all[f"https://api.github.com/repos/{entry.github_repo}/releases?per_page=30"] = (
        json.dumps([rel_rc2, rel_rc1, rel_v1]).encode("utf-8")
    )
    urlopen_rc2, _ = _make_router_urlopen(umap_rc2_all)
    upd_auto = check_plugin_updates(
        plugins_root, (entry,), urlopen_fn=urlopen_rc2, include_prereleases=False
    )
    assert upd_auto[0].status == "update_available"
    assert upd_auto[0].latest_version == "1.1.0-rc.2"
    res_rc2 = update_installed_plugin(
        "acme.pre",
        plugins_root,
        (entry,),
        urlopen_fn=urlopen_rc2,
        include_prereleases=False,
    )
    assert res_rc2.version == "1.1.0-rc.2"
