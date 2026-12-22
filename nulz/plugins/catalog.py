"""Toolkit-free universal plugin catalog, fail-closed SHA-256 installer, and updater.

Uses only the Python standard library so plugin discovery, installation, and
update checks work identically in headless CLI sessions and desktop builds.

Security invariants:
- HTTPS-only requests restricted to allowlisted GitHub API and release-asset hosts.
- Mandatory SHA-256 verification against ``SHA256SUMS.txt`` (or ``SHA256SUMS``)
  published on the same GitHub Release before unpacking or installing (fail-closed).
- Strict ZIP member validation (no symlinks, path traversal, absolute paths,
  NUL bytes, or archive bombs) with bounded read limits.
- Atomic install/upgrade with backup and automatic rollback on failure.
"""

from __future__ import annotations

import logging
import shutil
import stat
import tempfile
import urllib.error
import zipfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    PluginManifest,
    is_api_compatible,
    validate_plugin_id,
)
from nulz.plugins.catalog_models import (
    CatalogEntry,
    PluginInstallMeta,
    PluginInstallResult,
    PluginReleaseInfo,
    PluginUpdateInfo,
    _extract_release_semver,
    _parse_catalog_payload,
    _safe_asset_name,
    fetch_remote_catalog,
    load_bundled_catalog,
    read_install_meta,
    resolve_latest_release,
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
    PluginCatalogError,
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
    verify_file_sha256,
)
from nulz.plugins.host import (
    _MAX_ZIP_TOTAL_BYTES,
    _clear_zip_import_cache,
    _validate_zip_members,
)
from nulz.plugins.sdk import inspect_plugin_package, verify_plugin_contract

_logger = logging.getLogger(__name__)


def _remove_path_entry(path: Path) -> None:
    if path.is_symlink():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink(missing_ok=True)


def _extract_plugin_zip(zip_path: Path, dest_dir: Path) -> None:
    """Safely unpack a validated plugin ``.zip`` archive into ``dest_dir``."""
    dest_resolved = dest_dir.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as archive:
        _validate_zip_members(archive)
        total_written = 0
        for info in archive.infolist():
            norm = info.filename.replace("\\", "/")
            parts = [p for p in norm.split("/") if p and p != "."]
            if not parts:
                continue
            target = (dest_resolved.joinpath(*parts)).resolve()
            if not target.is_relative_to(dest_resolved):
                raise PluginCatalogError(
                    f"unsafe zip member escaping destination: {info.filename!r}"
                )
            mode = info.external_attr >> 16
            if info.is_dir() or stat.S_ISDIR(mode):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, "r") as src_fh, target.open("wb") as dst_fh:
                while True:
                    chunk = src_fh.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    total_written += len(chunk)
                    if total_written > _MAX_ZIP_TOTAL_BYTES:
                        raise PluginCatalogError(
                            f"unpacked plugin archive exceeds maximum size "
                            f"({_MAX_ZIP_TOTAL_BYTES} bytes)"
                        )
                    dst_fh.write(chunk)


def _fetch_expected_sha256(
    resolved_release: PluginReleaseInfo,
    *,
    timeout: float,
    urlopen_fn: Callable[..., Any] | None,
    progress_cb: Callable[[str, int, int], None] | None,
) -> str:
    if progress_cb is not None:
        progress_cb("checksums", 0, 0)
    try:
        checksum_bytes = _fetch_bytes(
            resolved_release.checksums_url,
            max_bytes=MAX_CHECKSUM_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            urlopen_fn=urlopen_fn,
            label=resolved_release.checksums_name,
        )
        checksums = parse_sha256sums(checksum_bytes.decode("utf-8"))
    except PluginCatalogError:
        raise
    except Exception as exc:
        raise PluginCatalogError(
            f"failed to fetch or parse {resolved_release.checksums_name}: {exc}"
        ) from exc

    expected_sha256 = checksums.get(resolved_release.asset_name)
    if expected_sha256 is None or not expected_sha256:
        raise PluginCatalogError(
            f"asset {resolved_release.asset_name!r} is missing from "
            f"{resolved_release.checksums_name} (fail-closed)"
        )
    return expected_sha256


def _download_and_verify_archive(  # noqa: PLR0913
    resolved_release: PluginReleaseInfo,
    dl_dir: Path,
    expected_sha256: str,
    *,
    timeout: float,
    urlopen_fn: Callable[..., Any] | None,
    progress_cb: Callable[[str, int, int], None] | None,
) -> tuple[Path, str]:
    zip_path = dl_dir / resolved_release.asset_name
    try:
        _download_to_file(
            resolved_release.asset_url,
            zip_path,
            max_bytes=MAX_PLUGIN_ARCHIVE_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            expected_size=resolved_release.asset_size,
            urlopen_fn=urlopen_fn,
            progress_cb=progress_cb,
            stage="download",
            label=resolved_release.asset_name,
        )
    except PluginCatalogError:
        raise
    except Exception as exc:
        raise PluginCatalogError(
            f"failed to download {resolved_release.asset_name}: {exc}"
        ) from exc

    if progress_cb is not None:
        progress_cb("verify_sha256", 0, 1)
    actual_sha256 = verify_file_sha256(zip_path, expected_sha256)
    if progress_cb is not None:
        progress_cb("verify_sha256", 1, 1)
    return zip_path, actual_sha256


