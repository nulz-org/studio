"""Two-phase plugin download/static verification and transactional on-disk apply/rollback.

Phase A (``download_and_verify_plugin`` / ``prepare_local_plugin_package``):
- Runs safely off the GUI thread (cancellable via ``cancel_event``).
- Downloads into ``<staging_root>/plugins/<plugin_id>/<safe_tag>/<asset_name>``,
  verifies SHA-256 against ``SHA256SUMS`` + GitHub Release API ``asset.digest``,
  and runs pure static ``inspect_plugin_package()`` without executing plugin code.

Phase B (``apply_verified_plugin`` -> ``PluginApplyTransaction``):
- Runs on the GUI thread under safety gating, one plugin at a time.
- Re-verifies archive SHA-256 right before extraction/swap (TOCTOU defense).
- Swaps the staged package into ``plugins_dir`` while keeping ``.plugin_backup_*``
  intact until the caller finishes live ``load_core`` + ``load_ui`` verification
  and explicitly calls ``tx.commit()`` (or ``tx.rollback()`` on failure).
"""

from __future__ import annotations

import shutil
import stat
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from nulz._github_downloads import ensure_private_dir
from nulz._updater_checksums import default_staging_root
from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    PluginManifest,
    is_api_compatible,
)
from nulz.plugins.catalog_models import (
    CatalogEntry,
    PluginInstallMeta,
    PluginInstallResult,
    PluginReleaseInfo,
    read_install_meta,
    resolve_latest_release,
    write_install_meta,
)
from nulz.plugins.catalog_net import (
    ALLOWED_DOWNLOAD_HOSTS,
    CATALOG_TRANSPORT_ERRORS,
    CATALOG_USER_AGENT,
    DEFAULT_DOWNLOAD_TIMEOUT,
    DOWNLOAD_CHUNK_BYTES,
    MAX_CHECKSUM_BYTES,
    MAX_PLUGIN_ARCHIVE_BYTES,
    PluginCatalogCancelledError,
    PluginCatalogError,
    ReleaseETagCache,
    _fetch_bytes,
    _validate_https_url,
    compute_file_sha256,
    download_verified_file,
    parse_sha256sums,
    resolve_expected_sha256,
    safe_cache_segment,
    verify_file_sha256,
)
from nulz.plugins.catalog_recovery import recover_interrupted_plugin_swaps
from nulz.plugins.host import (
    _MAX_ZIP_TOTAL_BYTES,
    _clear_zip_import_cache,
    _validate_zip_members,
)
from nulz.plugins.sdk import inspect_plugin_package

if TYPE_CHECKING:
    import threading

PluginPackageSourceKind = Literal["catalog", "local_zip", "local_dir"]


@dataclass(frozen=True)
class VerifiedPluginPackage:
    """Verified plugin artifact produced by Phase A ready for transactional Phase B apply."""

    plugin_id: str
    version: str
    manifest: PluginManifest
    package_path: Path
    sha256: str = ""
    meta: PluginInstallMeta | None = None
    release: PluginReleaseInfo | None = None
    source_kind: PluginPackageSourceKind = "catalog"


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


def plugin_staging_path(
    plugin_id: str,
    release_tag: str,
    asset_name: str,
    *,
    staging_root: Path | None = None,
) -> Path:
    """Return ``<staging_root>/plugins/<plugin_id>/<safe_tag>/<asset_name>``."""
    raw_root = default_staging_root() if staging_root is None else Path(staging_root)
    if raw_root.is_symlink():
        raise PluginCatalogError(f"refusing to use symlinked staging root: {raw_root}")
    root = raw_root.resolve()
    ensure_private_dir(root, error_cls=PluginCatalogError)
    plugins_stage = root / "plugins"
    ensure_private_dir(plugins_stage, error_cls=PluginCatalogError)
    plugin_dir = plugins_stage / plugin_id
    ensure_private_dir(plugin_dir, error_cls=PluginCatalogError)
    tag_dir = plugin_dir / safe_cache_segment(release_tag)
    ensure_private_dir(tag_dir, error_cls=PluginCatalogError)
    final_path = tag_dir / asset_name
    if final_path.parent != tag_dir:
        raise PluginCatalogError(f"unsafe staging asset filename: {asset_name!r}")
    return final_path


