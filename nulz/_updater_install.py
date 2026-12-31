"""Platform installation hand-off (Windows Inno Setup & macOS .app/.dmg staging)."""

from __future__ import annotations

import contextlib
import os
import plistlib
import secrets
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import nulz
from nulz import PRODUCT_NAME, PRODUCT_SLUG
from nulz import logfile as dashboard_log
from nulz._updater_checksums import (
    _ensure_private_dir,
    default_staging_root,
    verify_file_sha256,
)
from nulz._updater_macos_archive import (
    _is_symlink_or_junction,
    _rmtree_force,
    validate_macos_zip_archive,
    validate_staged_macos_app,
)
from nulz._updater_types import (
    DEFAULT_MACOS_BUNDLE_ID,
    HEADLESS_QPA_PLATFORMS,
    InstallSafetyState,
    SemVer,
    UnsafeInstallError,
    UpdateError,
    VerifiedDownload,
    check_install_safety,
    current_macos_app_bundle,
    current_windows_install_dir,
    is_packaged_app,
    parse_semver,
)
from nulz.version import DEFAULT_DEV_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

LOG = dashboard_log.logger()
_ZERO_SEMVER = parse_semver(DEFAULT_DEV_VERSION)


def _path_is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _parse_release_cache_dir_version(name: str) -> SemVer | None:
    """Parse a canonical per-release staging directory name ``v<semver>``, or return None."""
    if len(name) < 2 or name[0] != "v" or not name[1].isdigit():
        return None
    try:
        parsed = parse_semver(name[1:])
    except ValueError:
        return None
    return parsed if f"v{parsed.canonical}" == name else None


def should_prune_update_cache(
    *,
    smoke_test: bool,
    qpa_platform: str | None = None,
    packaged: bool | None = None,
) -> bool:
    """Return True only when automatic post-update cache pruning should run at startup."""
    if smoke_test:
        return False
    is_pkg = is_packaged_app() if packaged is None else bool(packaged)
    if not is_pkg:
        return False
    qpa = (
        (os.environ.get("QT_QPA_PLATFORM", "") if qpa_platform is None else qpa_platform)
        .strip()
        .lower()
    )
    return qpa not in HEADLESS_QPA_PLATFORMS


def _is_stale_release_dir_entry(
    entry: os.DirEntry[str],
    *,
    root: Path,
    current_semver: SemVer,
    keep_semvers: frozenset[SemVer],
) -> Path | None:
    try:
        if _is_symlink_or_junction(entry) or not entry.is_dir(follow_symlinks=False):
            return None
    except OSError:
        return None
    dir_ver = _parse_release_cache_dir_version(entry.name)
    if dir_ver is None or dir_ver in keep_semvers or dir_ver > current_semver:
        return None
    entry_path = Path(entry.path)
    return entry_path if entry_path.parent == root else None


def find_stale_update_cache_dirs(
    *,
    current_version: str | None = None,
    staging_root: Path | None = None,
    keep_versions: Collection[str] = (),
) -> tuple[Path, ...]:
    """Return stale per-release ``v<semver>`` directories in the update cache.

    A directory is stale when its parsed SemVer is less than or equal to
    ``current_version`` and not listed in ``keep_versions``. Non-release cache
    state (``plugins/``, ``plugin-catalog-cache.json``, ``last-apply.log``),
    newer pending release directories, symlinks, and NTFS junctions are never
    returned.
    """
    resolved_ver = nulz.__version__ if current_version is None else current_version
    try:
        current_semver = parse_semver(resolved_ver)
    except ValueError:
        return ()
    if current_semver == _ZERO_SEMVER:
        return ()

    raw_root = default_staging_root() if staging_root is None else Path(staging_root)
    if _is_symlink_or_junction(raw_root) or not raw_root.is_dir():
        return ()
    try:
        root = raw_root.resolve()
    except OSError:
        return ()

    keep_semvers: set[SemVer] = set()
    for raw_keep in keep_versions:
        with contextlib.suppress(ValueError):
            keep_semvers.add(parse_semver(raw_keep))
    frozen_keep = frozenset(keep_semvers)

    stale: list[Path] = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                matched = _is_stale_release_dir_entry(
                    entry,
                    root=root,
                    current_semver=current_semver,
                    keep_semvers=frozen_keep,
                )
                if matched is not None:
                    stale.append(matched)
    except OSError:
        return ()
    stale.sort(key=lambda item: item.name)
    return tuple(stale)


