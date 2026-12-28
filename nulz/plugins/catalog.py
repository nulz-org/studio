"""Toolkit-free universal plugin catalog, fail-closed SHA-256 installer, and updater.

Uses only the Python standard library so plugin discovery, installation, and
update checks work identically in headless CLI sessions and desktop builds.

Security invariants:
- HTTPS-only requests restricted to allowlisted GitHub API and release-asset hosts.
- Mandatory SHA-256 verification against ``SHA256SUMS.txt`` (or ``SHA256SUMS``)
  cross-checked with GitHub Release API ``asset.digest`` before unpacking (fail-closed).
- Strict ZIP member validation (no symlinks, path traversal, absolute paths,
  NUL bytes, or archive bombs) with bounded read limits.
- Repository provenance pinning: installed ``meta.github_repo`` takes precedence
  when a catalog entry disagrees.
- Two-phase download + transactional hot-reload swap with explicit commit/rollback.
"""

from __future__ import annotations

import hmac
import logging
import urllib.error
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz._updater_changelog import build_combined_changelog
from nulz._updater_types import _published_sort_key
from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    PluginManifest,
    validate_plugin_id,
)
from nulz.plugins.catalog_apply import (
    PluginApplyTransaction,
    PluginPackageSourceKind,
    VerifiedPluginPackage,
    _enforce_safety_check,
    apply_verified_plugin,
    download_and_verify_plugin,
    plugin_staging_path,
    prepare_local_plugin_package,
    recover_interrupted_plugin_swaps,
    validate_apply_preconditions,
)
from nulz.plugins.catalog_models import (
    CatalogEntry,
    PluginInstallMeta,
    PluginInstallResult,
    PluginReleaseIdentity,
    PluginReleaseInfo,
    PluginUpdateInfo,
    ReleaseApiVersionRule,
    _extract_release_semver,
    _parse_catalog_payload,
    _safe_asset_name,
    default_catalog_cache_path,
    fetch_remote_catalog,
    is_plugin_release_skipped,
    load_bundled_catalog,
    load_cached_catalog,
    plugin_skip_key,
    read_install_meta,
    refresh_catalog_from_github_releases,
    refresh_remote_catalog_cache,
    resolve_latest_release,
    resolve_plugin_releases,
    save_catalog_cache,
    write_install_meta,
)
from nulz.plugins.catalog_net import (
    ALLOWED_API_HOSTS,
    ALLOWED_DOWNLOAD_HOSTS,
    CATALOG_SCHEMA_VERSION,
    CHECKSUM_FILENAMES,
    DEFAULT_CATALOG_TIMEOUT,
    DEFAULT_DOWNLOAD_TIMEOUT,
    DEFAULT_RELEASE_TIMEOUT,
    DOWNLOAD_CHUNK_BYTES,
    INSTALL_META_FILENAME,
    MAX_API_RESPONSE_BYTES,
    MAX_CHECKSUM_BYTES,
    MAX_PLUGIN_ARCHIVE_BYTES,
    MAX_REDIRECTS,
    PluginCatalogCancelledError,
    PluginCatalogError,
    ReleaseETagCache,
    SemVer,
    UpdateStatus,
    _build_https_opener,
    _create_ssl_context,
    _download_to_file,
    _fetch_bytes,
    _invoke_urlopen,
    _SafeHttpsRedirectHandler,
    _validate_github_repo,
    _validate_https_url,
    compute_file_sha256,
    parse_semver,
    parse_sha256sums,
    resolve_expected_sha256,
    verify_file_sha256,
)
from nulz.plugins.sdk import inspect_plugin_package

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Mapping, Sequence

_logger = logging.getLogger(__name__)


