"""macOS release zip archive, extracted tree, Info.plist, and codesign validation."""

from __future__ import annotations

import contextlib
import os
import plistlib
import shutil
import stat
import subprocess
import unicodedata
import zipfile
import zlib
from pathlib import Path
from typing import TYPE_CHECKING

from nulz._updater_types import (
    MAX_SYMLINK_DEPTH,
    MAX_SYMLINK_TARGET_BYTES,
    MAX_ZIP_ENTRIES,
    MAX_ZIP_UNCOMPRESSED_BYTES,
    UpdateError,
    versions_equal,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence


def _norm_zip_segment(segment: str) -> str:
    """Normalize a path segment for case-insensitive and Unicode NFD/NFC collision checks."""
    return unicodedata.normalize("NFD", segment).casefold()


def _norm_zip_parts(parts: Sequence[str]) -> tuple[str, ...]:
    return tuple(_norm_zip_segment(part) for part in parts)


_FILE_ATTRIBUTE_REPARSE_POINT = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))
_IO_REPARSE_TAG_MOUNT_POINT = int(getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003))


def _is_symlink_or_junction(path_or_entry: Path | os.DirEntry[str]) -> bool:
    """Return True for POSIX/Windows symlinks and Windows NTFS directory junctions."""
    try:
        if path_or_entry.is_symlink():
            return True
        st = (
            path_or_entry.lstat()
            if isinstance(path_or_entry, Path)
            else path_or_entry.stat(follow_symlinks=False)
        )
    except OSError:
        return False
    file_attrs = int(getattr(st, "st_file_attributes", 0) or 0)
    reparse_tag = int(getattr(st, "st_reparse_tag", 0) or 0)
    return bool(
        (file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT) and reparse_tag == _IO_REPARSE_TAG_MOUNT_POINT
    )


def _unlock_tree_permissions(root: Path, *, is_windows: bool | None = None) -> None:
    win = (os.name == "nt") if is_windows is None else bool(is_windows)
    dir_mode = stat.S_IWRITE if win else 0o700
    file_mode = stat.S_IWRITE if win else 0o600
    stack: list[Path] = [root]
    while stack:
        cur = stack.pop()
        if _is_symlink_or_junction(cur):
            continue
        with contextlib.suppress(OSError):
            cur.chmod(dir_mode)
        try:
            with os.scandir(cur) as entries:
                for entry in entries:
                    with contextlib.suppress(OSError):
                        if _is_symlink_or_junction(entry):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            Path(entry.path).chmod(file_mode)
        except OSError:
            pass


def _rmtree_force(path: Path) -> None:
    """Remove a directory tree strictly inside ``path``, unlocking restrictive modes first."""
    is_link = _is_symlink_or_junction(path)
    if not path.exists() and not is_link:
        return
    if is_link:
        with contextlib.suppress(OSError):
            if path.is_symlink():
                path.unlink()
            else:
                path.rmdir()
        return
    if path.is_file():
        with contextlib.suppress(OSError):
            path.chmod(stat.S_IWRITE if os.name == "nt" else 0o600)
            path.unlink()
        return
    _unlock_tree_permissions(path)
    shutil.rmtree(path, ignore_errors=True)


def _resolve_virtual_path(
    norm_path_parts: tuple[str, ...],
    symlinks: Mapping[tuple[str, ...], str],
    norm_bundle_name: str,
) -> tuple[str, ...]:
    """Iteratively resolve a virtual path inside ``norm_bundle_name`` following ``symlinks``."""
    queue = list(norm_path_parts)
    resolved: list[str] = []
    hops = 0
    while queue:
        part = queue.pop(0)
        if not part or part == ".":
            continue
        if part == "..":
            if len(resolved) <= 1:
                raise UpdateError("symlink chain escapes .app bundle in macOS archive")
            resolved.pop()
            continue
        resolved.append(_norm_zip_segment(part))
        cur_tuple = tuple(resolved)
        if cur_tuple in symlinks:
            hops += 1
            if hops > MAX_SYMLINK_DEPTH:
                raise UpdateError("symlink loop or excessive depth in macOS archive")
            target_raw = symlinks[cur_tuple]
            if (
                not target_raw
                or "\x00" in target_raw
                or target_raw.startswith("/")
                or "\\" in target_raw
            ):
                raise UpdateError(f"unsafe symlink target in macOS archive: {target_raw!r}")
            resolved.pop()
            target_parts = [seg for seg in target_raw.split("/") if seg != ""]
            queue = target_parts + queue
    if not resolved or resolved[0] != norm_bundle_name:
        raise UpdateError("symlink target escapes .app bundle in macOS archive")
    return tuple(resolved)


