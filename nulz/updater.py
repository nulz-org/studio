"""Toolkit-free GitHub Releases auto-update checker, SHA-256 verifier, and installer hand-off.

Uses only the Python standard library (``urllib.request``, ``ssl``, ``hashlib``,
``zipfile``, ``plistlib``, ``subprocess``) so it can be imported and tested without
PySide6 and bundled cleanly into PyInstaller Windows/macOS builds.

Security and safety invariants:
- HTTPS-only requests restricted to official GitHub API and release-asset hosts.
- Mandatory SHA-256 verification against the published ``SHA256SUMS(.txt)``
  manifest before any installer or archive is unpacked or executed (fail-closed).
- Re-verification of the downloaded file's SHA-256 immediately before launch to
  prevent TOCTOU tampering on disk.
- Explicit safety gate blocking installer launch while telemetry recording,
  ECU flashing, armed live tuning, or a live CAN/protocol/sensor session is active.
- Background update checks are strictly suppressed during ``--smoke-test``,
  offscreen/headless runs, and active recording/flashing/live sessions.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import nulz
from nulz import (
    BUNDLE_IDENTIFIER,
    GITHUB_REPO,
    PRODUCT_NAME,
    PRODUCT_SLUG,
)
from nulz import logfile as dashboard_log
from nulz._github_releases import (
    ReleaseETagCache,
    download_verified_file,
    fetch_bytes_conditional,
    fetch_paginated_releases_json,
    open_https_request,
    read_bounded,
)
from nulz._updater_changelog import (
    build_combined_changelog,
    extract_changelog_markdown,
)
from nulz._updater_checksums import (
    _ensure_private_dir,
    compute_file_sha256,
    default_staging_root,
    parse_sha256sums,
    resolve_expected_sha256,
    verify_file_sha256,
)
from nulz._updater_http import (
    UPDATER_TRANSPORT_ERRORS,
    _build_https_opener,
    _create_ssl_context,
    _extract_next_link,
    _http_error_detail,
    _SafeHttpsRedirectHandler,
    _stream_response_to_handle,
)
from nulz._updater_install import (
    LaunchInstallResult,
    PreparedUpdate,
    _path_is_within,
    execute_prepared_update,
    find_stale_update_cache_dirs,
    launch_verified_update,
    plan_windows_installer_command,
    prepare_verified_update,
    prune_stale_update_cache,
    render_macos_replace_script,
    should_prune_update_cache,
    stage_macos_zip_update,
)
from nulz._updater_macos_archive import (
    _norm_zip_parts,
    _norm_zip_segment,
    _resolve_virtual_path,
    _rmtree_force,
    _validate_extracted_tree,
    validate_macos_zip_archive,
    validate_staged_macos_app,
)
from nulz._updater_types import (
    ALLOWED_API_HOSTS,
    ALLOWED_ASSET_HOSTS,
    ALLOWED_WEB_HOSTS,
    CHECKSUM_FILENAMES,
    DEFAULT_API_TIMEOUT,
    DEFAULT_DOWNLOAD_TIMEOUT,
    DEFAULT_MACOS_BUNDLE_ID,
    DEFAULT_RELEASES_PER_PAGE,
    DEFAULT_UPDATE_CHANNEL,
    DOWNLOAD_CHUNK_BYTES,
    HEADLESS_QPA_PLATFORMS,
    MAX_API_RESPONSE_BYTES,
    MAX_DOWNLOAD_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_REDIRECTS,
    MAX_RELEASE_PAGES,
    MAX_SYMLINK_DEPTH,
    MAX_SYMLINK_TARGET_BYTES,
    MAX_ZIP_ENTRIES,
    MAX_ZIP_UNCOMPRESSED_BYTES,
    UPDATE_CHANNELS,
    ChecksumError,
    InstallSafetyState,
    NetworkUpdateError,
    PlatformTarget,
    ReleaseAsset,
    ReleaseInfo,
    SemVer,
    UnsafeInstallError,
    UpdateCancelledError,
    UpdateCheckResult,
    UpdateError,
    VerifiedDownload,
    _published_sort_key,
    _safe_asset_filename,
    check_install_safety,
    check_plugin_install_safety,
    current_macos_app_bundle,
    current_windows_install_dir,
    detect_platform_target,
    extract_release_version,
    find_checksums_asset,
    is_allowed_api_host,
    is_allowed_download_host,
    is_allowed_web_host,
    is_newer_version,
    is_packaged_app,
    match_platform_asset,
    parse_releases,
    parse_semver,
    resolve_update_repo,
    should_run_background_check,
    validate_github_repo,
    validate_https_url,
    versions_equal,
)

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable

LOG = dashboard_log.logger()

__all__ = [
    "ALLOWED_API_HOSTS",
    "ALLOWED_ASSET_HOSTS",
    "ALLOWED_WEB_HOSTS",
    "BUNDLE_IDENTIFIER",
    "CHECKSUM_FILENAMES",
    "DEFAULT_API_TIMEOUT",
    "DEFAULT_DOWNLOAD_TIMEOUT",
    "DEFAULT_MACOS_BUNDLE_ID",
    "DEFAULT_RELEASES_PER_PAGE",
    "DEFAULT_UPDATE_CHANNEL",
    "DOWNLOAD_CHUNK_BYTES",
    "GITHUB_REPO",
    "HEADLESS_QPA_PLATFORMS",
    "LOG",
    "MAX_API_RESPONSE_BYTES",
    "MAX_DOWNLOAD_BYTES",
    "MAX_MANIFEST_BYTES",
    "MAX_REDIRECTS",
    "MAX_RELEASE_PAGES",
    "MAX_SYMLINK_DEPTH",
    "MAX_SYMLINK_TARGET_BYTES",
    "MAX_ZIP_ENTRIES",
    "MAX_ZIP_UNCOMPRESSED_BYTES",
    "PRODUCT_NAME",
    "PRODUCT_SLUG",
    "UPDATE_CHANNELS",
    "ChecksumError",
    "InstallSafetyState",
    "LaunchInstallResult",
    "NetworkUpdateError",
    "PlatformTarget",
    "PreparedUpdate",
    "ReleaseAsset",
    "ReleaseETagCache",
    "ReleaseInfo",
    "SemVer",
    "UnsafeInstallError",
    "UpdateCancelledError",
    "UpdateCheckResult",
    "UpdateClient",
    "UpdateError",
    "VerifiedDownload",
    "_SafeHttpsRedirectHandler",
    "_build_https_opener",
    "_create_ssl_context",
    "_ensure_private_dir",
    "_extract_next_link",
    "_http_error_detail",
    "_norm_zip_parts",
    "_norm_zip_segment",
    "_path_is_within",
    "_published_sort_key",
    "_resolve_virtual_path",
    "_rmtree_force",
    "_safe_asset_filename",
    "_stream_response_to_handle",
    "_validate_extracted_tree",
    "build_combined_changelog",
    "check_install_safety",
    "check_plugin_install_safety",
    "compute_file_sha256",
    "current_macos_app_bundle",
    "current_windows_install_dir",
    "default_staging_root",
    "detect_platform_target",
    "execute_prepared_update",
    "extract_changelog_markdown",
    "extract_release_version",
    "find_checksums_asset",
    "find_stale_update_cache_dirs",
    "is_allowed_api_host",
    "is_allowed_download_host",
    "is_allowed_web_host",
    "is_newer_version",
    "is_packaged_app",
    "launch_verified_update",
    "match_platform_asset",
    "os",
    "parse_releases",
    "parse_semver",
    "parse_sha256sums",
    "plan_windows_installer_command",
    "prepare_verified_update",
    "prune_stale_update_cache",
    "render_macos_replace_script",
    "resolve_expected_sha256",
    "resolve_update_repo",
    "should_prune_update_cache",
    "should_run_background_check",
    "stage_macos_zip_update",
    "subprocess",
    "validate_github_repo",
    "validate_https_url",
    "validate_macos_zip_archive",
    "validate_staged_macos_app",
    "verify_file_sha256",
    "versions_equal",
]


def _prepare_download_destination(
    release: ReleaseInfo,
    filename: str,
    staging_root: Path | None,
) -> Path:
    raw_root = default_staging_root() if staging_root is None else Path(staging_root)
    if raw_root.is_symlink():
        raise UpdateError(f"refusing to use symlinked staging root: {raw_root}")
    root = raw_root.resolve()
    _ensure_private_dir(root)
    dest_dir = root / f"v{release.version}"
    _ensure_private_dir(dest_dir)
    final_path = dest_dir / filename
    if final_path.is_symlink():
        try:
            final_path.unlink()
        except OSError as exc:
            raise UpdateError(
                f"refusing to overwrite symlinked artifact {final_path}: {exc}"
            ) from exc
    elif final_path.is_dir():
        raise UpdateError(
            f"cannot write update artifact because a directory exists at {final_path}"
        )
    return final_path


class UpdateClient:
    """Stateless GitHub Releases client for discovery, download, and SHA-256 verification."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        repo: str | None = None,
        current_version: str | None = None,
        product_slug: str = PRODUCT_SLUG,
        platform_target: PlatformTarget | None = None,
        is_packaged: bool | None = None,
        api_timeout: float = DEFAULT_API_TIMEOUT,
        download_timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
        opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    ) -> None:
        self.is_packaged = is_packaged_app() if is_packaged is None else bool(is_packaged)
        self.repo = resolve_update_repo(repo, packaged=self.is_packaged)
        resolved_version = nulz.__version__ if current_version is None else current_version
        parsed_semver = parse_semver(resolved_version)
        self.current_version = parsed_semver.canonical
        self.current_semver = parsed_semver
        self.product_slug = product_slug
        self.platform_target = (
            detect_platform_target() if platform_target is None else platform_target
        )
        self.api_timeout = float(api_timeout)
        self.download_timeout = float(download_timeout)
        self._opener_factory = _build_https_opener if opener_factory is None else opener_factory

    @property
    def user_agent(self) -> str:
        return f"{self.product_slug}/{self.current_version}"

    def _open_url(
        self,
        url: str,
        *,
        host_allowed: Callable[[str], bool],
        accept: str,
        timeout: float,
        cancel_event: threading.Event | None = None,
    ) -> Any:  # noqa: ANN401
        response, not_modified, _etag = open_https_request(
            url,
            host_allowed=host_allowed,
            headers={"User-Agent": self.user_agent, "Accept": accept},
            timeout=timeout,
            opener_factory=self._opener_factory,
            cancel_event=cancel_event,
            repo=self.repo,
            errors=UPDATER_TRANSPORT_ERRORS,
        )
        if not_modified or response is None:
            raise NetworkUpdateError("Unexpected HTTP 304 Not Modified response")
        return response

    def _read_bounded(
        self,
        response: Any,  # noqa: ANN401
        *,
        max_bytes: int,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        return read_bounded(
            response,
            max_bytes=max_bytes,
            cancel_event=cancel_event,
            errors=UPDATER_TRANSPORT_ERRORS,
        )

    def fetch_releases(
        self,
        *,
        channel: str = DEFAULT_UPDATE_CHANNEL,
        per_page: int = DEFAULT_RELEASES_PER_PAGE,
        max_pages: int = MAX_RELEASE_PAGES,
        cancel_event: threading.Event | None = None,
        etag_cache: ReleaseETagCache | None = None,
    ) -> list[ReleaseInfo]:
        """Fetch and parse GitHub Releases for ``self.repo`` with bounded pagination."""
        parsed_so_far: list[ReleaseInfo] = []

        def _should_stop(raw_items: list[object], page_next: str | None) -> bool:
            nonlocal parsed_so_far
            parsed_so_far = parse_releases(
                raw_items,
                channel=channel,
                target=self.platform_target,
                product_slug=self.product_slug,
            )
            has_candidate = (
                any(rel.is_installable for rel in parsed_so_far)
                if self.platform_target.supported
                else bool(parsed_so_far)
            )
            covered_current = (
                bool(parsed_so_far) and min(r.semver for r in parsed_so_far) <= self.current_semver
            )
            return has_candidate and (covered_current or page_next is None)

        raw_items, _not_modified = fetch_paginated_releases_json(
            self.repo,
            per_page=per_page,
            max_pages=max_pages,
            user_agent=self.user_agent,
            timeout=self.api_timeout,
            opener_factory=self._opener_factory,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            stop_predicate=_should_stop,
            errors=UPDATER_TRANSPORT_ERRORS,
        )
        return parse_releases(
            raw_items,
            channel=channel,
            target=self.platform_target,
            product_slug=self.product_slug,
        )

    def check_for_updates(
        self,
        *,
        channel: str = DEFAULT_UPDATE_CHANNEL,
        skipped_version: str = "",
        cancel_event: threading.Event | None = None,
        etag_cache: ReleaseETagCache | None = None,
    ) -> UpdateCheckResult:
        """Query GitHub Releases and compare the newest matching version against current."""
        norm_channel = channel if channel in UPDATE_CHANNELS else DEFAULT_UPDATE_CHANNEL
        releases = self.fetch_releases(
            channel=norm_channel,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
        )
        latest = releases[0] if releases else None
        update_available = latest is not None and latest.semver > self.current_semver
        skipped = bool(
            latest is not None
            and latest.semver > self.current_semver
            and skipped_version
            and versions_equal(latest.version, skipped_version)
        )
        releases_between: tuple[ReleaseInfo, ...] = ()
        changelog_md = ""
        if latest is not None and latest.semver > self.current_semver:
            between_list: list[ReleaseInfo] = []
            seen_sv: set[SemVer] = set()
            for rel in sorted(releases, key=lambda item: item.semver, reverse=True):
                if self.current_semver < rel.semver <= latest.semver and rel.semver not in seen_sv:
                    seen_sv.add(rel.semver)
                    between_list.append(rel)
            releases_between = tuple(between_list)
            changelog_md = build_combined_changelog(
                releases_between,
                current_version=self.current_version,
                latest=latest,
            )
        return UpdateCheckResult(
            current_version=self.current_version,
            channel=norm_channel,
            repo=self.repo,
            platform_target=self.platform_target,
            is_packaged=self.is_packaged,
            latest=latest,
            update_available=update_available,
            skipped=skipped,
            releases_between=releases_between,
            changelog_markdown=changelog_md,
        )

    def fetch_checksums_manifest(
        self,
        release: ReleaseInfo,
        *,
        cancel_event: threading.Event | None = None,
        etag_cache: ReleaseETagCache | None = None,
    ) -> str:
        """Download the release's ``SHA256SUMS(.txt)`` manifest (fail-closed if absent)."""
        if release.checksums_asset is None:
            raise ChecksumError(
                f"Release v{release.version} does not publish a SHA256SUMS manifest; "
                "refusing to download unverified binaries."
            )

        def _validate_manifest(raw_bytes: bytes) -> None:
            try:
                text = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise ChecksumError("SHA256SUMS manifest is not valid UTF-8 text") from exc
            parse_sha256sums(text)

        raw, _next_link, _not_modified = fetch_bytes_conditional(
            release.checksums_asset.download_url,
            max_bytes=MAX_MANIFEST_BYTES,
            timeout=self.api_timeout,
            host_allowed=is_allowed_download_host,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "application/octet-stream",
            },
            opener_factory=self._opener_factory,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            validate_fn=_validate_manifest,
            repo=self.repo,
            label=release.checksums_asset.name,
            errors=UPDATER_TRANSPORT_ERRORS,
        )
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ChecksumError("SHA256SUMS manifest is not valid UTF-8 text") from exc

    def download_and_verify(
        self,
        release: ReleaseInfo,
        *,
        staging_root: Path | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_event: threading.Event | None = None,
        etag_cache: ReleaseETagCache | None = None,
    ) -> VerifiedDownload:
        """Download ``release.platform_asset`` and enforce mandatory SHA-256 verification."""
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelledError("Download cancelled by operator")
        asset = release.platform_asset
        if asset is None:
            raise UpdateError(
                f"Release v{release.version} has no packaged installer for "
                f"{self.platform_target.label}."
            )
        filename = _safe_asset_filename(asset.name)
        manifest_text = self.fetch_checksums_manifest(
            release,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
        )
        expected_sha256 = resolve_expected_sha256(manifest_text, asset)
        final_path = _prepare_download_destination(release, filename, staging_root)
        downloaded, actual_sha256 = download_verified_file(
            asset.download_url,
            final_path,
            asset_name=filename,
            asset_size=asset.size,
            expected_sha256=expected_sha256,
            max_bytes=MAX_DOWNLOAD_BYTES,
            timeout=self.download_timeout,
            user_agent=self.user_agent,
            opener_factory=self._opener_factory,
            on_progress=on_progress,
            cancel_event=cancel_event,
            repo=self.repo,
            errors=UPDATER_TRANSPORT_ERRORS,
        )
        return VerifiedDownload(
            release=release,
            asset=asset,
            path=final_path,
            sha256=actual_sha256,
            size=downloaded,
        )
