"""Runtime version resolution for nulz studio.

Resolution order:
- Packaged (frozen) builds (``sys.frozen``): baked ``_version.txt`` bundled inside the
  application, falling back to ``DEFAULT_DEV_VERSION`` (``"0.0.0"``). Environment overrides
  and git metadata are ignored to keep packaged builds fail-closed and deterministic.
- Source / dev checkouts:
  1. ``NULZ_VERSION`` environment variable (used by CI and local release packaging).
  2. Baked ``nulz/_version.txt`` (e.g. installed wheel without ``.git``).
  3. Nearest ``v*.*.*`` SemVer git tag when running from a git checkout.
  4. Fallback ``DEFAULT_DEV_VERSION`` (``"0.0.0"``).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_DEV_VERSION = "0.0.0"

SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_GIT_DESCRIBE_RE = re.compile(r"^v(.+)-(\d+)-g([0-9a-fA-F]+)$")
_GIT_REPO_ENV_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }
)


def normalize_semver(raw: str) -> str | None:
    """Return a validated SemVer 2.0.0 string (stripping one leading 'v'), or None."""
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned[0] in ("v", "V") and cleaned[1].isdigit():
        cleaned = cleaned[1:]
    match = SEMVER_RE.fullmatch(cleaned)
    if match is None:
        return None
    pre_raw = match.group(4) or ""
    if pre_raw:
        for ident in pre_raw.split("."):
            if ident.isdigit() and len(ident) > 1 and ident.startswith("0"):
                return None
    return cleaned


def _baked_version_candidates() -> tuple[Path, ...]:
    paths: list[Path] = [Path(__file__).resolve().with_name("_version.txt")]
    meipass = getattr(sys, "_MEIPASS", None)
    if isinstance(meipass, str) and meipass:
        candidate = Path(meipass) / "nulz" / "_version.txt"
        if candidate not in paths:
            paths.append(candidate)
    return tuple(paths)


def read_baked_version(candidates: tuple[Path, ...] | None = None) -> str | None:
    """Read a baked SemVer string from ``nulz/_version.txt`` if present."""
    for path in candidates if candidates is not None else _baked_version_candidates():
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            normalized = normalize_semver(stripped)
            if normalized is not None:
                return normalized
            break
    return None


def read_env_version() -> str | None:
    """Read a SemVer override from ``NULZ_VERSION`` if set and valid."""
    raw = os.environ.get("NULZ_VERSION", "").strip()
    if not raw:
        return None
    return normalize_semver(raw)


def parse_git_describe(output: str) -> str | None:
    """Convert ``git describe --tags --match 'v[0-9]*.[0-9]*.[0-9]*' --long`` to SemVer 2.0.0."""
    match = _GIT_DESCRIBE_RE.fullmatch(output.strip())
    if match is None:
        return None
    tag_ver = normalize_semver(match.group(1))
    if tag_ver is None:
        return None
    distance = int(match.group(2))
    if distance == 0:
        return tag_ver
    sep = "." if "+" in tag_ver else "+"
    return f"{tag_ver}{sep}dev.{distance}"


def read_git_version(repo_root: Path | None = None) -> str | None:
    """Resolve the current checkout's SemVer from the nearest ``v*.*.*`` git tag."""
    if getattr(sys, "frozen", False):
        return None
    root = repo_root if repo_root is not None else Path(__file__).resolve().parents[1]
    if not (root / ".git").exists():
        return None
    git_exe = shutil.which("git")
    if git_exe is None:
        return None
    clean_env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_ENV_VARS}
    try:
        completed = subprocess.run(  # noqa: S603
            [
                git_exe,
                "describe",
                "--tags",
                "--match",
                "v[0-9]*.[0-9]*.[0-9]*",
                "--long",
                "--abbrev=7",
            ],
            cwd=root,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return parse_git_describe(completed.stdout)


def resolve_version(*, repo_root: Path | None = None) -> str:
    """Resolve the active SemVer 2.0.0 version for ``nulz.__version__``."""
    if getattr(sys, "frozen", False):
        baked = read_baked_version()
        return baked if baked is not None else DEFAULT_DEV_VERSION
    env_ver = read_env_version()
    if env_ver is not None:
        return env_ver
    baked = read_baked_version()
    if baked is not None:
        return baked
    git_ver = read_git_version(repo_root=repo_root)
    if git_ver is not None:
        return git_ver
    return DEFAULT_DEV_VERSION


__all__ = [
    "DEFAULT_DEV_VERSION",
    "SEMVER_RE",
    "normalize_semver",
    "parse_git_describe",
    "read_baked_version",
    "read_env_version",
    "read_git_version",
    "resolve_version",
]