def _validate_downloaded_package(
    zip_path: Path,
    entry: CatalogEntry,
    *,
    host_api_version: str,
    verify_contract: bool,
    progress_cb: Callable[[str, int, int], None] | None,
) -> PluginManifest:
    try:
        manifest, _entrypoint = inspect_plugin_package(zip_path)
    except Exception as exc:
        raise PluginCatalogError(
            f"downloaded plugin archive failed package inspection: {exc}"
        ) from exc

    if entry.plugin_id and manifest.plugin_id != entry.plugin_id:
        raise PluginCatalogError(
            f"downloaded plugin id {manifest.plugin_id!r} does not match "
            f"catalog entry {entry.plugin_id!r}"
        )
    if not is_api_compatible(manifest.api_version, host_api_version):
        raise PluginCatalogError(
            f"plugin {manifest.plugin_id!r} requires API {manifest.api_version}, "
            f"incompatible with host API {host_api_version}"
        )

    if verify_contract:
        if progress_cb is not None:
            progress_cb("verify_contract", 0, 1)
        report = verify_plugin_contract(zip_path, api_version=host_api_version)
        if not report.passed:
            err_text = "; ".join(i.message for i in report.errors)
            raise PluginCatalogError(
                f"plugin {manifest.plugin_id!r} failed contract verification: {err_text}"
            )
        if progress_cb is not None:
            progress_cb("verify_contract", 1, 1)
    return manifest


def _detect_previous_version(dest_dir: Path, alt_zip: Path) -> tuple[bool, str]:
    if dest_dir.is_dir() and not dest_dir.is_symlink():
        prev_meta = read_install_meta(dest_dir)
        if prev_meta is not None:
            return True, prev_meta.version
        try:
            prev_manifest, _ = inspect_plugin_package(dest_dir)
        except Exception:  # noqa: BLE001
            return True, ""
        else:
            return True, prev_manifest.version
    if alt_zip.is_file() and not alt_zip.is_symlink():
        try:
            prev_manifest, _ = inspect_plugin_package(alt_zip)
        except Exception:  # noqa: BLE001
            return True, ""
        else:
            return True, prev_manifest.version
    return False, ""


def _atomic_swap_install(  # noqa: PLR0913
    zip_path: Path,
    dest_root: Path,
    dest_dir: Path,
    alt_zip: Path,
    *,
    manifest: PluginManifest,
    meta: PluginInstallMeta,
) -> None:
    tmp_stage = Path(tempfile.mkdtemp(prefix=".plugin_catalog_", dir=dest_root))
    staged_dir = tmp_stage / manifest.plugin_id
    backup_dir: Path | None = None
    alt_backup: Path | None = None
    swapped = False
    try:
        _extract_plugin_zip(zip_path, staged_dir)
        write_install_meta(staged_dir, meta)

        if alt_zip.exists() or alt_zip.is_symlink():
            alt_backup = dest_root / f".plugin_alt_backup_{manifest.plugin_id}_{tmp_stage.name}"
            alt_zip.rename(alt_backup)
        if dest_dir.exists() or dest_dir.is_symlink():
            backup_dir = dest_root / f".plugin_backup_{manifest.plugin_id}_{tmp_stage.name}"
            dest_dir.rename(backup_dir)

        staged_dir.rename(dest_dir)
        swapped = True

        if backup_dir is not None and (backup_dir.exists() or backup_dir.is_symlink()):
            _remove_path_entry(backup_dir)
        if alt_backup is not None and (alt_backup.exists() or alt_backup.is_symlink()):
            _remove_path_entry(alt_backup)
            _clear_zip_import_cache(alt_zip)
    except BaseException:
        if swapped and (dest_dir.exists() or dest_dir.is_symlink()):
            with suppress(OSError):
                _remove_path_entry(dest_dir)
        if (
            backup_dir is not None
            and (backup_dir.exists() or backup_dir.is_symlink())
            and not (dest_dir.exists() or dest_dir.is_symlink())
        ):
            with suppress(OSError):
                backup_dir.rename(dest_dir)
        if (
            alt_backup is not None
            and (alt_backup.exists() or alt_backup.is_symlink())
            and not (alt_zip.exists() or alt_zip.is_symlink())
        ):
            with suppress(OSError):
                alt_backup.rename(alt_zip)
        raise
    finally:
        shutil.rmtree(tmp_stage, ignore_errors=True)