def prune_stale_update_cache(
    *,
    current_version: str | None = None,
    staging_root: Path | None = None,
    keep_versions: Collection[str] = (),
) -> tuple[Path, ...]:
    """Remove stale per-release ``v<semver>`` directories from the ``Updates/`` cache.

    Preserves ``plugins/``, ``plugin-catalog-cache.json``, ``last-apply.log``,
    any newer pending release directories, explicitly kept versions, symlinks,
    and NTFS junctions. Returns the paths that were actually removed.
    """
    candidates = find_stale_update_cache_dirs(
        current_version=current_version,
        staging_root=staging_root,
        keep_versions=keep_versions,
    )
    removed: list[Path] = []
    remaining: list[Path] = []
    for candidate in candidates:
        if _is_symlink_or_junction(candidate) or not candidate.is_dir():
            continue
        _rmtree_force(candidate)
        if not candidate.exists() and not _is_symlink_or_junction(candidate):
            removed.append(candidate)
        else:
            remaining.append(candidate)
    if removed:
        LOG.info(
            "pruned %d stale update cache dir(s): %s",
            len(removed),
            ", ".join(path.name for path in removed),
        )
    if remaining:
        LOG.debug(
            "could not prune %d stale update cache dir(s): %s",
            len(remaining),
            ", ".join(path.name for path in remaining),
        )
    return tuple(removed)


def _validated_macos_prune_dirs(
    prune_cache_dirs: Sequence[Path],
    *,
    protected_paths: Sequence[Path],
) -> tuple[Path, ...]:
    """Filter macOS post-swap cache prune paths strictly to non-symlink ``v<semver>`` dirs."""
    resolved_protected: list[Path] = []
    for raw_protected in protected_paths:
        with contextlib.suppress(OSError):
            resolved_protected.append(Path(raw_protected).resolve())

    validated: list[Path] = []
    seen: set[Path] = set()
    for raw_candidate in prune_cache_dirs:
        candidate = Path(raw_candidate)
        if (
            _is_symlink_or_junction(candidate)
            or _is_symlink_or_junction(candidate.parent)
            or _parse_release_cache_dir_version(candidate.name) is None
        ):
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if _parse_release_cache_dir_version(resolved.name) is None:
            continue
        if any(
            resolved == prot or prot.is_relative_to(resolved) or resolved.is_relative_to(prot)
            for prot in resolved_protected
        ):
            continue
        if resolved not in seen:
            seen.add(resolved)
            validated.append(resolved)
    validated.sort(key=str)
    return tuple(validated)


def _render_macos_prune_lines(
    prune_cache_dirs: Sequence[Path],
    *,
    protected_paths: Sequence[Path],
) -> str:
    blocks: list[str] = []
    for prune_dir in _validated_macos_prune_dirs(prune_cache_dirs, protected_paths=protected_paths):
        quoted_parent = shlex.quote(str(prune_dir.parent))
        quoted_dir = shlex.quote(str(prune_dir))
        blocks.append(
            f"if [ ! -L {quoted_parent} ] && [ -d {quoted_parent} ] "
            f"&& [ ! -L {quoted_dir} ] && [ -d {quoted_dir} ]; then\n"
            f"  chmod -R u+rwX -- {quoted_dir} 2>/dev/null || true\n"
            f"  rm -rf -- {quoted_dir} || true\n"
            "fi\n"
        )
    return "".join(blocks)


