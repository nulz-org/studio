"""Filesystem path normalization and case-sensitivity matching helpers for ROM sessions."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def resolve_path(path: Path | str) -> Path | None:
    """Expand ``~`` and resolve ``path``, returning ``None`` on OS/symlink errors."""
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return None


def _nearest_existing_ancestor(path: Path) -> tuple[Path | None, tuple[str, ...]]:
    cur = path
    tail: list[str] = []
    while True:
        try:
            if cur.exists():
                return cur, tuple(reversed(tail))
        except OSError:
            return None, ()
        parent = cur.parent
        if parent == cur:
            return None, ()
        tail.append(cur.name)
        cur = parent


def _probe_case_insensitive_name(candidate: Path) -> bool | None:
    name = candidate.name
    swapped = name.swapcase()
    if swapped == name:
        return None
    other = candidate.with_name(swapped)
    try:
        return other.exists() and candidate.samefile(other)
    except OSError:
        return None


def _probe_ancestors_case_insensitive(probe_dir: Path, dir_dev: int) -> bool | None:
    cur = probe_dir
    while cur != cur.parent:
        parent = cur.parent
        try:
            if parent.stat().st_dev != dir_dev:
                return None
        except OSError:
            return None
        verdict = _probe_case_insensitive_name(cur)
        if verdict is not None:
            return verdict
        cur = parent
    return None


def _probe_children_case_insensitive(probe_dir: Path) -> bool | None:
    try:
        with os.scandir(probe_dir) as entries:
            for idx, entry in enumerate(entries):
                if idx >= 64:
                    break
                if entry.is_symlink():
                    continue
                verdict = _probe_case_insensitive_name(Path(entry.path))
                if verdict is not None:
                    return verdict
    except OSError:
        return None
    return None


def is_case_insensitive_dir(directory: Path) -> bool:
    """Detect whether ``directory`` resides on a case-insensitive volume without creating files."""
    probe_dir = directory if directory.is_dir() else directory.parent
    try:
        dir_dev = probe_dir.stat().st_dev
    except OSError:
        return sys.platform == "win32"

    verdict = _probe_ancestors_case_insensitive(probe_dir, dir_dev)
    if verdict is None:
        verdict = _probe_children_case_insensitive(probe_dir)
    return verdict if verdict is not None else (sys.platform == "win32")


def _same_existing_path(a: Path, b: Path) -> bool:
    try:
        return a.exists() and b.exists() and a.samefile(b)
    except OSError:
        return False


def paths_equal(resolved_a: Path, resolved_b: Path) -> bool:
    """Return True when two resolved paths refer to the same file, even if not yet created."""
    if resolved_a == resolved_b or _same_existing_path(resolved_a, resolved_b):
        return True
    anc_a, tail_a = _nearest_existing_ancestor(resolved_a)
    anc_b, tail_b = _nearest_existing_ancestor(resolved_b)
    if anc_a is None or anc_b is None or len(tail_a) != len(tail_b):
        return False
    if anc_a != anc_b and not _same_existing_path(anc_a, anc_b):
        return False
    if tail_a == tail_b:
        return True
    if all(pa.casefold() == pb.casefold() for pa, pb in zip(tail_a, tail_b, strict=True)):
        return is_case_insensitive_dir(anc_a)
    return False