def install_from_catalog(  # noqa: PLR0913
    entry: CatalogEntry,
    target_root: Path | str,
    *,
    release: PluginReleaseInfo | None = None,
    safety_check: Callable[[], Sequence[str] | str | bool | None] | None = None,
    verify_contract: bool = False,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
    staging_root: Path | None = None,
) -> PluginInstallResult:
    """Download, verify SHA-256 + static package invariants, and atomically install a plugin.

    ``verify_contract`` is retained as a backward-compatible no-op keyword parameter;
    in-process contract execution is reserved for plugin-author SDK and CI verification.
    """
    if verify_contract:
        _logger.debug(
            "Ignoring deprecated verify_contract=True during catalog install of %s; "
            "use nulz_studio_sdk.verify_plugin_contract() in plugin CI instead",
            entry.plugin_id,
        )
    verified = download_and_verify_plugin(
        entry,
        release=release,
        staging_root=staging_root,
        urlopen_fn=urlopen_fn,
        opener_factory=opener_factory,
        progress_cb=progress_cb,
        timeout=timeout,
        include_prereleases=include_prereleases,
        host_api_version=host_api_version,
        cancel_event=cancel_event,
        etag_cache=etag_cache,
    )
    tx = apply_verified_plugin(
        verified,
        target_root,
        overwrite=True,
        safety_check=safety_check,
        progress_cb=progress_cb,
    )
    return tx.commit()


def _resolve_entry_for_installed(
    plugin_id: str,
    catalog_by_id: Mapping[str, CatalogEntry],
    meta: PluginInstallMeta | None,
    manifest: PluginManifest | None,
) -> CatalogEntry | None:
    """Resolve update catalog entry while pinning installed ``meta.github_repo`` provenance."""
    entry = catalog_by_id.get(plugin_id)
    if meta is not None and meta.github_repo:
        if entry is not None and entry.github_repo:
            if entry.github_repo.lower() == meta.github_repo.lower():
                return entry
            _logger.warning(
                "Catalog entry for %s points to %s but installed metadata pins %s; "
                "keeping installed repository provenance",
                plugin_id,
                entry.github_repo,
                meta.github_repo,
            )
        return CatalogEntry(
            plugin_id=plugin_id,
            name=(
                manifest.name
                if manifest is not None
                else (entry.name if entry is not None else plugin_id)
            ),
            github_repo=meta.github_repo,
            asset_prefix=meta.asset_prefix,
            asset_suffix=meta.asset_suffix,
            api_version=meta.api_version,
        )
    if entry is not None and entry.github_repo:
        return entry
    return None


def _resolve_rolling_remote_sha256(  # noqa: PLR0913
    release: PluginReleaseInfo,
    *,
    releases_not_modified: bool,
    timeout: float,
    urlopen_fn: Callable[..., Any] | None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None,
    cancel_event: threading.Event | None,
    etag_cache: ReleaseETagCache | None,
) -> str:
    if release.api_sha256:
        return release.api_sha256
    if not release.checksums_url:
        return ""
    if releases_not_modified:
        if etag_cache is not None:
            cached_map = etag_cache.get_checksum_manifest(release.checksums_url)
            if cached_map is not None:
                return cached_map.get(release.asset_name, "").lower()
    elif etag_cache is not None:
        etag_cache.invalidate_checksum_manifest(release.checksums_url)
    try:
        cs_bytes = _fetch_bytes(
            release.checksums_url,
            max_bytes=MAX_CHECKSUM_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            urlopen_fn=urlopen_fn,
            opener_factory=opener_factory,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            validate_fn=lambda data: parse_sha256sums(data.decode("utf-8-sig")),
            repo=release.github_repo,
            label=release.checksums_name,
        )
        cs_map = parse_sha256sums(cs_bytes.decode("utf-8-sig"))
    except PluginCatalogCancelledError:
        raise
    except (PluginCatalogError, OSError, urllib.error.URLError, UnicodeDecodeError, ValueError):
        return ""
    if etag_cache is not None:
        etag_cache.put_checksum_manifest(release.checksums_url, cs_map)
    return cs_map.get(release.asset_name, "").lower()


def _is_rolling_same_version_update(  # noqa: PLR0913
    release: PluginReleaseInfo,
    meta: PluginInstallMeta,
    *,
    releases_not_modified: bool,
    timeout: float,
    urlopen_fn: Callable[..., Any] | None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None,
    cancel_event: threading.Event | None,
    etag_cache: ReleaseETagCache | None,
) -> tuple[bool, str]:
    if meta.release_tag and release.tag_name and meta.release_tag != release.tag_name:
        return True, release.api_sha256
    if not meta.sha256:
        return False, release.api_sha256
    remote_sha = _resolve_rolling_remote_sha256(
        release,
        releases_not_modified=releases_not_modified,
        timeout=timeout,
        urlopen_fn=urlopen_fn,
        opener_factory=opener_factory,
        cancel_event=cancel_event,
        etag_cache=etag_cache,
    )
    return (
        bool(remote_sha and not hmac.compare_digest(remote_sha, meta.sha256.lower())),
        remote_sha,
    )


