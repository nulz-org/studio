"""Startup recovery for orphaned atomic plugin swap backups."""

from __future__ import annotations

import logging
import zipfile
from typing import TYPE_CHECKING

from nulz.plugins.host_discovery import read_dir_manifest, read_zip_manifest
from nulz.plugins.host_loader import _assert_no_symlinks_in_dir

if TYPE_CHECKING:
    from pathlib import Path

_logger = logging.getLogger(__name__)

_BACKUP_DIR_PREFIXES: tuple[str, ...] = (".plugin_backup_", ".plugin_alt_backup_")


def _inspect_backup_plugin_id(entry: Path) -> str | None:
    if entry.is_symlink():
        return None
    try:
        if entry.is_dir():
            _assert_no_symlinks_in_dir(entry)
            manifest_path = entry / "plugin.toml"
            if not manifest_path.is_file():
                return None
            manifest, _ep, _fid = read_dir_manifest(
                manifest_path,
                source=f"backup:{entry.name}",
                default_fail_id=entry.name,
            )
            return manifest.plugin_id
        if entry.is_file() and (entry.suffix.lower() == ".zip" or zipfile.is_zipfile(entry)):
            manifest, _ep, _fid = read_zip_manifest(
                entry,
                source=f"backup:{entry.name}",
                default_fail_id=entry.name,
            )
            return manifest.plugin_id
    except Exception:
        _logger.debug("Ignoring invalid plugin backup candidate %s", entry, exc_info=True)
    return None


def _collect_backup_candidates(plugin_dir: Path) -> dict[str, list[tuple[float, Path]]]:
    candidates_by_pid: dict[str, list[tuple[float, Path]]] = {}
    for item in plugin_dir.iterdir():
        if not item.name.startswith(_BACKUP_DIR_PREFIXES) or item.is_symlink():
            continue
        pid = _inspect_backup_plugin_id(item)
        if pid is None or not pid:
            continue
        expected_prefixes = (f".plugin_backup_{pid}_", f".plugin_alt_backup_{pid}_")
        if not item.name.startswith(expected_prefixes):
            continue
        try:
            mtime = item.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates_by_pid.setdefault(pid, []).append((mtime, item))
    return candidates_by_pid


def _restore_newest_backup(
    plugin_dir: Path,
    pid: str,
    entries: list[tuple[float, Path]],
) -> bool:
    dir_target = plugin_dir / pid
    zip_target = plugin_dir / f"{pid}.zip"
    if (
        dir_target.exists()
        or dir_target.is_symlink()
        or zip_target.exists()
        or zip_target.is_symlink()
    ):
        return False
    entries.sort(key=lambda pair: (pair[0], pair[1].name), reverse=True)
    for _mtime, backup_path in entries:
        target = zip_target if backup_path.is_file() else dir_target
        if target.parent != plugin_dir:
            continue
        try:
            backup_path.rename(target)
        except OSError:
            _logger.warning(
                "Failed to restore orphaned plugin backup %s -> %s",
                backup_path,
                target,
                exc_info=True,
            )
            continue
        _logger.warning("Recovered interrupted plugin swap for %s from %s", pid, backup_path.name)
        return True
    return False


def recover_interrupted_plugin_swaps(plugin_dir: Path) -> list[str]:
    """Restore orphaned ``.plugin_backup_*`` entries when the target plugin path is missing.

    Never deletes existing backup entries while the target path exists (which may belong to
    an in-flight two-phase ``PluginApplyTransaction`` awaiting live-reload confirmation).
    """
    if not plugin_dir.is_dir() or plugin_dir.is_symlink():
        return []
    candidates_by_pid = _collect_backup_candidates(plugin_dir)
    return [
        pid
        for pid, entries in sorted(candidates_by_pid.items())
        if _restore_newest_backup(plugin_dir, pid, entries)
    ]


__all__ = [
    "recover_interrupted_plugin_swaps",
]