def plan_windows_installer_command(
    download: VerifiedDownload,
    *,
    install_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Build Inno Setup command-line arguments for a clean in-place Windows upgrade."""
    installer = Path(download.path).resolve()
    if installer.suffix.lower() != ".exe":
        raise UpdateError(f"expected Windows .exe installer, got {installer.name!r}")
    cmd = [
        str(installer),
        "/SP-",
        "/CLOSEAPPLICATIONS",
        "/NORESTART",
    ]
    if install_dir is not None:
        resolved_dir = Path(install_dir).resolve()
        env = os.environ if environ is None else environ
        pf_candidates = [
            Path(val)
            for key in ("ProgramFiles", "ProgramFiles(x86)", "PROGRAMFILES", "ProgramW6432")
            if (val := env.get(key)) is not None and val != ""
        ]
        user_candidates = [
            Path(val)
            for key in ("LOCALAPPDATA", "USERPROFILE")
            if (val := env.get(key)) is not None and val != ""
        ]
        if any(_path_is_within(resolved_dir, base) for base in pf_candidates):
            cmd.append("/ALLUSERS")
        elif any(_path_is_within(resolved_dir, base) for base in user_candidates):
            cmd.append("/CURRENTUSER")
        cmd.append(f"/DIR={resolved_dir}")
    return cmd


def render_macos_replace_script(  # noqa: PLR0913
    *,
    parent_pid: int,
    staged_app: Path,
    target_app: Path,
    stage_root: Path,
    backup_app: Path | None = None,
    relaunch: bool = True,
    wait_seconds: int = 30,
    path_env: str = "/usr/bin:/bin:/usr/sbin:/sbin",
    log_path: Path | None = None,
    prune_cache_dirs: Sequence[Path] = (),
) -> str:
    """Render an atomic rollback-safe POSIX shell script for macOS ``.app`` replacement."""
    if backup_app is None:
        token = secrets.token_hex(8)
        backup_app = target_app.with_name(
            f".{target_app.stem}.backup.{int(parent_pid)}.{token}{target_app.suffix}"
        )
    polls = max(1, int(wait_seconds) * 2)
    path_line = f"PATH={shlex.quote(path_env)}\nexport PATH\n" if path_env else ""
    log_lines = ""
    if log_path is not None:
        quoted_log = shlex.quote(str(log_path))
        log_lines = (
            f"if [ ! -L {quoted_log} ] && ( : > {quoted_log} ) 2>/dev/null; then\n"
            f"  exec >{quoted_log} 2>&1\n"
            "fi\n"
        )
    protected: list[Path] = [staged_app, target_app, stage_root, backup_app]
    if log_path is not None:
        protected.append(log_path)
    prune_lines = _render_macos_prune_lines(prune_cache_dirs, protected_paths=protected)
    relaunch_line = (
        f"open -n {shlex.quote(str(target_app))} >/dev/null 2>&1 || true\n" if relaunch else ""
    )
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        f"{path_line}"
        f"PARENT_PID={int(parent_pid)}\n"
        f"STAGED={shlex.quote(str(staged_app))}\n"
        f"TARGET={shlex.quote(str(target_app))}\n"
        f"BACKUP={shlex.quote(str(backup_app))}\n"
        f"STAGE_ROOT={shlex.quote(str(stage_root))}\n"
        "cleanup() {\n"
        '  chmod -R u+rwX -- "$STAGE_ROOT" 2>/dev/null || true\n'
        '  rm -rf -- "$STAGE_ROOT" || true\n'
        "}\n"
        "trap cleanup EXIT\n"
        f"{log_lines}"
        "\n"
        "# Wait for the running app process to exit cleanly before swapping bundles.\n"
        "i=0\n"
        f'while [ "$i" -lt {polls} ]; do\n'
        '  if ! kill -0 "$PARENT_PID" 2>/dev/null; then\n'
        "    break\n"
        "  fi\n"
        "  sleep 0.5\n"
        "  i=$((i + 1))\n"
        "done\n"
        'if kill -0 "$PARENT_PID" 2>/dev/null; then\n'
        '  echo "Timed out waiting for parent PID $PARENT_PID to exit." >&2\n'
        "  exit 1\n"
        "fi\n"
        "\n"
        'if [ ! -d "$STAGED" ]; then\n'
        '  echo "Staged bundle missing: $STAGED" >&2\n'
        "  exit 1\n"
        "fi\n"
        'if [ -e "$BACKUP" ] || [ -L "$BACKUP" ]; then\n'
        '  echo "Backup target already exists: $BACKUP" >&2\n'
        "  exit 1\n"
        "fi\n"
        "had_target=0\n"
        'if [ -e "$TARGET" ] || [ -L "$TARGET" ]; then\n'
        "  had_target=1\n"
        '  mv -- "$TARGET" "$BACKUP"\n'
        "fi\n"
        'if ! mv -- "$STAGED" "$TARGET"; then\n'
        '  if [ "$had_target" -eq 1 ] && ( [ -e "$BACKUP" ] || [ -L "$BACKUP" ] ); then\n'
        '    rm -rf -- "$TARGET" || true\n'
        '    mv -- "$BACKUP" "$TARGET" || true\n'
        "  fi\n"
        '  echo "Failed to move staged bundle into place; rolled back." >&2\n'
        "  exit 1\n"
        "fi\n"
        'if [ "$had_target" -eq 1 ]; then\n'
        '  chmod -R u+rwX -- "$BACKUP" 2>/dev/null || true\n'
        '  rm -rf -- "$BACKUP" || true\n'
        "fi\n"
        f"{prune_lines}"
        f"{relaunch_line}"
    )


def _read_installed_bundle_id(target_app: Path) -> str:
    expected_bundle_id = DEFAULT_MACOS_BUNDLE_ID
    current_plist = target_app / "Contents" / "Info.plist"
    if current_plist.is_file() and not current_plist.is_symlink():
        with contextlib.suppress(OSError, ValueError, plistlib.InvalidFileException):
            with current_plist.open("rb") as handle:
                current_info = plistlib.load(handle)
            found_id = str(current_info.get("CFBundleIdentifier") or "").strip()
            if found_id:
                expected_bundle_id = found_id
    return expected_bundle_id


def _extract_macos_zip(
    zip_path: Path,
    extract_dir: Path,
    extractor: Callable[[Path, Path], None] | None,
) -> None:
    if extractor is not None:
        extractor(zip_path, extract_dir)
        return
    cmd = ("ditto", "-x", "-k", str(zip_path), str(extract_dir))
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)  # noqa: S603
    except subprocess.TimeoutExpired as exc:
        raise UpdateError("timed out extracting macOS update archive") from exc
    except OSError as exc:
        raise UpdateError(f"failed to run macOS archive extractor: {exc}") from exc
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise UpdateError(f"failed to extract macOS update archive: {detail}")


def stage_macos_zip_update(  # noqa: PLR0913
    download: VerifiedDownload,
    target_app: Path,
    *,
    parent_pid: int | None = None,
    verify_codesign: bool = True,
    extractor: Callable[[Path, Path], None] | None = None,
    codesign_runner: Callable[[Sequence[str]], None] | None = None,
    relaunch: bool = True,
    log_path: Path | None = None,
    prune_cache_dirs: Sequence[Path] = (),
) -> Path:
    """Verify, extract, validate, and prepare a same-filesystem rollback-safe macOS helper.

    Stages inside ``target_app.parent`` so ``mv`` is an atomic same-filesystem ``rename(2)``.
    Returns the path to the generated executable helper script inside the staging directory.
    """
    resolved_target = Path(target_app).resolve()
    if resolved_target.suffix != ".app":
        raise UpdateError(f"target macOS path is not an .app bundle: {resolved_target}")
    if not os.access(resolved_target.parent, os.W_OK):
        raise UpdateError(
            f"Cannot write to {resolved_target.parent}. Move the app to a writable folder "
            "or install the verified archive manually."
        )

    # Re-verify SHA-256 right before unpacking to close any TOCTOU window.
    verify_file_sha256(download.path, download.sha256)
    bundle_name = validate_macos_zip_archive(download.path)
    expected_bundle_id = _read_installed_bundle_id(resolved_target)

    # Stage in target_app.parent so mv "$STAGED" "$TARGET" is guaranteed same-filesystem rename.
    try:
        stage_root = Path(
            tempfile.mkdtemp(
                prefix=f".{PRODUCT_SLUG}-apply-v{download.release.version}-",
                dir=resolved_target.parent,
            )
        )
    except OSError as exc:
        raise UpdateError(
            f"Cannot create staging directory in {resolved_target.parent}: {exc}"
        ) from exc
    extract_dir = stage_root / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    try:
        _extract_macos_zip(download.path, extract_dir, extractor)
        staged_app = extract_dir / bundle_name
        validate_staged_macos_app(
            staged_app,
            expected_version=download.release.version,
            expected_bundle_id=expected_bundle_id,
            verify_codesign=verify_codesign,
            codesign_runner=codesign_runner,
        )
        script_path = stage_root / "apply_update.sh"
        script_text = render_macos_replace_script(
            parent_pid=os.getpid() if parent_pid is None else int(parent_pid),
            staged_app=staged_app,
            target_app=resolved_target,
            stage_root=stage_root,
            relaunch=relaunch,
            log_path=log_path,
            prune_cache_dirs=prune_cache_dirs,
        )
        script_path.write_text(script_text, encoding="utf-8")
        script_path.chmod(0o700)
    except Exception:
        _rmtree_force(stage_root)
        raise
    else:
        return script_path


@dataclass(frozen=True)
class LaunchInstallResult:
    """Outcome of handing off a verified update package to the OS installer/helper."""

    should_quit: bool
    message: str
    command: tuple[str, ...] = ()


@dataclass(frozen=True)
class PreparedUpdate:
    """Verified, staged update ready to execute immediately after close-guards succeed."""

    download: VerifiedDownload
    command: tuple[str, ...]
    should_quit: bool
    message: str
    spawn_kwargs: Mapping[str, Any]
    cleanup_dir: Path | None = None

    def cleanup(self) -> None:
        if self.cleanup_dir is not None:
            _rmtree_force(self.cleanup_dir)


def _prepare_windows_update(
    download: VerifiedDownload,
    *,
    is_pkg: bool,
    executable: Path | None,
) -> PreparedUpdate:
    if not is_pkg:
        return PreparedUpdate(
            download=download,
            command=("explorer.exe", f"/select,{Path(download.path).resolve()}"),
            should_quit=False,
            message=(
                f"Verified installer saved to {download.path}. "
                "Running from source, so automatic installation was skipped."
            ),
            spawn_kwargs={"close_fds": True},
        )
    install_dir = current_windows_install_dir(executable=executable)
    cmd = tuple(plan_windows_installer_command(download, install_dir=install_dir))
    creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    return PreparedUpdate(
        download=download,
        command=cmd,
        should_quit=True,
        message=f"Launched {download.asset.name}. Closing {PRODUCT_NAME} to complete the upgrade.",
        spawn_kwargs={"close_fds": True, "creationflags": creationflags},
    )


def _prepare_macos_update(
    download: VerifiedDownload,
    *,
    is_pkg: bool,
    executable: Path | None,
) -> PreparedUpdate:
    suffix = download.path.suffix.lower()
    if suffix == ".dmg":
        return PreparedUpdate(
            download=download,
            command=("open", str(download.path)),
            should_quit=False,
            message=(
                f"Opened verified disk image {download.asset.name}. "
                "Drag the app into Applications to update."
            ),
            spawn_kwargs={"close_fds": True, "start_new_session": True},
        )
    if suffix != ".zip":
        raise UpdateError(f"unsupported macOS update artifact type: {download.asset.name!r}")
    target_bundle = current_macos_app_bundle(executable=executable) if is_pkg else None
    if target_bundle is None:
        return PreparedUpdate(
            download=download,
            command=("open", "-R", str(download.path)),
            should_quit=False,
            message=(
                f"Verified archive saved to {download.path}. "
                "Running from source, so automatic bundle replacement was skipped."
            ),
            spawn_kwargs={"close_fds": True, "start_new_session": True},
        )
    apply_log: Path | None = None
    prune_dirs: tuple[Path, ...] = ()
    with contextlib.suppress(UpdateError, OSError):
        log_root = default_staging_root()
        _ensure_private_dir(log_root)
        apply_log = log_root / "last-apply.log"
        if _path_is_within(download.path, log_root):
            prune_dirs = find_stale_update_cache_dirs(
                current_version=download.release.version,
                staging_root=log_root,
            )
    script_path = stage_macos_zip_update(
        download,
        target_bundle,
        log_path=apply_log,
        prune_cache_dirs=prune_dirs,
    )
    return PreparedUpdate(
        download=download,
        command=("/bin/sh", str(script_path)),
        should_quit=True,
        message=(
            f"Staged v{download.release.version}. "
            f"Closing {PRODUCT_NAME} to swap the application bundle."
        ),
        spawn_kwargs={
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
            "start_new_session": True,
        },
        cleanup_dir=script_path.parent,
    )


def prepare_verified_update(
    download: VerifiedDownload,
    *,
    safety: InstallSafetyState,
    sys_platform: str | None = None,
    packaged: bool | None = None,
    executable: Path | None = None,
) -> PreparedUpdate:
    """Re-verify SHA-256, enforce safety gates, and prepare/stage the launch command.

    Does NOT spawn any external process yet so GUI close-guards can confirm unsaved
    work before any installer or bundle-swap timer starts.
    """
    blockers = check_install_safety(safety)
    if blockers:
        raise UnsafeInstallError(" ".join(blockers))

    # Mandatory fail-closed re-verification right before staging/execution.
    verify_file_sha256(download.path, download.sha256)

    plat = (sys.platform if sys_platform is None else sys_platform).lower()
    is_pkg = is_packaged_app() if packaged is None else bool(packaged)

    if plat.startswith("win"):
        return _prepare_windows_update(download, is_pkg=is_pkg, executable=executable)
    if plat == "darwin":
        return _prepare_macos_update(download, is_pkg=is_pkg, executable=executable)
    if plat.startswith("linux") and not is_pkg:
        return PreparedUpdate(
            download=download,
            command=("xdg-open", str(Path(download.path).resolve().parent)),
            should_quit=False,
            message=f"Verified package saved to {download.path}.",
            spawn_kwargs={"close_fds": True, "start_new_session": True},
        )
    raise UpdateError(f"automatic installation is not supported on platform {plat!r}")


def execute_prepared_update(
    prepared: PreparedUpdate,
    *,
    safety: InstallSafetyState,
    popen_fn: Callable[..., Any] | None = None,
) -> LaunchInstallResult:
    """Spawn a previously prepared update after re-checking safety gates and SHA-256."""
    blockers = check_install_safety(safety)
    if blockers:
        prepared.cleanup()
        raise UnsafeInstallError(" ".join(blockers))
    try:
        verify_file_sha256(prepared.download.path, prepared.download.sha256)
        spawn = subprocess.Popen if popen_fn is None else popen_fn
        spawn(list(prepared.command), **dict(prepared.spawn_kwargs))
    except Exception:
        prepared.cleanup()
        raise
    return LaunchInstallResult(
        should_quit=prepared.should_quit,
        message=prepared.message,
        command=prepared.command,
    )


def launch_verified_update(  # noqa: PLR0913
    download: VerifiedDownload,
    *,
    safety: InstallSafetyState,
    sys_platform: str | None = None,
    packaged: bool | None = None,
    executable: Path | None = None,
    popen_fn: Callable[..., Any] | None = None,
) -> LaunchInstallResult:
    """Re-verify SHA-256, enforce safety gates, and launch the platform updater."""
    prepared = prepare_verified_update(
        download,
        safety=safety,
        sys_platform=sys_platform,
        packaged=packaged,
        executable=executable,
    )
    return execute_prepared_update(prepared, safety=safety, popen_fn=popen_fn)