def _fetch_expected_sha256(  # noqa: PLR0913
    resolved_release: PluginReleaseInfo,
    *,
    timeout: float,
    urlopen_fn: Callable[..., Any] | None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None,
    progress_cb: Callable[[str, int, int], None] | None,
    cancel_event: threading.Event | None,
    etag_cache: ReleaseETagCache | None,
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
            opener_factory=opener_factory,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
            validate_fn=lambda data: parse_sha256sums(data.decode("utf-8-sig")),
            repo=resolved_release.github_repo,
            label=resolved_release.checksums_name,
        )
        manifest_text = checksum_bytes.decode("utf-8-sig")
    except PluginCatalogError:
        raise
    except Exception as exc:
        raise PluginCatalogError(
            f"failed to fetch or parse {resolved_release.checksums_name}: {exc}"
        ) from exc

    return resolve_expected_sha256(
        manifest_text,
        resolved_release.asset_name,
        api_digest=resolved_release.asset_api_digest,
    )


def _validate_static_package(
    package_path: Path,
    *,
    expected_plugin_id: str,
    host_api_version: str,
) -> PluginManifest:
    try:
        manifest, _entrypoint = inspect_plugin_package(package_path)
    except Exception as exc:
        raise PluginCatalogError(
            f"downloaded plugin archive failed package inspection: {exc}"
        ) from exc

    if expected_plugin_id and manifest.plugin_id != expected_plugin_id:
        raise PluginCatalogError(
            f"downloaded plugin id {manifest.plugin_id!r} does not match "
            f"catalog entry {expected_plugin_id!r}"
        )
    if not is_api_compatible(manifest.api_version, host_api_version):
        raise PluginCatalogError(
            f"plugin {manifest.plugin_id!r} requires API {manifest.api_version}, "
            f"incompatible with host API {host_api_version}"
        )
    return manifest