def _plugin_release_in_range(  # noqa: PLR0913
    rel: PluginReleaseInfo,
    *,
    local_sv: SemVer,
    latest: PluginReleaseInfo,
    latest_ts: float,
    norm_tag: str,
    cur_ts: float,
) -> bool:
    sv = rel.semver
    rel_ts = _published_sort_key(rel.published_at)
    if sv > latest.semver or sv < local_sv:
        return False
    if sv == latest.semver and latest_ts > 0.0 and rel_ts > latest_ts:
        return False
    if sv > local_sv:
        return True
    if norm_tag and rel.tag_name == norm_tag:
        return False
    if cur_ts > 0.0:
        return rel_ts > cur_ts
    return rel.tag_name == latest.tag_name


def _collect_plugin_releases_between(
    releases: Sequence[PluginReleaseInfo],
    *,
    local_sv: SemVer,
    latest: PluginReleaseInfo,
    installed_tag: str,
) -> tuple[PluginReleaseInfo, ...]:
    norm_tag = installed_tag.strip()
    cur_ts = next(
        (
            _published_sort_key(rel.published_at)
            for rel in releases
            if norm_tag and rel.tag_name == norm_tag and rel.published_at
        ),
        0.0,
    )
    latest_ts = _published_sort_key(latest.published_at)
    between: list[PluginReleaseInfo] = []
    seen_tags: set[str] = set()
    for rel in releases:
        if not _plugin_release_in_range(
            rel,
            local_sv=local_sv,
            latest=latest,
            latest_ts=latest_ts,
            norm_tag=norm_tag,
            cur_ts=cur_ts,
        ):
            continue
        key = rel.tag_name or rel.version
        if key not in seen_tags:
            seen_tags.add(key)
            between.append(rel)
    return tuple(between)


def _check_single_plugin_update(  # noqa: PLR0913
    pid: str,
    installed_version: str,
    display_name: str,
    entry: CatalogEntry,
    meta: PluginInstallMeta | None,
    *,
    urlopen_fn: Callable[..., Any] | None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None,
    timeout: float,
    include_prereleases: bool,
    host_api_version: str,
    cancel_event: threading.Event | None,
    etag_cache: ReleaseETagCache | None,
    skipped_releases: Mapping[str, str] | None,
) -> PluginUpdateInfo:
    installed_tag = meta.release_tag if meta is not None else ""
    installed_sha = meta.sha256 if meta is not None else ""
    if not entry.has_compatible_api_version(host_api_version):
        return PluginUpdateInfo(
            plugin_id=pid,
            installed_version=installed_version,
            status="incompatible",
            github_repo=entry.github_repo,
            error=(
                f"Requires newer application (Plugin API {entry.min_api_version()}, "
                f"host supports {host_api_version})"
            ),
            installed_tag=installed_tag,
            installed_sha256=installed_sha,
            display_name=display_name,
        )
    try:
        local_sv = parse_semver(installed_version)
        effective_include_pre = bool(include_prereleases) or bool(local_sv.prerelease)
        releases, not_modified = resolve_plugin_releases(
            entry,
            urlopen_fn=urlopen_fn,
            opener_factory=opener_factory,
            timeout=timeout,
            include_prereleases=effective_include_pre,
            host_api_version=host_api_version,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            current_version=installed_version,
            current_tag=installed_tag,
        )
        release = releases[0]
        remote_sv = parse_semver(release.version)
        remote_sha = release.api_sha256
        is_update = remote_sv > local_sv
        if not is_update and remote_sv == local_sv and meta is not None:
            is_update, rolling_sha = _is_rolling_same_version_update(
                release,
                meta,
                releases_not_modified=not_modified,
                timeout=timeout,
                urlopen_fn=urlopen_fn,
                opener_factory=opener_factory,
                cancel_event=cancel_event,
                etag_cache=etag_cache,
            )
            if rolling_sha:
                remote_sha = rolling_sha
        status: UpdateStatus = "update_available" if is_update else "up_to_date"
        between: tuple[PluginReleaseInfo, ...] = ()
        changelog_md = ""
        skipped = False
        if is_update:
            between = _collect_plugin_releases_between(
                releases,
                local_sv=local_sv,
                latest=release,
                installed_tag=installed_tag,
            )
            changelog_md = build_combined_changelog(
                releases,
                current_version=installed_version,
                latest=release,
                current_tag=installed_tag,
                dedupe_by_tag=True,
            )
            skipped = is_plugin_release_skipped(
                pid,
                release.version,
                release.tag_name,
                skipped_releases,
                sha256=remote_sha,
            )
        return PluginUpdateInfo(
            plugin_id=pid,
            installed_version=installed_version,
            latest_version=release.version,
            status=status,
            release=release,
            github_repo=entry.github_repo,
            installed_tag=installed_tag,
            installed_sha256=installed_sha,
            remote_sha256=remote_sha,
            releases_between=between,
            changelog_markdown=changelog_md,
            skipped=skipped,
            display_name=display_name,
        )
    except PluginCatalogCancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        return PluginUpdateInfo(
            plugin_id=pid,
            installed_version=installed_version,
            status="error",
            github_repo=entry.github_repo,
            error=str(exc),
            installed_tag=installed_tag,
            installed_sha256=installed_sha,
            display_name=display_name,
        )