def install_from_catalog(  # noqa: PLR0913
    entry: CatalogEntry,
    target_root: Path | str,
    *,
    release: PluginReleaseInfo | None = None,
    verify_contract: bool = True,
    urlopen_fn: Callable[..., Any] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
) -> PluginInstallResult:
    """Download, SHA-256 verify, contract-check, and atomically install a catalog plugin."""
    resolved_release = (
        release
        if release is not None
        else resolve_latest_release(
            entry,
            urlopen_fn=urlopen_fn,
            timeout=timeout,
            include_prereleases=include_prereleases,
            host_api_version=host_api_version,
        )
    )

    _validate_https_url(
        resolved_release.asset_url,
        allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
        label="plugin asset URL",
    )
    _validate_https_url(
        resolved_release.checksums_url,
        allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
        label="SHA256SUMS URL",
    )

    dest_root = Path(target_root).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="nulz_plugin_dl_") as tmp_dl:
        dl_dir = Path(tmp_dl)
        expected_sha256 = _fetch_expected_sha256(
            resolved_release,
            timeout=timeout,
            urlopen_fn=urlopen_fn,
            progress_cb=progress_cb,
        )
        zip_path, actual_sha256 = _download_and_verify_archive(
            resolved_release,
            dl_dir,
            expected_sha256,
            timeout=timeout,
            urlopen_fn=urlopen_fn,
            progress_cb=progress_cb,
        )
        manifest = _validate_downloaded_package(
            zip_path,
            entry,
            host_api_version=host_api_version,
            verify_contract=verify_contract,
            progress_cb=progress_cb,
        )

        dest_dir = dest_root / manifest.plugin_id
        alt_zip = dest_root / f"{manifest.plugin_id}.zip"
        if dest_dir.parent != dest_root or alt_zip.parent != dest_root:
            raise PluginCatalogError(
                f"unsafe install path derived from plugin_id {manifest.plugin_id!r}"
            )

        upgraded, previous_version = _detect_previous_version(dest_dir, alt_zip)
        meta = PluginInstallMeta(
            plugin_id=manifest.plugin_id,
            version=manifest.version,
            api_version=manifest.api_version,
            github_repo=resolved_release.github_repo or entry.github_repo,
            asset_prefix=entry.asset_prefix,
            asset_suffix=entry.asset_suffix,
            release_tag=resolved_release.tag_name,
            asset_name=resolved_release.asset_name,
            sha256=actual_sha256,
            installed_at=datetime.now(UTC).isoformat(),
            source="catalog",
        )

        if progress_cb is not None:
            progress_cb("install", 0, 1)
        _atomic_swap_install(zip_path, dest_root, dest_dir, alt_zip, manifest=manifest, meta=meta)
        if progress_cb is not None:
            progress_cb("install", 1, 1)

        prev_label = previous_version or "unknown"
        detail = (
            f"Upgraded {manifest.plugin_id} from {prev_label} to {manifest.version}"
            if upgraded
            else f"Installed {manifest.plugin_id} {manifest.version}"
        )
        return PluginInstallResult(
            ok=True,
            plugin_id=manifest.plugin_id,
            version=manifest.version,
            install_path=dest_dir,
            sha256=actual_sha256,
            manifest=manifest,
            meta=meta,
            upgraded=upgraded,
            previous_version=previous_version,
            detail=detail,
        )


def _resolve_entry_for_installed(
    plugin_id: str,
    catalog_by_id: Mapping[str, CatalogEntry],
    meta: PluginInstallMeta | None,
    manifest: PluginManifest | None,
) -> CatalogEntry | None:
    entry = catalog_by_id.get(plugin_id)
    if entry is not None and entry.github_repo:
        return entry
    if meta is not None and meta.github_repo:
        return CatalogEntry(
            plugin_id=plugin_id,
            name=manifest.name if manifest is not None else plugin_id,
            github_repo=meta.github_repo,
            asset_prefix=meta.asset_prefix,
            asset_suffix=meta.asset_suffix,
            api_version=meta.api_version,
        )
    return None


def _is_rolling_same_version_update(
    release: PluginReleaseInfo,
    meta: PluginInstallMeta,
    *,
    timeout: float,
    urlopen_fn: Callable[..., Any] | None,
) -> bool:
    if meta.release_tag and release.tag_name and meta.release_tag != release.tag_name:
        return True
    if not meta.sha256 or not release.checksums_url:
        return False
    try:
        cs_bytes = _fetch_bytes(
            release.checksums_url,
            max_bytes=MAX_CHECKSUM_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            urlopen_fn=urlopen_fn,
            label=release.checksums_name,
        )
        cs_map = parse_sha256sums(cs_bytes.decode("utf-8", errors="replace"))
        remote_sha = cs_map.get(release.asset_name, "").lower()
    except (PluginCatalogError, OSError, urllib.error.URLError, ValueError):
        return False
    return bool(remote_sha and remote_sha != meta.sha256.lower())