def download_and_verify_plugin(  # noqa: PLR0913
    entry: CatalogEntry,
    *,
    release: PluginReleaseInfo | None = None,
    staging_root: Path | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
) -> VerifiedPluginPackage:
    """Phase A: download, verify SHA-256 + API digest, and statically inspect a catalog plugin."""
    if cancel_event is not None and cancel_event.is_set():
        raise PluginCatalogCancelledError("Plugin download cancelled")

    resolved_release = (
        release
        if release is not None
        else resolve_latest_release(
            entry,
            urlopen_fn=urlopen_fn,
            opener_factory=opener_factory,
            timeout=timeout,
            include_prereleases=include_prereleases,
            host_api_version=host_api_version,
            cancel_event=cancel_event,
            etag_cache=etag_cache,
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

    expected_sha256 = _fetch_expected_sha256(
        resolved_release,
        timeout=timeout,
        urlopen_fn=urlopen_fn,
        opener_factory=opener_factory,
        progress_cb=progress_cb,
        cancel_event=cancel_event,
        etag_cache=etag_cache,
    )

    staged_zip = plugin_staging_path(
        entry.plugin_id,
        resolved_release.tag_name or f"v{resolved_release.version}",
        resolved_release.asset_name,
        staging_root=staging_root,
    )

    def _on_dl_progress(done: int, total: int) -> None:
        if progress_cb is not None:
            progress_cb("download", done, total)

    _size, actual_sha256 = download_verified_file(
        resolved_release.asset_url,
        staged_zip,
        asset_name=resolved_release.asset_name,
        asset_size=resolved_release.asset_size,
        expected_sha256=expected_sha256,
        max_bytes=MAX_PLUGIN_ARCHIVE_BYTES,
        timeout=timeout,
        user_agent=CATALOG_USER_AGENT,
        opener_factory=opener_factory,
        urlopen_fn=urlopen_fn,
        on_progress=_on_dl_progress,
        cancel_event=cancel_event,
        repo=resolved_release.github_repo,
        errors=CATALOG_TRANSPORT_ERRORS,
    )
    if progress_cb is not None:
        progress_cb("verify_sha256", 0, 1)
    actual_sha256 = verify_file_sha256(staged_zip, expected_sha256)
    if progress_cb is not None:
        progress_cb("verify_sha256", 1, 1)

    manifest = _validate_static_package(
        staged_zip,
        expected_plugin_id=entry.plugin_id,
        host_api_version=host_api_version,
    )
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
    return VerifiedPluginPackage(
        plugin_id=manifest.plugin_id,
        version=manifest.version,
        manifest=manifest,
        package_path=staged_zip,
        sha256=actual_sha256,
        meta=meta,
        release=resolved_release,
        source_kind="catalog",
    )


def prepare_local_plugin_package(
    source: Path | str,
    *,
    host_api_version: str = PLUGIN_API_VERSION,
) -> VerifiedPluginPackage:
    """Statically validate a local ``.zip`` archive or directory plugin for transactional apply."""
    raw_src = Path(source)
    manifest, _entrypoint = inspect_plugin_package(raw_src)
    src = raw_src.resolve()
    if not is_api_compatible(manifest.api_version, host_api_version):
        raise ValueError(
            f"plugin {manifest.plugin_id!r} requires Plugin API {manifest.api_version}, "
            f"incompatible with host API {host_api_version}"
        )
    if src.is_file():
        return VerifiedPluginPackage(
            plugin_id=manifest.plugin_id,
            version=manifest.version,
            manifest=manifest,
            package_path=src,
            sha256=compute_file_sha256(src),
            meta=None,
            release=None,
            source_kind="local_zip",
        )
    return VerifiedPluginPackage(
        plugin_id=manifest.plugin_id,
        version=manifest.version,
        manifest=manifest,
        package_path=src,
        sha256="",
        meta=None,
        release=None,
        source_kind="local_dir",
    )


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


class PluginApplyTransaction:
    """Rollback handle retaining ``.plugin_backup_*`` until live reload succeeds."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        result: PluginInstallResult,
        dest_path: Path,
        alt_path: Path,
        backup_path: Path | None,
        alt_backup_path: Path | None,
        in_place: bool = False,
    ) -> None:
        self.result = result
        self.dest_path = dest_path
        self.alt_path = alt_path
        self.backup_path = backup_path
        self.alt_backup_path = alt_backup_path
        self._in_place = in_place
        self.committed = False
        self.rolled_back = False

    def commit(self) -> PluginInstallResult:
        """Delete retained backups after the host confirms the new version loaded cleanly."""
        if self.rolled_back:
            raise PluginCatalogError(
                f"cannot commit rolled-back transaction for {self.result.plugin_id!r}"
            )
        if not self.committed:
            if self.backup_path is not None and (
                self.backup_path.exists() or self.backup_path.is_symlink()
            ):
                _remove_path_entry(self.backup_path)
            if self.alt_backup_path is not None and (
                self.alt_backup_path.exists() or self.alt_backup_path.is_symlink()
            ):
                _remove_path_entry(self.alt_backup_path)
                _clear_zip_import_cache(self.alt_path)
            if self.dest_path.suffix.lower() == ".zip":
                _clear_zip_import_cache(self.dest_path)
            self.committed = True
        return self.result

    def rollback(self) -> None:
        """Undo the swap: delete new files and restore retained backups cleanly."""
        if self.committed or self.rolled_back:
            return
        if not self._in_place and (self.dest_path.exists() or self.dest_path.is_symlink()):
            with suppress(OSError):
                _remove_path_entry(self.dest_path)
            if self.dest_path.suffix.lower() == ".zip":
                _clear_zip_import_cache(self.dest_path)
        if (
            self.backup_path is not None
            and (self.backup_path.exists() or self.backup_path.is_symlink())
            and not (self.dest_path.exists() or self.dest_path.is_symlink())
        ):
            with suppress(OSError):
                self.backup_path.rename(self.dest_path)
        if (
            self.alt_backup_path is not None
            and (self.alt_backup_path.exists() or self.alt_backup_path.is_symlink())
            and not (self.alt_path.exists() or self.alt_path.is_symlink())
        ):
            with suppress(OSError):
                self.alt_backup_path.rename(self.alt_path)
        self.rolled_back = True


def _resolve_apply_paths(
    verified: VerifiedPluginPackage,
    dest_root: Path,
    *,
    overwrite: bool,
) -> tuple[Path, Path, bool]:
    src = verified.package_path.resolve()
    if verified.source_kind == "local_dir" and dest_root.is_relative_to(src):
        raise ValueError(
            f"target plugins directory {dest_root} cannot be inside source plugin {src}"
        )
    dir_dest = dest_root / verified.plugin_id
    zip_dest = dest_root / f"{verified.plugin_id}.zip"
    dest_path, alt_path = (
        (zip_dest, dir_dest) if verified.source_kind == "local_zip" else (dir_dest, zip_dest)
    )
    if dest_path.parent != dest_root or alt_path.parent != dest_root:
        raise PluginCatalogError(
            f"unsafe install path derived from plugin_id {verified.plugin_id!r}"
        )
    if verified.source_kind != "catalog" and src.is_relative_to(dest_root) and src != dest_path:
        raise ValueError(
            f"cannot install plugin {verified.plugin_id!r} from inside {dest_root} under "
            f"different path {src.name!r}; move source outside target directory first"
        )
    dest_exists = dest_path.exists() or dest_path.is_symlink()
    alt_exists = alt_path.exists() or alt_path.is_symlink()
    if src == dest_path:
        if alt_exists and not overwrite:
            raise FileExistsError(
                f"plugin {verified.plugin_id!r} is already installed at {alt_path}"
            )
        return dest_path, alt_path, True
    if (dest_exists or alt_exists) and not overwrite:
        existing = dest_path if dest_exists else alt_path
        raise FileExistsError(f"plugin {verified.plugin_id!r} is already installed at {existing}")
    return dest_path, alt_path, False


def _stage_verified_payload(
    verified: VerifiedPluginPackage,
    tmp_stage: Path,
) -> Path:
    if verified.source_kind == "catalog":
        staged = tmp_stage / verified.plugin_id
        _extract_plugin_zip(verified.package_path, staged)
        if verified.meta is not None:
            write_install_meta(staged, verified.meta)
        return staged
    if verified.source_kind == "local_dir":
        staged = tmp_stage / verified.plugin_id
        shutil.copytree(
            verified.package_path,
            staged,
            symlinks=False,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        return staged
    staged = tmp_stage / f"{verified.plugin_id}.zip"
    shutil.copyfile(verified.package_path, staged)
    return staged


def _build_apply_result(
    verified: VerifiedPluginPackage,
    dest_path: Path,
    *,
    upgraded: bool,
    previous_version: str,
) -> PluginInstallResult:
    meta = verified.meta or PluginInstallMeta(
        plugin_id=verified.plugin_id,
        version=verified.version,
        api_version=verified.manifest.api_version,
        sha256=verified.sha256,
        installed_at=datetime.now(UTC).isoformat(),
        source=verified.source_kind,
    )
    prev_label = previous_version or "unknown"
    detail = (
        f"Upgraded {verified.plugin_id} from {prev_label} to {verified.version}"
        if upgraded
        else f"Installed {verified.plugin_id} {verified.version}"
    )
    return PluginInstallResult(
        ok=True,
        plugin_id=verified.plugin_id,
        version=verified.version,
        install_path=dest_path,
        sha256=verified.sha256,
        manifest=verified.manifest,
        meta=meta,
        upgraded=upgraded,
        previous_version=previous_version,
        detail=detail,
    )


def _restore_partial_swap(
    *,
    swapped: bool,
    dest_path: Path,
    alt_path: Path,
    backup_path: Path | None,
    alt_backup_path: Path | None,
) -> None:
    if swapped and (dest_path.exists() or dest_path.is_symlink()):
        with suppress(OSError):
            _remove_path_entry(dest_path)
    if (
        backup_path is not None
        and (backup_path.exists() or backup_path.is_symlink())
        and not (dest_path.exists() or dest_path.is_symlink())
    ):
        with suppress(OSError):
            backup_path.rename(dest_path)
    if (
        alt_backup_path is not None
        and (alt_backup_path.exists() or alt_backup_path.is_symlink())
        and not (alt_path.exists() or alt_path.is_symlink())
    ):
        with suppress(OSError):
            alt_backup_path.rename(alt_path)


def _perform_atomic_swap(
    verified: VerifiedPluginPackage,
    dest_root: Path,
    dest_path: Path,
    alt_path: Path,
    *,
    in_place: bool,
) -> tuple[Path | None, Path | None]:
    tmp_stage = Path(tempfile.mkdtemp(prefix=".plugin_stage_", dir=dest_root))
    backup_path: Path | None = None
    alt_backup_path: Path | None = None
    swapped = False
    try:
        staged_item = None if in_place else _stage_verified_payload(verified, tmp_stage)
        if alt_path.exists() or alt_path.is_symlink():
            alt_suffix = ".zip" if alt_path.suffix.lower() == ".zip" else ""
            alt_name = f".plugin_alt_backup_{verified.plugin_id}_{tmp_stage.name}{alt_suffix}"
            alt_backup_path = dest_root / alt_name
            alt_path.rename(alt_backup_path)
        if not in_place:
            if dest_path.exists() or dest_path.is_symlink():
                dest_suffix = ".zip" if dest_path.suffix.lower() == ".zip" else ""
                backup_path = (
                    dest_root / f".plugin_backup_{verified.plugin_id}_{tmp_stage.name}{dest_suffix}"
                )
                dest_path.rename(backup_path)
            if staged_item is None:
                raise PluginCatalogError("internal staging error: missing staged plugin")  # noqa: TRY301
            staged_item.rename(dest_path)
            swapped = True
            if dest_path.suffix.lower() == ".zip":
                _clear_zip_import_cache(dest_path)
    except BaseException:
        _restore_partial_swap(
            swapped=swapped,
            dest_path=dest_path,
            alt_path=alt_path,
            backup_path=backup_path,
            alt_backup_path=alt_backup_path,
        )
        raise
    finally:
        shutil.rmtree(tmp_stage, ignore_errors=True)
    return backup_path, alt_backup_path


def validate_apply_preconditions(
    verified: VerifiedPluginPackage,
    target_root: Path | str,
    *,
    overwrite: bool = True,
    safety_check: Callable[[], Sequence[str] | str | bool | None] | None = None,
) -> tuple[Path, Path, Path, bool]:
    """Validate safety blockers, TOCTOU SHA-256, and target paths without mutating disk."""
    _enforce_safety_check(verified.plugin_id, safety_check)
    if verified.sha256:
        verify_file_sha256(verified.package_path, verified.sha256)
    dest_root = Path(target_root).resolve()
    dest_path, alt_path, in_place = _resolve_apply_paths(verified, dest_root, overwrite=overwrite)
    return dest_root, dest_path, alt_path, in_place


def apply_verified_plugin(
    verified: VerifiedPluginPackage,
    target_root: Path | str,
    *,
    overwrite: bool = True,
    safety_check: Callable[[], Sequence[str] | str | bool | None] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> PluginApplyTransaction:
    """Phase B: re-verify SHA-256 and swap atomically while retaining backup for rollback."""
    dest_root, dest_path, alt_path, in_place = validate_apply_preconditions(
        verified,
        target_root,
        overwrite=overwrite,
        safety_check=safety_check,
    )
    dest_root.mkdir(parents=True, exist_ok=True)
    upgraded, previous_version = _detect_previous_version(
        dest_root / verified.plugin_id,
        dest_root / f"{verified.plugin_id}.zip",
    )

    if progress_cb is not None:
        progress_cb("install", 0, 1)

    backup_path, alt_backup_path = _perform_atomic_swap(
        verified,
        dest_root,
        dest_path,
        alt_path,
        in_place=in_place,
    )

    if progress_cb is not None:
        progress_cb("install", 1, 1)

    result = _build_apply_result(
        verified,
        dest_path,
        upgraded=upgraded,
        previous_version=previous_version,
    )
    return PluginApplyTransaction(
        result=result,
        dest_path=dest_path,
        alt_path=alt_path,
        backup_path=backup_path,
        alt_backup_path=alt_backup_path,
        in_place=in_place,
    )


__all__ = [
    "PluginApplyTransaction",
    "PluginPackageSourceKind",
    "VerifiedPluginPackage",
    "_detect_previous_version",
    "_enforce_safety_check",
    "_extract_plugin_zip",
    "apply_verified_plugin",
    "download_and_verify_plugin",
    "plugin_staging_path",
    "prepare_local_plugin_package",
    "recover_interrupted_plugin_swaps",
    "validate_apply_preconditions",
]
