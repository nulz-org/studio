"""Resolve, auto-increment, and validate SemVer release tags without editing tracked files."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nulz._updater_types import SemVer, parse_semver  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Sequence

BUMP_MODES: tuple[str, ...] = ("rc", "patch", "minor", "major")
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


@dataclass(frozen=True)
class ReleaseMeta:
    """Resolved SemVer release metadata for CI workflows."""

    version: str
    tag: str
    prerelease: bool


def validate_release_version(raw: str) -> SemVer:
    """Parse a release version/tag, rejecting build metadata and non-SemVer strings."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("release version must be non-empty")
    parsed = parse_semver(cleaned)
    if parsed.build:
        raise ValueError(f"release tag/version must not include build metadata: {raw!r}")
    return parsed


def _run_git(args: Sequence[str], *, repo_root: Path) -> subprocess.CompletedProcess[str]:
    git_exe = shutil.which("git")
    if git_exe is None:
        raise RuntimeError("git executable not found on PATH")
    clean_env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_ENV_VARS}
    return subprocess.run(
        [git_exe, *args],
        cwd=repo_root,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )


def list_semver_tags(repo_root: Path = ROOT) -> list[tuple[str, SemVer]]:
    """Return all valid ``v<semver>`` tags in ``repo_root`` (excluding build metadata)."""
    completed = _run_git(["tag", "-l", "v*"], repo_root=repo_root)
    if completed.returncode != 0:
        raise RuntimeError(f"git tag failed: {completed.stderr.strip()}")
    tags: list[tuple[str, SemVer]] = []
    for line in completed.stdout.splitlines():
        tag = line.strip()
        if not tag or not tag.startswith("v"):
            continue
        try:
            ver = validate_release_version(tag)
        except ValueError:
            continue
        if tag == f"v{ver.canonical}":
            tags.append((tag, ver))
    return tags


def _bump_rc(latest: SemVer) -> str:
    if (
        len(latest.prerelease) == 2
        and latest.prerelease[0] == "rc"
        and latest.prerelease[1].isdigit()
    ):
        next_rc = int(latest.prerelease[1]) + 1
        return f"{latest.major}.{latest.minor}.{latest.patch}-rc.{next_rc}"
    if latest.is_prerelease:
        candidate = f"{latest.major}.{latest.minor}.{latest.patch}-rc.1"
        if parse_semver(candidate) > latest:
            return candidate
    return f"{latest.major}.{latest.minor}.{latest.patch + 1}-rc.1"


def compute_bumped_version(latest: SemVer | None, bump: str) -> str:
    """Compute the next strictly newer SemVer string from ``latest`` and ``bump``."""
    mode = bump.strip().lower()
    if mode not in BUMP_MODES:
        raise ValueError(f"unsupported bump mode {bump!r}; expected one of {', '.join(BUMP_MODES)}")
    if latest is None:
        defaults = {
            "rc": "1.0.0-rc.1",
            "patch": "0.0.1",
            "minor": "0.1.0",
            "major": "1.0.0",
        }
        return defaults[mode]
    if mode == "rc":
        return _bump_rc(latest)
    if mode == "patch":
        patch_num = latest.patch if latest.is_prerelease else latest.patch + 1
        return f"{latest.major}.{latest.minor}.{patch_num}"
    if mode == "minor":
        return f"{latest.major}.{latest.minor + 1}.0"
    return f"{latest.major + 1}.0.0"


def _existing_tag_commit(tag: str, *, repo_root: Path) -> str:
    completed = _run_git(
        ["rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"],
        repo_root=repo_root,
    )
    if completed.returncode != 0:
        return ""
    return completed.stdout.strip()


def resolve_release_metadata(  # noqa: PLR0913
    *,
    ref_type: str = "",
    ref_name: str = "",
    input_tag: str = "",
    bump: str = "",
    head_sha: str = "",
    repo_root: Path = ROOT,
) -> ReleaseMeta:
    """Resolve release version, tag, and prerelease flag from git tag or workflow inputs."""
    if input_tag.strip():
        ver = validate_release_version(input_tag)
        version = ver.canonical
        tag = f"v{version}"
    elif ref_type == "tag":
        if not ref_name.startswith("v"):
            raise ValueError(f"release tag must start with 'v': {ref_name!r}")
        ver = validate_release_version(ref_name)
        expected_tag = f"v{ver.canonical}"
        if ref_name != expected_tag:
            raise ValueError(f"non-canonical release tag {ref_name!r}; expected {expected_tag!r}")
        version = ver.canonical
        tag = expected_tag
    elif bump.strip():
        tags = list_semver_tags(repo_root)
        latest = max((ver for _name, ver in tags), default=None)
        version = compute_bumped_version(latest, bump)
        tag = f"v{version}"
    else:
        raise ValueError("Provide either an explicit tag or a bump mode (rc, patch, minor, major).")

    if head_sha:
        existing = _existing_tag_commit(tag, repo_root=repo_root)
        if existing and existing != head_sha:
            raise ValueError(f"Tag {tag} already points to {existing} instead of {head_sha}")

    return ReleaseMeta(
        version=version,
        tag=tag,
        prerelease=parse_semver(version).is_prerelease,
    )


def _cmd_resolve(args: argparse.Namespace) -> int:
    meta = resolve_release_metadata(
        ref_type=args.ref_type,
        ref_name=args.ref_name,
        input_tag=args.input_tag,
        bump=args.bump,
        head_sha=args.head_sha,
        repo_root=Path(args.repo_root),
    )
    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as handle:
            handle.write(f"version={meta.version}\n")
            handle.write(f"tag={meta.tag}\n")
            handle.write(f"prerelease={'true' if meta.prerelease else 'false'}\n")
    print(
        json.dumps(
            {
                "version": meta.version,
                "tag": meta.tag,
                "prerelease": meta.prerelease,
            }
        )
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    res = sub.add_parser("resolve", help="Resolve SemVer release version and tag")
    res.add_argument("--ref-type", default="")
    res.add_argument("--ref-name", default="")
    res.add_argument("--input-tag", default="")
    res.add_argument("--bump", default="")
    res.add_argument("--head-sha", default="")
    res.add_argument("--repo-root", default=str(ROOT))
    res.add_argument("--github-output", default="")
    res.set_defaults(handler=_cmd_resolve)

    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"release_version: ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