def _check_single_plugin_update(  # noqa: PLR0913
    pid: str,
    installed_version: str,
    entry: CatalogEntry,
    meta: PluginInstallMeta | None,
    *,
    urlopen_fn: Callable[..., Any] | None,
    timeout: float,
    include_prereleases: bool,
    host_api_version: str,
) -> PluginUpdateInfo:
    try:
        local_sv = parse_semver(installed_version)
        effective_include_pre = bool(include_prereleases) or bool(local_sv.prerelease)
        release = resolve_latest_release(
            entry,
            urlopen_fn=urlopen_fn,
            timeout=timeout,
            include_prereleases=effective_include_pre,
            host_api_version=host_api_version,
        )
        remote_sv = parse_semver(release.version)
        is_update = remote_sv > local_sv
        if not is_update and remote_sv == local_sv and meta is not None:
            is_update = _is_rolling_same_version_update(
                release, meta, timeout=timeout, urlopen_fn=urlopen_fn
            )
        status: UpdateStatus = "update_available" if is_update else "up_to_date"
        return PluginUpdateInfo(
            plugin_id=pid,
            installed_version=installed_version,
            latest_version=release.version,
            status=status,
            release=release,
            github_repo=entry.github_repo,
        )
    except Exception as exc:  # noqa: BLE001
        return PluginUpdateInfo(
            plugin_id=pid,
            installed_version=installed_version,
            status="error",
            github_repo=entry.github_repo,
            error=str(exc),
        )


def check_plugin_updates(  # noqa: PLR0913
    plugins_root: Path | str,
    catalog: Sequence[CatalogEntry],
    *,
    urlopen_fn: Callable[..., Any] | None = None,
    timeout: float = DEFAULT_RELEASE_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
) -> list[PluginUpdateInfo]:
    """Check installed external plugins under ``plugins_root`` for GitHub Release updates."""
    root = Path(plugins_root)
    if not root.is_dir():
        return []
    catalog_by_id = {entry.plugin_id: entry for entry in catalog}
    results: list[PluginUpdateInfo] = []
    seen_ids: set[str] = set()

    for item in sorted(root.iterdir(), key=lambda p: p.name.lower()):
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
                entry,
                meta,
                urlopen_fn=urlopen_fn,
                timeout=timeout,
                include_prereleases=include_prereleases,
                host_api_version=host_api_version,
            )
        )
    return results


def _enforce_safety_check(
    pid: str,
    safety_check: Callable[[], Sequence[str] | str | bool | None] | None,
) -> None:
    if safety_check is None:
        return
    outcome = safety_check()
    if outcome is False:
        raise PluginCatalogError(
            f"update for plugin {pid!r} blocked by active session safety check"
        )
    if isinstance(outcome, str) and outcome.strip():
        raise PluginCatalogError(f"update for plugin {pid!r} blocked: {outcome.strip()}")
    if isinstance(outcome, Sequence) and not isinstance(outcome, (str, bytes)):
        reasons = [str(r).strip() for r in outcome if str(r).strip()]
        if reasons:
            raise PluginCatalogError(f"update for plugin {pid!r} blocked: {'; '.join(reasons)}")


def update_installed_plugin(  # noqa: PLR0913
    plugin_id: str,
    plugins_root: Path | str,
    catalog: Sequence[CatalogEntry],
    *,
    safety_check: Callable[[], Sequence[str] | str | bool | None] | None = None,
    verify_contract: bool = True,
    urlopen_fn: Callable[..., Any] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
) -> PluginInstallResult:
    """Safely upgrade an already-installed external plugin with backup and rollback."""
    pid = validate_plugin_id(plugin_id)
    _enforce_safety_check(pid, safety_check)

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

    return install_from_catalog(
        entry,
        root,
        verify_contract=verify_contract,
        urlopen_fn=urlopen_fn,
        progress_cb=progress_cb,
        timeout=timeout,
        include_prereleases=bool(include_prereleases) or local_prerelease,
        host_api_version=host_api_version,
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
    "PluginCatalogError",
    "PluginInstallMeta",
    "PluginInstallResult",
    "PluginReleaseInfo",
    "PluginUpdateInfo",
    "SemVer",
    "UpdateStatus",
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
    "check_plugin_updates",
    "compute_file_sha256",
    "fetch_remote_catalog",
    "install_from_catalog",
    "load_bundled_catalog",
    "parse_semver",
    "parse_sha256sums",
    "read_install_meta",
    "resolve_latest_release",
    "update_installed_plugin",
    "verify_file_sha256",
    "write_install_meta",
]
