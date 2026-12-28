"""Remote plugin catalog fetch, version-gated disk cache, and bundled catalog merging."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import urllib.error
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz import GITHUB_REPO, PLUGIN_CATALOG_ASSET_NAME, __version__
from nulz._github_downloads import ensure_private_dir
from nulz._updater_checksums import default_staging_root
from nulz._updater_types import DEFAULT_RELEASES_PER_PAGE, _published_sort_key
from nulz.plugins.api import PLUGIN_API_VERSION
from nulz.plugins.catalog_models import (
    CatalogEntry,
    _parse_catalog_payload,
    load_bundled_catalog,
)
from nulz.plugins.catalog_net import (
    ALLOWED_DOWNLOAD_HOSTS,
    CATALOG_SCHEMA_VERSION,
    CATALOG_TRANSPORT_ERRORS,
    CATALOG_USER_AGENT,
    CHECKSUM_FILENAMES,
    DEFAULT_CATALOG_TIMEOUT,
    MAX_API_RESPONSE_BYTES,
    MAX_CHECKSUM_BYTES,
    PluginCatalogCancelledError,
    PluginCatalogError,
    ReleaseETagCache,
    SemVer,
    _fetch_bytes,
    _validate_github_repo,
    _validate_https_url,
    fetch_paginated_releases_json,
    parse_api_digest,
    parse_semver,
    parse_sha256sums,
    resolve_expected_sha256,
)

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Sequence

_CATALOG_CACHE_FILENAME = "plugin-catalog-cache.json"
_CATALOG_RELEASE_MAX_PAGES = 2


@dataclass(frozen=True)
class _CachedCatalogDocument:
    entries: tuple[CatalogEntry, ...]
    source_version: str = ""
    source_tag: str = ""
    source_sha256: str = ""


@dataclass(frozen=True)
class _CatalogReleaseCandidate:
    semver: SemVer
    tag_name: str
    download_url: str
    api_sha256: str
    published_key: float
    checksums_url: str = ""
    checksums_name: str = ""


def _merge_catalog_entries(
    bundled: Sequence[CatalogEntry],
    remote: Sequence[CatalogEntry],
    *,
    host_api_version: str | None = None,
) -> tuple[CatalogEntry, ...]:
    merged: dict[str, CatalogEntry] = {entry.plugin_id: entry for entry in bundled}
    order = [entry.plugin_id for entry in bundled]
    for entry in remote:
        existing = merged.get(entry.plugin_id)
        if (
            host_api_version is not None
            and existing is not None
            and existing.has_compatible_api_version(host_api_version)
            and not entry.has_compatible_api_version(host_api_version)
        ):
            continue
        if entry.plugin_id not in merged:
            order.append(entry.plugin_id)
        merged[entry.plugin_id] = entry
    return tuple(merged[pid] for pid in order)


def _resolve_app_semver(current_app_version: str | None) -> SemVer | None:
    raw = __version__ if current_app_version is None else current_app_version
    try:
        sv = parse_semver(raw)
    except ValueError:
        return None
    if (sv.major, sv.minor, sv.patch) == (0, 0, 0):
        return None
    return sv


def _is_source_version_fresh(
    source_version: str,
    *,
    current_app_version: str | None = None,
    include_prereleases: bool = False,
) -> bool:
    """Return True when ``source_version`` is allowed to overlay the bundled catalog."""
    app_sv = _resolve_app_semver(current_app_version)
    effective_pre = bool(include_prereleases) or (app_sv is not None and app_sv.is_prerelease)
    cleaned = source_version.strip()
    if not cleaned:
        return app_sv is None
    try:
        src_sv = parse_semver(cleaned)
    except ValueError:
        return False
    if src_sv.is_prerelease and not effective_pre:
        return False
    return app_sv is None or src_sv >= app_sv


def _parse_and_validate_catalog_bytes(
    payload: bytes,
    *,
    expected_sha256: str = "",
) -> tuple[CatalogEntry, ...]:
    if expected_sha256:
        actual = hashlib.sha256(payload).hexdigest().lower()
        if not hmac.compare_digest(actual, expected_sha256.lower()):
            raise PluginCatalogError("remote plugin catalog SHA-256 disagrees with release digest")
    try:
        raw_obj: object = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PluginCatalogError("remote plugin catalog is not valid UTF-8 JSON") from exc
    return _parse_catalog_payload(raw_obj)


def _read_cached_catalog_document(cache_path: Path | None) -> _CachedCatalogDocument | None:
    target = default_catalog_cache_path() if cache_path is None else Path(cache_path)
    if target.is_symlink() or not target.is_file():
        return None
    try:
        if target.stat().st_size > MAX_API_RESPONSE_BYTES:
            return None
        raw = json.loads(target.read_text(encoding="utf-8"))
        cached_entries = _parse_catalog_payload(raw)
    except (OSError, UnicodeDecodeError, ValueError, PluginCatalogError):
        return None
    source_version = (
        raw.get("source_version", "").strip()
        if isinstance(raw, dict) and isinstance(raw.get("source_version"), str)
        else ""
    )
    source_tag = (
        raw.get("source_tag", "").strip()
        if isinstance(raw, dict) and isinstance(raw.get("source_tag"), str)
        else ""
    )
    source_sha256 = (
        raw.get("source_sha256", "").strip().lower()
        if isinstance(raw, dict) and isinstance(raw.get("source_sha256"), str)
        else ""
    )
    return _CachedCatalogDocument(
        entries=cached_entries,
        source_version=source_version,
        source_tag=source_tag,
        source_sha256=source_sha256,
    )


def default_catalog_cache_path() -> Path:
    """Return the per-user local disk cache path for the remote plugin catalog."""
    return default_staging_root() / _CATALOG_CACHE_FILENAME


def load_cached_catalog(
    cache_path: Path | None = None,
    *,
    current_app_version: str | None = None,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
) -> tuple[CatalogEntry, ...]:
    """Load bundled catalog merged with any fresh local disk cache (strictly local, non-blocking).

    Falls back fail-closed to the bundled catalog if the cache is absent, symlinked, corrupt,
    older than ``current_app_version``, or from a prerelease when ``include_prereleases`` is False.
    """
    bundled = load_bundled_catalog()
    doc = _read_cached_catalog_document(cache_path)
    if doc is None:
        return bundled
    if not _is_source_version_fresh(
        doc.source_version,
        current_app_version=current_app_version,
        include_prereleases=include_prereleases,
    ):
        return bundled
    return _merge_catalog_entries(bundled, doc.entries, host_api_version=host_api_version)


def save_catalog_cache(
    entries: Sequence[CatalogEntry],
    cache_path: Path | None = None,
    *,
    source_version: str = "",
    source_tag: str = "",
    source_sha256: str = "",
) -> Path:
    """Atomically persist validated catalog entries and source release version to disk."""
    target = default_catalog_cache_path() if cache_path is None else Path(cache_path)
    ensure_private_dir(target.parent, error_cls=PluginCatalogError)
    if target.is_symlink():
        target.unlink(missing_ok=True)
    document: dict[str, Any] = {
        "schema_version": CATALOG_SCHEMA_VERSION,
        "plugins": [entry.to_dict() for entry in entries],
    }
    if source_version.strip():
        document["source_version"] = source_version.strip()
    if source_tag.strip():
        document["source_tag"] = source_tag.strip()
    if source_sha256.strip():
        document["source_sha256"] = source_sha256.strip().lower()
    payload = json.dumps(document, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".catalog_cache_", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        tmp_path.replace(target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def _find_catalog_assets(
    assets: object,
    asset_name: str,
) -> tuple[tuple[str, str] | None, tuple[str, str] | None]:
    if not isinstance(assets, list):
        return None, None
    catalog_asset: tuple[str, str] | None = None
    checksum_asset: tuple[str, str] | None = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        raw_url = asset.get("browser_download_url")
        if not name or not isinstance(raw_url, str) or not raw_url.strip():
            continue
        lower_name = name.lower()
        if lower_name in CHECKSUM_FILENAMES:
            try:
                cs_url = _validate_https_url(
                    raw_url,
                    allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
                    label=f"remote catalog checksums URL ({name})",
                )
            except PluginCatalogError:
                continue
            if checksum_asset is None or lower_name == "sha256sums.txt":
                checksum_asset = (name, cs_url)
            continue
        if catalog_asset is not None or name != asset_name:
            continue
        try:
            dl_url = _validate_https_url(
                raw_url,
                allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
                label="remote catalog asset URL",
            )
        except PluginCatalogError:
            continue
        api_digest = parse_api_digest(asset.get("digest"))
        api_sha256 = api_digest.split(":", 1)[1].lower() if api_digest else ""
        catalog_asset = (dl_url, api_sha256)
    return catalog_asset, checksum_asset


def _extract_catalog_release_candidate(
    item: object,
    *,
    asset_name: str,
    include_prereleases: bool,
) -> _CatalogReleaseCandidate | None:
    if not isinstance(item, dict) or bool(item.get("draft")):
        return None
    raw_tag = item.get("tag_name")
    if not isinstance(raw_tag, str) or not raw_tag.strip():
        return None
    tag_name = raw_tag.strip()
    try:
        sv = parse_semver(tag_name)
    except ValueError:
        return None
    if not include_prereleases and (bool(item.get("prerelease")) or sv.is_prerelease):
        return None
    asset_match, checksum_match = _find_catalog_assets(item.get("assets"), asset_name)
    if asset_match is None:
        return None
    dl_url, api_sha256 = asset_match
    cs_name, cs_url = checksum_match if checksum_match is not None else ("", "")
    published_raw = str(item.get("published_at") or item.get("created_at") or "")
    return _CatalogReleaseCandidate(
        semver=sv,
        tag_name=tag_name,
        download_url=dl_url,
        api_sha256=api_sha256,
        published_key=_published_sort_key(published_raw),
        checksums_url=cs_url,
        checksums_name=cs_name,
    )


def _select_catalog_release(
    raw_items: Sequence[object],
    *,
    asset_name: str,
    include_prereleases: bool,
) -> _CatalogReleaseCandidate | None:
    best: _CatalogReleaseCandidate | None = None
    for item in raw_items:
        cand = _extract_catalog_release_candidate(
            item,
            asset_name=asset_name,
            include_prereleases=include_prereleases,
        )
        if cand is None:
            continue
        if best is None or (cand.semver, cand.published_key) > (best.semver, best.published_key):
            best = cand
    return best


def fetch_remote_catalog(  # noqa: PLR0913
    url: str,
    *,
    timeout: float = DEFAULT_CATALOG_TIMEOUT,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
    host_api_version: str = PLUGIN_API_VERSION,
) -> tuple[CatalogEntry, ...]:
    """Fetch a remote catalog JSON over HTTPS and merge cleanly with the bundled catalog.

    Rejects non-HTTPS or untrusted host URLs with ``PluginCatalogError`` (fail-closed).
    Falls back cleanly to the bundled catalog when offline or when remote parsing fails.
    """
    bundled = load_bundled_catalog()
    validated = _validate_https_url(
        url, allowed_hosts=ALLOWED_DOWNLOAD_HOSTS, label="remote catalog URL"
    )
    try:
        payload = _fetch_bytes(
            validated,
            max_bytes=MAX_API_RESPONSE_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            headers={"Accept": "application/json"},
            urlopen_fn=urlopen_fn,
            opener_factory=opener_factory,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            validate_fn=_parse_and_validate_catalog_bytes,
            label="remote catalog",
        )
        remote_entries = _parse_and_validate_catalog_bytes(payload)
    except PluginCatalogCancelledError:
        raise
    except (
        OSError,
        urllib.error.URLError,
        TimeoutError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        PluginCatalogError,
    ):
        return bundled

    return _merge_catalog_entries(bundled, remote_entries, host_api_version=host_api_version)


def refresh_remote_catalog_cache(  # noqa: PLR0913
    url: str,
    *,
    cache_path: Path | None = None,
    timeout: float = DEFAULT_CATALOG_TIMEOUT,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
    current_app_version: str | None = None,
    source_version: str = "",
    host_api_version: str = PLUGIN_API_VERSION,
) -> tuple[CatalogEntry, ...]:
    """Refresh catalog from an explicit HTTPS URL, persist version-gated cache, or fall back."""
    bundled = load_bundled_catalog()
    validated = _validate_https_url(
        url, allowed_hosts=ALLOWED_DOWNLOAD_HOSTS, label="remote catalog URL"
    )
    if source_version.strip() and not _is_source_version_fresh(
        source_version,
        current_app_version=current_app_version,
    ):
        return load_cached_catalog(
            cache_path,
            current_app_version=current_app_version,
            host_api_version=host_api_version,
        )
    try:
        payload = _fetch_bytes(
            validated,
            max_bytes=MAX_API_RESPONSE_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            headers={"Accept": "application/json"},
            urlopen_fn=urlopen_fn,
            opener_factory=opener_factory,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            validate_fn=_parse_and_validate_catalog_bytes,
            label="remote catalog",
        )
        remote_entries = _parse_and_validate_catalog_bytes(payload)
    except PluginCatalogCancelledError:
        raise
    except (
        OSError,
        urllib.error.URLError,
        TimeoutError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        PluginCatalogError,
    ):
        return load_cached_catalog(
            cache_path,
            current_app_version=current_app_version,
            host_api_version=host_api_version,
        )

    app_sv = _resolve_app_semver(current_app_version)
    stamped_version = source_version.strip() or (app_sv.canonical if app_sv is not None else "")
    merged = _merge_catalog_entries(bundled, remote_entries, host_api_version=host_api_version)
    with suppress(OSError, PluginCatalogError):
        save_catalog_cache(
            remote_entries,
            cache_path=cache_path,
            source_version=stamped_version,
            source_sha256=hashlib.sha256(payload).hexdigest().lower(),
        )
    return merged


def _resolve_catalog_expected_sha256(  # noqa: PLR0913
    candidate: _CatalogReleaseCandidate,
    *,
    asset_name: str,
    repo: str,
    not_modified: bool,
    timeout: float,
    urlopen_fn: Callable[..., Any] | None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None,
    cancel_event: threading.Event | None,
    etag_cache: ReleaseETagCache | None,
) -> str:
    if candidate.checksums_url:
        if not not_modified and etag_cache is not None:
            etag_cache.invalidate_checksum_manifest(candidate.checksums_url)
        cs_bytes = _fetch_bytes(
            candidate.checksums_url,
            max_bytes=MAX_CHECKSUM_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            urlopen_fn=urlopen_fn,
            opener_factory=opener_factory,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            validate_fn=lambda data: parse_sha256sums(data.decode("utf-8-sig")),
            repo=repo,
            label=candidate.checksums_name or "SHA256SUMS.txt",
        )
        api_digest = f"sha256:{candidate.api_sha256}" if candidate.api_sha256 else ""
        return resolve_expected_sha256(
            cs_bytes.decode("utf-8-sig"),
            asset_name,
            api_digest=api_digest,
        )
    if candidate.api_sha256:
        return candidate.api_sha256
    raise PluginCatalogError(
        f"release {candidate.tag_name} has neither checksum manifest nor digest for {asset_name}"
    )


def _cached_doc_matches_candidate(
    doc: _CachedCatalogDocument | None,
    candidate: _CatalogReleaseCandidate,
    *,
    not_modified: bool,
    current_app_version: str | None,
    include_prereleases: bool,
) -> bool:
    if doc is None or not doc.source_sha256 or doc.source_tag != candidate.tag_name:
        return False
    if not _is_source_version_fresh(
        doc.source_version,
        current_app_version=current_app_version,
        include_prereleases=include_prereleases,
    ):
        return False
    digest_matches = bool(candidate.api_sha256) and hmac.compare_digest(
        doc.source_sha256, candidate.api_sha256
    )
    not_modified_hit = not_modified and (not candidate.api_sha256 or digest_matches)
    return not_modified_hit or digest_matches


def refresh_catalog_from_github_releases(  # noqa: PLR0913
    repo: str = GITHUB_REPO,
    *,
    asset_name: str = PLUGIN_CATALOG_ASSET_NAME,
    include_prereleases: bool = False,
    cache_path: Path | None = None,
    timeout: float = DEFAULT_CATALOG_TIMEOUT,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
    current_app_version: str | None = None,
    host_api_version: str = PLUGIN_API_VERSION,
) -> tuple[CatalogEntry, ...]:
    """Resolve and refresh ``plugin-catalog.json`` via channel-aware GitHub Releases API.

    Uses ``api.github.com`` with ``If-None-Match`` / HTTP ``304`` (avoiding cross-host
    redirect ETag stripping), verifies SHA-256 against ``SHA256SUMS.txt`` and/or GitHub
    ``asset.digest`` (fail-closed if neither is present), and applies the remote catalog
    only when the release tag version is ``>= current_app_version`` for the active channel.
    """
    validated_repo = _validate_github_repo(repo)
    bundled = load_bundled_catalog()
    app_sv = _resolve_app_semver(current_app_version)
    effective_pre = bool(include_prereleases) or (app_sv is not None and app_sv.is_prerelease)

    def _fallback() -> tuple[CatalogEntry, ...]:
        return load_cached_catalog(
            cache_path,
            current_app_version=current_app_version,
            include_prereleases=effective_pre,
            host_api_version=host_api_version,
        )

    try:
        raw_items, not_modified = fetch_paginated_releases_json(
            validated_repo,
            per_page=DEFAULT_RELEASES_PER_PAGE,
            max_pages=_CATALOG_RELEASE_MAX_PAGES,
            user_agent=CATALOG_USER_AGENT,
            timeout=timeout,
            opener_factory=opener_factory,
            urlopen_fn=urlopen_fn,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            stop_predicate=lambda items, _next: (
                _select_catalog_release(
                    items,
                    asset_name=asset_name,
                    include_prereleases=effective_pre,
                )
                is not None
            ),
            errors=CATALOG_TRANSPORT_ERRORS,
        )
    except PluginCatalogCancelledError:
        raise
    except (OSError, urllib.error.URLError, TimeoutError, ValueError, PluginCatalogError):
        return _fallback()

    candidate = _select_catalog_release(
        raw_items,
        asset_name=asset_name,
        include_prereleases=effective_pre,
    )
    if (
        candidate is None
        or (not candidate.checksums_url and not candidate.api_sha256)
        or not _is_source_version_fresh(
            candidate.semver.canonical,
            current_app_version=current_app_version,
            include_prereleases=effective_pre,
        )
    ):
        return _fallback()

    doc = _read_cached_catalog_document(cache_path)
    if doc is not None and _cached_doc_matches_candidate(
        doc,
        candidate,
        not_modified=not_modified,
        current_app_version=current_app_version,
        include_prereleases=effective_pre,
    ):
        return _merge_catalog_entries(bundled, doc.entries, host_api_version=host_api_version)

    try:
        expected_sha256 = _resolve_catalog_expected_sha256(
            candidate,
            asset_name=asset_name,
            repo=validated_repo,
            not_modified=not_modified,
            timeout=timeout,
            urlopen_fn=urlopen_fn,
            opener_factory=opener_factory,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
        )
        if (
            doc is not None
            and doc.source_tag == candidate.tag_name
            and doc.source_sha256
            and _is_source_version_fresh(
                doc.source_version,
                current_app_version=current_app_version,
                include_prereleases=effective_pre,
            )
            and hmac.compare_digest(doc.source_sha256, expected_sha256)
        ):
            return _merge_catalog_entries(bundled, doc.entries, host_api_version=host_api_version)
        payload = _fetch_bytes(
            candidate.download_url,
            max_bytes=MAX_API_RESPONSE_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            headers={"Accept": "application/json"},
            urlopen_fn=urlopen_fn,
            opener_factory=opener_factory,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            validate_fn=lambda data: _parse_and_validate_catalog_bytes(
                data,
                expected_sha256=expected_sha256,
            ),
            repo=validated_repo,
            label=asset_name,
        )
        remote_entries = _parse_and_validate_catalog_bytes(
            payload,
            expected_sha256=expected_sha256,
        )
    except PluginCatalogCancelledError:
        raise
    except (
        OSError,
        urllib.error.URLError,
        TimeoutError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        PluginCatalogError,
    ):
        return _fallback()

    actual_sha = hashlib.sha256(payload).hexdigest().lower()
    merged = _merge_catalog_entries(bundled, remote_entries, host_api_version=host_api_version)
    with suppress(OSError, PluginCatalogError):
        save_catalog_cache(
            remote_entries,
            cache_path=cache_path,
            source_version=candidate.semver.canonical,
            source_tag=candidate.tag_name,
            source_sha256=actual_sha,
        )
    return merged


__all__ = [
    "default_catalog_cache_path",
    "fetch_remote_catalog",
    "load_cached_catalog",
    "refresh_catalog_from_github_releases",
    "refresh_remote_catalog_cache",
    "save_catalog_cache",
]