def has_installed_external_plugins(plugins_root: Path | str | None) -> bool:
    """Return True when ``plugins_root`` contains at least one candidate external plugin."""
    if plugins_root is None:
        return False
    root = Path(plugins_root)
    if not root.is_dir():
        return False
    try:
        for item in root.iterdir():
            if item.name.startswith((".", "_")) or item.is_symlink():
                continue
            if item.is_dir() and (
                (item / "plugin.toml").is_file() or (item / INSTALL_META_FILENAME).is_file()
            ):
                return True
            if item.is_file() and item.suffix.lower() == ".zip":
                return True
    except OSError:
        return False
    return False


def check_plugin_updates(  # noqa: PLR0913
    plugins_root: Path | str,
    catalog: Sequence[CatalogEntry],
    *,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    timeout: float = DEFAULT_RELEASE_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
    skipped_releases: Mapping[str, str] | None = None,
) -> list[PluginUpdateInfo]:
    """Check installed external plugins under ``plugins_root`` for GitHub Release updates."""
    root = Path(plugins_root)
    if not root.is_dir():
        return []
    catalog_by_id = {entry.plugin_id: entry for entry in catalog}
    results: list[PluginUpdateInfo] = []
    seen_ids: set[str] = set()

    for item in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if cancel_event is not None and cancel_event.is_set():
            raise PluginCatalogCancelledError("Plugin update check cancelled")
        if item.name.startswith((".", "_")) or item.is_symlink():
            continue
        if not (item.is_dir() or (item.is_file() and item.suffix.lower() == ".zip")):
            continue
        try:
            manifest, _ = inspect_plugin_package(item)
        except Exception:  # noqa: BLE001
            _logger.debug("Skipping invalid plugin package %s during update check", item)
            continue
        pid = manifest.plugin_id
        if pid in seen_ids:
            continue
        meta = read_install_meta(item) if item.is_dir() else None
        entry = _resolve_entry_for_installed(pid, catalog_by_id, meta, manifest)
        if entry is None:
            continue
        seen_ids.add(pid)
        results.append(
            _check_single_plugin_update(
                pid,
                manifest.version,
                manifest.name or entry.name or pid,
                entry,
                meta,
                urlopen_fn=urlopen_fn,
                opener_factory=opener_factory,
                timeout=timeout,
                include_prereleases=include_prereleases,
                host_api_version=host_api_version,
                cancel_event=cancel_event,
                etag_cache=etag_cache,
                skipped_releases=skipped_releases,
            )
        )
    return results


def resolve_installed_plugin_entry(
    plugin_id: str,
    plugins_root: Path | str,
    catalog: Sequence[CatalogEntry],
) -> tuple[CatalogEntry, bool]:
    """Resolve catalog entry (with repo provenance pinning) and local prerelease flag."""
    pid = validate_plugin_id(plugin_id)
    root = Path(plugins_root).resolve()
    dir_path = root / pid
    zip_path = root / f"{pid}.zip"
    if dir_path.is_dir() and not dir_path.is_symlink():
        installed_path = dir_path
    elif zip_path.is_file() and not zip_path.is_symlink():
        installed_path = zip_path
    else:
        raise PluginCatalogError(f"plugin {pid!r} is not installed under {root}")

    try:
        manifest, _ = inspect_plugin_package(installed_path)
    except Exception:  # noqa: BLE001
        manifest = None
    meta = read_install_meta(installed_path) if installed_path.is_dir() else None
    catalog_by_id = {entry.plugin_id: entry for entry in catalog}
    entry = _resolve_entry_for_installed(pid, catalog_by_id, meta, manifest)
    if entry is None:
        raise PluginCatalogError(
            f"no catalog entry or GitHub repository metadata found for plugin {pid!r}"
        )

    local_prerelease = False
    if manifest is not None:
        try:
            local_prerelease = bool(parse_semver(manifest.version).prerelease)
        except ValueError:
            local_prerelease = False
    return entry, local_prerelease