def _validate_zip_entry_mode_and_parts(info: zipfile.ZipInfo) -> tuple[tuple[str, ...], int]:
    name = info.filename
    if not name or "\x00" in name or name.startswith("/") or "\\" in name:
        raise UpdateError(f"unsafe path in macOS archive: {name!r}")
    mode = info.external_attr >> 16
    file_type = stat.S_IFMT(mode)
    is_trailing_dir = name.endswith("/")
    if file_type not in (0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
        raise UpdateError(f"disallowed special file type in macOS archive: {name!r}")
    if (mode & 0o7000) != 0:
        raise UpdateError(f"disallowed setuid/setgid/sticky mode in macOS archive: {name!r}")
    if (file_type == stat.S_IFDIR or (is_trailing_dir and mode != 0)) and (mode & 0o700) != 0o700:
        raise UpdateError(f"unreadable directory mode in macOS archive: {name!r}")
    if is_trailing_dir and file_type not in (0, stat.S_IFDIR):
        raise UpdateError(f"non-directory entry has trailing slash in macOS archive: {name!r}")
    raw_path = name[:-1] if is_trailing_dir else name
    if not raw_path:
        raise UpdateError(f"unsafe path in macOS archive: {name!r}")
    parts = tuple(raw_path.split("/"))
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise UpdateError(f"unsafe relative component in macOS archive: {name!r}")
    if not parts[0].endswith(".app"):
        raise UpdateError(
            f"unexpected top-level entry {parts[0]!r} in macOS archive (expected .app bundle)"
        )
    if len(parts) == 1 and file_type not in (0, stat.S_IFDIR):
        raise UpdateError("top-level .app entry in macOS archive must be a directory")
    return parts, mode


def _read_zip_symlink_target(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    with archive.open(info, "r") as stream:
        raw_target = stream.read(MAX_SYMLINK_TARGET_BYTES + 1)
    if len(raw_target) > MAX_SYMLINK_TARGET_BYTES:
        raise UpdateError(
            f"symlink target exceeds maximum length in macOS archive: {info.filename!r}"
        )
    target_raw = raw_target.decode("utf-8", errors="strict")
    if not target_raw or "\x00" in target_raw or target_raw.startswith("/") or "\\" in target_raw:
        raise UpdateError(
            f"unsafe symlink target in macOS archive: {info.filename!r} -> {target_raw!r}"
        )
    return target_raw


def _scan_macos_zip(
    zip_path: Path,
) -> tuple[
    str,
    list[tuple[tuple[str, ...], tuple[str, ...]]],
    dict[tuple[str, ...], str],
]:
    top_bundles: set[str] = set()
    top_bundles_norm: set[str] = set()
    seen_norm: set[tuple[str, ...]] = set()
    entry_norm_parts_list: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    symlinks: dict[tuple[str, ...], str] = {}
    total_uncompressed = 0
    entry_count = 0

    with zipfile.ZipFile(zip_path, "r") as archive:
        for info in archive.infolist():
            entry_count += 1
            if entry_count > MAX_ZIP_ENTRIES:
                raise UpdateError("macOS update archive contains too many entries")
            parts, mode = _validate_zip_entry_mode_and_parts(info)
            top_bundles.add(parts[0])
            top_bundles_norm.add(_norm_zip_segment(parts[0]))
            if len(top_bundles) > 1 or len(top_bundles_norm) > 1:
                raise UpdateError("macOS update archive must contain exactly one .app bundle")
            norm_parts = _norm_zip_parts(parts)
            if norm_parts in seen_norm:
                raise UpdateError(
                    f"duplicate or case-colliding path in macOS archive: {info.filename!r}"
                )
            seen_norm.add(norm_parts)
            total_uncompressed += max(0, int(info.file_size))
            if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise UpdateError("macOS update archive exceeds uncompressed size limit")
            entry_norm_parts_list.append((parts, norm_parts))
            if stat.S_ISLNK(mode):
                symlinks[norm_parts] = _read_zip_symlink_target(archive, info)

    if len(top_bundles) != 1:
        raise UpdateError("macOS update archive does not contain an .app bundle")
    return next(iter(top_bundles)), entry_norm_parts_list, symlinks


def validate_macos_zip_archive(zip_path: Path) -> str:
    """Validate a macOS release ``.zip`` against zip-slip, symlink chains, duplicates, and bombs.

    Returns the top-level ``<AppName>.app`` bundle directory name inside the archive.
    """
    resolved_zip = Path(zip_path)
    if resolved_zip.is_symlink() or not resolved_zip.is_file():
        raise UpdateError(f"macOS archive does not exist or is a symlink: {resolved_zip}")

    try:
        bundle_name, entry_norm_parts_list, symlinks = _scan_macos_zip(resolved_zip)
    except UpdateError:
        raise
    except (
        zipfile.BadZipFile,
        zlib.error,
        UnicodeDecodeError,
        EOFError,
        OSError,
        RuntimeError,
        NotImplementedError,
    ) as exc:
        raise UpdateError(f"corrupt or unreadable macOS update archive: {exc}") from exc

    norm_bundle_name = _norm_zip_segment(bundle_name)
    for raw_parts, norm_parts in entry_norm_parts_list:
        for depth in range(1, len(norm_parts)):
            prefix = norm_parts[:depth]
            if prefix in symlinks:
                raise UpdateError(
                    f"macOS archive entry traverses through symlink {'/'.join(raw_parts[:depth])!r}"
                    f": {'/'.join(raw_parts)!r}"
                )

    for link_norm_parts in symlinks:
        _resolve_virtual_path(link_norm_parts, symlinks, norm_bundle_name)

    return bundle_name


def _validate_extracted_item(staged_app: Path, item: Path) -> int:
    try:
        st = item.lstat()
    except OSError as exc:
        raise UpdateError(f"failed to inspect extracted bundle entry {item}: {exc}") from exc
    mode = st.st_mode
    if (mode & 0o6000) != 0:
        raise UpdateError(f"extracted macOS bundle contains setuid/setgid entry: {item}")
    if stat.S_ISLNK(mode):
        try:
            raw_target = str(item.readlink())
        except OSError as exc:
            raise UpdateError(f"failed to read extracted symlink {item}: {exc}") from exc
        if raw_target.startswith("/") or "\x00" in raw_target:
            raise UpdateError(f"extracted symlink has unsafe target: {item} -> {raw_target!r}")
        try:
            resolved = item.resolve()
        except (RuntimeError, OSError) as exc:
            raise UpdateError(
                f"extracted symlink loop or invalid target: {item} -> {raw_target!r}"
            ) from exc
        try:
            resolved.relative_to(staged_app)
        except ValueError as exc:
            raise UpdateError(
                f"extracted symlink escapes .app bundle: {item} -> {raw_target!r}"
            ) from exc
        return 0
    if stat.S_ISREG(mode):
        return st.st_size
    if not stat.S_ISDIR(mode):
        raise UpdateError(f"extracted macOS bundle contains special file: {item}")
    return 0


def _validate_extracted_tree(staged_app: Path) -> None:
    """Post-extraction audit: enforce size/entry limits, file types, modes, symlink confinement."""
    if staged_app.is_symlink() or not staged_app.is_dir():
        raise UpdateError(f"extracted macOS bundle is not a regular directory: {staged_app}")

    def _on_walk_error(exc: OSError) -> None:
        raise UpdateError(f"failed to inspect extracted macOS bundle directory: {exc}") from exc

    entry_count = 0
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(
        staged_app,
        followlinks=False,
        onerror=_on_walk_error,
    ):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry_count += 1
            if entry_count > MAX_ZIP_ENTRIES:
                raise UpdateError("extracted macOS bundle exceeds entry limit")
            total_bytes += _validate_extracted_item(staged_app, base / name)
            if total_bytes > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise UpdateError("extracted macOS bundle exceeds uncompressed size limit")


def _verify_macos_codesign(
    staged_app: Path,
    codesign_runner: Callable[[Sequence[str]], None] | None,
) -> None:
    cmd = ("codesign", "--verify", "--deep", "--strict", str(staged_app))
    if codesign_runner is not None:
        codesign_runner(cmd)
        return
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603
    except subprocess.TimeoutExpired as exc:
        raise UpdateError("codesign verification timed out for staged app") from exc
    except OSError as exc:
        raise UpdateError(f"failed to run codesign verification: {exc}") from exc
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise UpdateError(f"codesign verification failed for staged app: {detail}")


def _validate_staged_executable(resolved_app: Path, exec_name: str) -> None:
    if not exec_name or "/" in exec_name or "\\" in exec_name or exec_name in {".", ".."}:
        raise UpdateError(f"invalid CFBundleExecutable in staged Info.plist: {exec_name!r}")
    raw_exec = resolved_app / "Contents" / "MacOS" / exec_name
    if raw_exec.is_symlink():
        raise UpdateError("staged CFBundleExecutable must not be a symlink")
    executable = raw_exec.resolve()
    try:
        executable.relative_to(resolved_app)
    except ValueError as exc:
        raise UpdateError("staged CFBundleExecutable escapes .app bundle") from exc
    if not executable.is_file():
        raise UpdateError(f"staged bundle executable is missing: {executable}")
    if not os.access(executable, os.X_OK):
        raise UpdateError(f"staged bundle executable is not executable: {executable}")


def validate_staged_macos_app(
    staged_app: Path,
    *,
    expected_version: str,
    expected_bundle_id: str | None = None,
    verify_codesign: bool = True,
    codesign_runner: Callable[[Sequence[str]], None] | None = None,
) -> Path:
    """Validate an extracted macOS ``.app`` bundle's tree, Info.plist, executable, and signature."""
    raw_app = Path(staged_app)
    if raw_app.is_symlink() or not raw_app.is_dir():
        raise UpdateError(f"staged macOS bundle is missing or not a directory: {raw_app}")
    resolved_app = raw_app.resolve()
    _validate_extracted_tree(resolved_app)

    info_path = resolved_app / "Contents" / "Info.plist"
    if not info_path.is_file() or info_path.is_symlink():
        raise UpdateError(f"staged macOS bundle is missing Contents/Info.plist: {resolved_app}")
    try:
        with info_path.open("rb") as handle:
            info = plistlib.load(handle)
    except Exception as exc:
        raise UpdateError(f"failed to parse staged Info.plist: {exc}") from exc

    bundle_id = str(info.get("CFBundleIdentifier") or "").strip()
    if expected_bundle_id is not None and expected_bundle_id not in ("", bundle_id):
        raise UpdateError(
            f"staged bundle identifier {bundle_id!r} does not match installed "
            f"{expected_bundle_id!r}"
        )
    bundle_ver = str(info.get("CFBundleShortVersionString") or "").strip()
    if not versions_equal(bundle_ver, expected_version):
        raise UpdateError(
            f"staged bundle version {bundle_ver!r} does not match expected {expected_version!r}"
        )
    _validate_staged_executable(resolved_app, str(info.get("CFBundleExecutable") or "").strip())
    if verify_codesign:
        _verify_macos_codesign(resolved_app, codesign_runner)
    return resolved_app
