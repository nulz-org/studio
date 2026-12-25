"""Stdlib-only GitHub release query, validation, and atomic publish helpers."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from nulz import version as nulz_version

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_DIGEST_RE = re.compile(r"^sha256:([0-9a-f]{64})$")


class CommandRunner(Protocol):
    def __call__(
        self,
        command: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
        capture: bool = True,
    ) -> subprocess.CompletedProcess[str]: ...


@dataclass(frozen=True)
class ReleaseAssetInfo:
    name: str
    size: int | None
    state: str
    digest_sha256: str | None


@dataclass(frozen=True)
class DraftReleaseInfo:
    database_id: int
    tag_name: str
    target_commitish: str
    assets: tuple[ReleaseAssetInfo, ...]


@dataclass(frozen=True)
class ReleasePublishSpec:
    repo: str
    database_id: int
    tag: str
    target_commitish: str
    title: str
    notes_path: Path
    prerelease: bool
    repo_root: Path


def default_run(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    env_dict = dict(env) if env is not None else None
    return subprocess.run(
        list(command), cwd=cwd, env=env_dict, capture_output=capture, text=True, check=False
    )


def run_checked(
    runner: CommandRunner,
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    completed = runner(command, cwd=cwd, env=env, capture=capture)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        raise RuntimeError(
            f"command failed (exit {completed.returncode}): {' '.join(command)}{suffix}"
        )
    return completed


def file_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _parse_asset(raw: object) -> ReleaseAssetInfo:
    if not isinstance(raw, dict):
        raise RuntimeError(f"unexpected release asset entry: {raw!r}")
    name = str(raw.get("name", "")).strip()
    if not name:
        raise RuntimeError("release asset entry is missing a name")
    raw_size = raw.get("size")
    if raw_size is None:
        size: int | None = None
    elif isinstance(raw_size, int) and not isinstance(raw_size, bool):
        size = raw_size
    else:
        raise RuntimeError(f"invalid asset size for {name!r}: {raw_size!r}")
    raw_state = raw.get("state")
    if raw_state is None:
        state = ""
    elif isinstance(raw_state, str):
        state = raw_state.strip().lower()
    else:
        raise RuntimeError(f"invalid asset state for {name!r}: {raw_state!r}")
    raw_digest = str(raw.get("digest", "") or "").strip().lower()
    digest_sha256: str | None = None
    if raw_digest:
        match = SHA256_DIGEST_RE.fullmatch(raw_digest)
        if match is None:
            raise RuntimeError(
                f"unsupported or malformed asset digest for {name!r}: {raw_digest!r}"
            )
        digest_sha256 = str(match.group(1))
    return ReleaseAssetInfo(name=name, size=size, state=state, digest_sha256=digest_sha256)


def parse_draft_release(payload: object, *, expected_tag: str) -> DraftReleaseInfo:
    """Parse and validate ``gh release view --json`` output fail-closed for draft releases."""
    if not isinstance(payload, dict):
        raise RuntimeError(f"GitHub release payload must be a JSON object for {expected_tag}")
    raw_db_id = payload.get("databaseId")
    if not isinstance(raw_db_id, int) or isinstance(raw_db_id, bool) or raw_db_id <= 0:
        raise RuntimeError(
            f"release {expected_tag} payload missing positive integer databaseId: {raw_db_id!r}"
        )
    tag_name = str(payload.get("tagName", "")).strip()
    if tag_name != expected_tag:
        raise RuntimeError(
            f"GitHub release tagName {tag_name!r} does not match requested tag {expected_tag!r}"
        )
    is_draft = payload.get("isDraft")
    if is_draft is not True:
        raise RuntimeError(
            f"release {expected_tag} is not in draft state (isDraft={is_draft!r}); "
            "refusing to modify a published release"
        )
    if not isinstance(payload.get("isPrerelease"), bool):
        raise RuntimeError(
            f"release {expected_tag} payload missing boolean isPrerelease: "
            f"{payload.get('isPrerelease')!r}"
        )
    raw_target = str(payload.get("targetCommitish", "")).strip().lower()
    if not FULL_SHA_RE.fullmatch(raw_target):
        raise RuntimeError(
            f"draft release {expected_tag} targetCommitish must be a full 40-char commit SHA, "
            f"got {payload.get('targetCommitish')!r}"
        )
    raw_assets = payload.get("assets")
    if not isinstance(raw_assets, list):
        raise RuntimeError(f"draft release {expected_tag} payload missing assets list")
    return DraftReleaseInfo(
        database_id=raw_db_id,
        tag_name=tag_name,
        target_commitish=raw_target,
        assets=tuple(_parse_asset(item) for item in raw_assets),
    )


def fetch_draft_release(
    tag: str, *, repo: str, repo_root: Path, runner: CommandRunner, gh_bin: str
) -> DraftReleaseInfo:
    """Fetch the target GitHub Release via ``gh`` and parse it as a draft release."""
    fields = "databaseId,tagName,targetCommitish,isDraft,isPrerelease,assets"
    cmd = [gh_bin, "release", "view", tag, "--repo", repo, "--json", fields]
    completed = run_checked(runner, cmd, cwd=repo_root, capture=True)
    try:
        payload: object = json.loads(completed.stdout)
    except ValueError as exc:
        raise RuntimeError(f"failed to parse gh release view JSON for {tag}: {exc}") from exc
    return parse_draft_release(payload, expected_tag=tag)


def _index_unique_assets(
    draft: DraftReleaseInfo, *, allowed_names: frozenset[str]
) -> dict[str, ReleaseAssetInfo]:
    by_name: dict[str, ReleaseAssetInfo] = {}
    for asset in draft.assets:
        if asset.name in by_name:
            raise RuntimeError(
                f"draft release {draft.tag_name} contains duplicate asset name {asset.name!r}"
            )
        if asset.name not in allowed_names:
            raise RuntimeError(
                f"draft release {draft.tag_name} contains unexpected asset {asset.name!r}; "
                f"allowed assets are {sorted(allowed_names)}"
            )
        by_name[asset.name] = asset
    return by_name


def validate_draft_release_assets(
    draft: DraftReleaseInfo,
    *,
    head_sha: str,
    windows_asset_name: str,
    macos_asset_name: str,
) -> ReleaseAssetInfo:
    """Enforce draft commit SHA parity, strict asset allowlist, and complete Windows metadata."""
    if draft.target_commitish != head_sha:
        raise RuntimeError(
            f"HEAD ({head_sha}) does not match draft release {draft.tag_name} target commit "
            f"({draft.target_commitish})"
        )
    allowed = frozenset(
        {windows_asset_name, macos_asset_name, "plugin-catalog.json", "SHA256SUMS.txt"}
    )
    by_name = _index_unique_assets(draft, allowed_names=allowed)
    win_asset = by_name.get(windows_asset_name)
    if win_asset is None:
        raise RuntimeError(
            f"draft release {draft.tag_name} must contain Windows installer asset "
            f"{windows_asset_name!r}"
        )
    if win_asset.state != "uploaded":
        raise RuntimeError(
            f"Windows installer asset {windows_asset_name!r} is in state {win_asset.state!r}, "
            "expected 'uploaded'"
        )
    if win_asset.size is None or win_asset.size <= 0:
        raise RuntimeError(
            f"Windows installer asset {windows_asset_name!r} missing valid positive size "
            f"({win_asset.size!r})"
        )
    if win_asset.digest_sha256 is None:
        raise RuntimeError(
            f"Windows installer asset {windows_asset_name!r} is missing a verified SHA-256 digest"
        )
    return win_asset


def validate_published_draft_assets(
    draft: DraftReleaseInfo,
    *,
    expected_database_id: int,
    head_sha: str,
    expected_assets: Mapping[str, tuple[int, str]],
) -> None:
    """Verify post-upload draft identity and exact size/SHA-256 parity for all release assets."""
    if draft.database_id != expected_database_id:
        raise RuntimeError(
            f"draft release {draft.tag_name} databaseId changed from {expected_database_id} to "
            f"{draft.database_id} before publish"
        )
    if draft.target_commitish != head_sha:
        raise RuntimeError(
            f"draft release {draft.tag_name} target commit changed to {draft.target_commitish}, "
            f"expected {head_sha}"
        )
    by_name = _index_unique_assets(draft, allowed_names=frozenset(expected_assets))
    if set(by_name) != set(expected_assets):
        raise RuntimeError(
            f"post-upload release assets {sorted(by_name)} do not match expected "
            f"{sorted(expected_assets)}"
        )
    for name, (expected_size, expected_sha) in expected_assets.items():
        asset = by_name[name]
        if asset.state != "uploaded":
            raise RuntimeError(
                f"uploaded release asset {name!r} is in state {asset.state!r}, expected 'uploaded'"
            )
        if asset.size != expected_size:
            raise RuntimeError(
                f"uploaded release asset {name!r} size mismatch: expected {expected_size}, "
                f"got {asset.size!r}"
            )
        if asset.digest_sha256 is None or not hmac.compare_digest(
            asset.digest_sha256, expected_sha
        ):
            raise RuntimeError(
                f"uploaded release asset {name!r} SHA-256 mismatch: expected {expected_sha}, "
                f"got {asset.digest_sha256!r}"
            )


def _is_remote_tag_missing_error(detail: str) -> bool:
    lowered = detail.lower()
    is_422_missing = ("http 422" in lowered or '"status": "422"' in lowered) and (
        "no commit found" in lowered
    )
    is_404_missing = ("http 404" in lowered or '"status": "404"' in lowered) and (
        "not found" in lowered or "no commit found" in lowered
    )
    return is_422_missing or is_404_missing


def fetch_remote_tag_commit(
    tag: str, *, repo: str, repo_root: Path, runner: CommandRunner, gh_bin: str
) -> str | None:
    """Resolve remote ``refs/tags/<tag>`` commit SHA via GitHub API, or ``None`` if absent."""
    cmd = [gh_bin, "api", f"repos/{repo}/commits/refs/tags/{tag}", "--jq", ".sha"]
    completed = runner(cmd, cwd=repo_root, capture=True)
    if completed.returncode != 0:
        detail = f"{completed.stderr or ''}\n{completed.stdout or ''}".strip()
        if _is_remote_tag_missing_error(detail):
            return None
        raise RuntimeError(
            f"failed to query remote tag refs/tags/{tag} in {repo} "
            f"(exit {completed.returncode}): {detail}"
        )
    remote_sha = completed.stdout.strip().lower()
    if not FULL_SHA_RE.fullmatch(remote_sha):
        raise RuntimeError(
            f"unexpected commit SHA for remote tag refs/tags/{tag} in {repo}: {remote_sha!r}"
        )
    return remote_sha


def fetch_latest_published_semver_tag(
    *, repo: str, repo_root: Path, runner: CommandRunner, gh_bin: str, exclude_tag: str
) -> str | None:
    """Return the latest published ``v*`` SemVer release tag in ``repo``, or ``None``."""
    cmd = [
        gh_bin,
        "release",
        "list",
        "--repo",
        repo,
        "--exclude-drafts",
        "--limit",
        "20",
        "--json",
        "tagName,isDraft",
    ]
    completed = run_checked(runner, cmd, cwd=repo_root, capture=True)
    try:
        payload: object = json.loads(completed.stdout)
    except ValueError as exc:
        raise RuntimeError(f"failed to parse gh release list JSON for {repo}: {exc}") from exc
    if not isinstance(payload, list):
        raise RuntimeError(f"unexpected gh release list payload for {repo}: expected JSON list")
    for item in payload:
        if not isinstance(item, dict) or item.get("isDraft") is True:
            continue
        tag_name = str(item.get("tagName", "")).strip()
        if not tag_name or tag_name == exclude_tag or not tag_name.startswith("v"):
            continue
        if nulz_version.normalize_semver(tag_name) is not None:
            return tag_name
    return None


def publish_draft_release_by_id(
    spec: ReleasePublishSpec, *, runner: CommandRunner, gh_bin: str
) -> None:
    """Publish a verified draft release by immutable ``databaseId`` via REST ``PATCH``."""
    payload = {
        "tag_name": spec.tag,
        "target_commitish": spec.target_commitish,
        "name": spec.title,
        "body": spec.notes_path.read_text(encoding="utf-8"),
        "draft": False,
        "prerelease": spec.prerelease,
    }
    payload_path = spec.notes_path.parent / "publish-payload.json"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    cmd = [
        gh_bin,
        "api",
        "--method",
        "PATCH",
        f"repos/{spec.repo}/releases/{spec.database_id}",
        "--input",
        str(payload_path),
    ]
    run_checked(runner, cmd, cwd=spec.repo_root)