def update_installed_plugin(  # noqa: PLR0913
    plugin_id: str,
    plugins_root: Path | str,
    catalog: Sequence[CatalogEntry],
    *,
    release: PluginReleaseInfo | None = None,
    safety_check: Callable[[], Sequence[str] | str | bool | None] | None = None,
    verify_contract: bool = False,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
    staging_root: Path | None = None,
) -> PluginInstallResult:
    """Safely upgrade an already-installed external plugin reusing resolved release metadata."""
    pid = validate_plugin_id(plugin_id)
    _enforce_safety_check(pid, safety_check)
    root = Path(plugins_root).resolve()
    entry, local_prerelease = resolve_installed_plugin_entry(pid, root, catalog)

    return install_from_catalog(
        entry,
        root,
        release=release,
        safety_check=safety_check,
        verify_contract=verify_contract,
        urlopen_fn=urlopen_fn,
        opener_factory=opener_factory,
        progress_cb=progress_cb,
        timeout=timeout,
        include_prereleases=bool(include_prereleases) or local_prerelease,
        host_api_version=host_api_version,
        cancel_event=cancel_event,
        etag_cache=etag_cache,
        staging_root=staging_root,
    )


__all__ = [
    "ALLOWED_API_HOSTS",
    "ALLOWED_DOWNLOAD_HOSTS",
    "CATALOG_SCHEMA_VERSION",
    "CHECKSUM_FILENAMES",
    "DEFAULT_CATALOG_TIMEOUT",
    "DEFAULT_DOWNLOAD_TIMEOUT",
    "DEFAULT_RELEASE_TIMEOUT",
    "DOWNLOAD_CHUNK_BYTES",
    "INSTALL_META_FILENAME",
    "MAX_API_RESPONSE_BYTES",
    "MAX_CHECKSUM_BYTES",
    "MAX_PLUGIN_ARCHIVE_BYTES",
    "MAX_REDIRECTS",
    "CatalogEntry",
    "PluginApplyTransaction",
    "PluginCatalogCancelledError",
    "PluginCatalogError",
    "PluginInstallMeta",
    "PluginInstallResult",
    "PluginPackageSourceKind",
    "PluginReleaseIdentity",
    "PluginReleaseInfo",
    "PluginUpdateInfo",
    "ReleaseApiVersionRule",
    "ReleaseETagCache",
    "SemVer",
    "UpdateStatus",
    "VerifiedPluginPackage",
    "_SafeHttpsRedirectHandler",
    "_build_https_opener",
    "_create_ssl_context",
    "_download_to_file",
    "_extract_release_semver",
    "_fetch_bytes",
    "_invoke_urlopen",
    "_parse_catalog_payload",
    "_safe_asset_name",
    "_validate_github_repo",
    "_validate_https_url",
    "apply_verified_plugin",
    "check_plugin_updates",
    "compute_file_sha256",
    "default_catalog_cache_path",
    "download_and_verify_plugin",
    "fetch_remote_catalog",
    "has_installed_external_plugins",
    "install_from_catalog",
    "is_plugin_release_skipped",
    "load_bundled_catalog",
    "load_cached_catalog",
    "parse_semver",
    "parse_sha256sums",
    "plugin_skip_key",
    "plugin_staging_path",
    "prepare_local_plugin_package",
    "read_install_meta",
    "recover_interrupted_plugin_swaps",
    "refresh_catalog_from_github_releases",
    "refresh_remote_catalog_cache",
    "resolve_expected_sha256",
    "resolve_installed_plugin_entry",
    "resolve_latest_release",
    "resolve_plugin_releases",
    "save_catalog_cache",
    "update_installed_plugin",
    "validate_apply_preconditions",
    "verify_file_sha256",
    "write_install_meta",
]
