"""Complete and publish a local-draft GitHub Release from a local macOS arm64 host.

Workflow:
1. Enforce fail-closed prechecks before building or touching GitHub:
   - Canonical SemVer tag (``vX.Y.Z`` or ``vX.Y.Z-rc.N``, no build metadata)
   - macOS arm64 host and MacCAN ``libPCBUSB.dylib`` driver parity with CI
   - Clean git working tree and consistent ``NULZ_VERSION`` / ``nulz/_version.txt``
   - ``HEAD`` matches local and remote ``refs/tags/<TAG>`` (when present) and the draft commit SHA
   - Local checkout includes the latest published SemVer tag for accurate release notes
   - Target GitHub Release exists in draft state with strict asset allowlist and verified Windows
     installer metadata
2. Download and verify the Windows installer from the draft release into temporary staging.
3. Build and verify the native macOS arm64 ``.zip`` archive via ``nulz/package_macos.py`` under a
   CI-parity ``UV_MANAGED_PYTHON=1`` environment.
4. Generate unified ``SHA256SUMS.txt`` and ``release-notes.md`` via ``scripts/release_notes.py``.
5. Re-verify draft identity and Windows asset digest before upload, upload the macOS archive and
   ``SHA256SUMS.txt`` (``--clobber``), verify all three uploaded assets, then publish atomically
   by immutable ``databaseId`` while preserving the SemVer prerelease flag.
"""

from __future__ import annotations

import argparse
import hmac
import os
import platform
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nulz import (  # noqa: E402
    GITHUB_REPO,
    PLUGIN_CATALOG_ASSET_NAME,
    PRODUCT_NAME,
    PRODUCT_SLUG,
)
from nulz import version as nulz_version  # noqa: E402
from scripts import release_notes, release_version  # noqa: E402
from scripts._release_github import (  # noqa: E402
    FULL_SHA_RE,
    CommandRunner,
    DraftReleaseInfo,
    ReleaseAssetInfo,
    ReleasePublishSpec,
    default_run,
    fetch_draft_release,
    fetch_latest_published_semver_tag,
    fetch_remote_tag_commit,
    file_sha256,
    parse_draft_release,
    publish_draft_release_by_id,
    run_checked,
    validate_draft_release_assets,
    validate_published_draft_assets,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

__all__ = [
    "DEFAULT_BUILD_ENV",
    "DEFAULT_PCAN_LIBRARY",
    "CommandRunner",
    "CompletionResult",
    "DraftReleaseInfo",
    "ReleaseAssetInfo",
    "ReleaseCompletionConfig",
    "StagedReleaseFiles",
    "ToolPaths",
    "ValidatedReleaseContext",
    "build_macos_archive",
    "complete_macos_release",
    "download_windows_installer",
    "expected_asset_names",
    "fetch_draft_release",
    "fetch_latest_published_semver_tag",
    "fetch_remote_tag_commit",
    "main",
    "parse_and_verify_checksums",
    "parse_draft_release",
    "run_prechecks",
    "stage_release_notes_and_checksums",
    "upload_and_publish_release",
    "validate_draft_release_assets",
    "validate_git_state",
    "validate_host_environment",
    "validate_local_version_parity",
    "validate_published_draft_assets",
    "validate_release_tag",
    "validate_remote_tags",
]

DEFAULT_BUILD_ENV = Path("tmp/macos-build")
DEFAULT_PCAN_LIBRARY = Path("/usr/local/lib/libPCBUSB.dylib")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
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
_CONFLICTING_BUILD_ENV_VARS = frozenset(
    {
        "UV_NO_MANAGED_PYTHON",
        "UV_PYTHON",
        "UV_PYTHON_PREFERENCE",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "PYTHONHOME",
    }
)


@dataclass(frozen=True)
class ToolPaths:
    git: str
    gh: str
    uv: str


@dataclass(frozen=True)
class ReleaseCompletionConfig:
    tag: str
    repo: str = GITHUB_REPO
    repo_root: Path = ROOT
    build_env: Path = DEFAULT_BUILD_ENV
    pcan_library: Path = DEFAULT_PCAN_LIBRARY
    sys_platform: str | None = None
    machine: str | None = None
    env: Mapping[str, str] | None = None


@dataclass(frozen=True)
class ValidatedReleaseContext:
    tag: str
    version: str
    prerelease: bool
    repo: str
    repo_root: Path
    head_sha: str
    database_id: int
    windows_asset: ReleaseAssetInfo
    macos_asset_name: str
    build_env: Path


@dataclass(frozen=True)
class StagedReleaseFiles:
    macos_path: Path
    checksums_path: Path
    notes_path: Path
    checksums: Mapping[str, str]
    catalog_path: Path | None = None


@dataclass(frozen=True)
class CompletionResult:
    tag: str
    version: str
    commit: str
    prerelease: bool
    windows_asset: str
    macos_asset: str
    checksums: Mapping[str, str]


def _require_executable(name: str, *, which: Callable[[str], str | None] = shutil.which) -> str:
    resolved = which(name)
    if resolved is None:
        raise RuntimeError(f"required executable not found on PATH: {name}")
    return resolved


def _clean_git_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    return {k: v for k, v in source.items() if k not in _GIT_REPO_ENV_VARS}


def validate_release_tag(raw_tag: str) -> tuple[str, str, bool]:
    """Validate canonical ``v<semver>`` release tag and return ``(tag, version, prerelease)``."""
    cleaned = raw_tag.strip()
    if not cleaned:
        raise ValueError("release tag must be non-empty")
    if not cleaned.startswith("v"):
        raise ValueError(f"release tag must start with 'v': {raw_tag!r}")
    parsed = release_version.validate_release_version(cleaned)
    expected_tag = f"v{parsed.canonical}"
    if cleaned != expected_tag:
        raise ValueError(f"non-canonical release tag {raw_tag!r}; expected {expected_tag!r}")
    return expected_tag, parsed.canonical, parsed.is_prerelease


def expected_asset_names(version: str, *, product_slug: str = PRODUCT_SLUG) -> tuple[str, str]:
    """Return ``(windows_installer_name, macos_archive_name)`` matching ``release_notes.py``."""
    artifacts = list(
        release_notes.expected_artifacts(version=version, product_slug=product_slug).values()
    )
    windows = next((name for name in artifacts if name.endswith("-windows-x64-setup.exe")), "")
    macos = next((name for name in artifacts if name.endswith("-macos-arm64.zip")), "")
    if not windows or not macos:
        raise RuntimeError(f"unexpected release artifact table for version {version!r}")
    return windows, macos


def validate_host_environment(
    *,
    sys_platform: str | None = None,
    machine: str | None = None,
    pcan_library: Path = DEFAULT_PCAN_LIBRARY,
) -> None:
    """Enforce macOS arm64 host and MacCAN PCBUSB driver availability for CI parity."""
    active_platform = sys.platform if sys_platform is None else sys_platform
    active_machine = platform.machine() if machine is None else machine
    if active_platform != "darwin" or active_machine.lower() != "arm64":
        raise RuntimeError(
            "local macOS release completion requires a macOS arm64 host, "
            f"got {active_platform}/{active_machine}"
        )
    if not pcan_library.is_file():
        raise RuntimeError(
            f"missing MacCAN PCBUSB driver library for CI parity: {pcan_library} "
            "(install PCBUSB v0.13 into /usr/local/lib/libPCBUSB.dylib)"
        )


def validate_local_version_parity(
    expected_version: str, *, repo_root: Path, env: Mapping[str, str] | None = None
) -> None:
    """Reject conflicting ``NULZ_VERSION`` overrides or stale baked ``nulz/_version.txt``."""
    env_map = os.environ if env is None else env
    raw_env = env_map.get("NULZ_VERSION", "").strip()
    if raw_env and nulz_version.normalize_semver(raw_env) != expected_version:
        raise RuntimeError(
            f"NULZ_VERSION ({raw_env!r}) does not match target release version {expected_version!r}"
        )
    baked_path = repo_root / "nulz" / "_version.txt"
    if baked_path.exists() or baked_path.is_symlink():
        baked = nulz_version.read_baked_version((baked_path,))
        if baked != expected_version:
            raise RuntimeError(
                f"stale {baked_path} ({baked!r}) does not match target release version "
                f"{expected_version!r}"
            )


def validate_git_state(
    tag: str,
    *,
    repo_root: Path,
    runner: CommandRunner,
    git_bin: str,
    env: Mapping[str, str] | None = None,
) -> str:
    """Verify clean working tree, resolve ``HEAD``, and enforce ``refs/tags/<tag>`` parity."""
    git_env = _clean_git_env(env)
    status = run_checked(
        runner,
        [git_bin, "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=repo_root,
        env=git_env,
        capture=True,
    )
    if status.stdout.strip():
        raise RuntimeError(
            "git working tree is dirty; commit, stash, or clean untracked files before completing "
            f"release {tag}"
        )
    head_res = run_checked(
        runner,
        [git_bin, "rev-parse", "--verify", "HEAD^{commit}"],
        cwd=repo_root,
        env=git_env,
        capture=True,
    )
    head_sha = head_res.stdout.strip().lower()
    if not FULL_SHA_RE.fullmatch(head_sha):
        raise RuntimeError(f"failed to resolve 40-char HEAD commit SHA, got {head_sha!r}")

    tag_res = runner(
        [git_bin, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"],
        cwd=repo_root,
        env=git_env,
        capture=True,
    )
    if tag_res.returncode == 0:
        tag_sha = tag_res.stdout.strip().lower()
        if tag_sha != head_sha:
            raise RuntimeError(
                f"local tag refs/tags/{tag} points to {tag_sha}, expected HEAD {head_sha}"
            )
    return head_sha


def validate_remote_tags(
    ctx: ValidatedReleaseContext,
    *,
    runner: CommandRunner,
    tools: ToolPaths,
    env: Mapping[str, str] | None = None,
) -> None:
    """Verify remote target tag parity and local presence of the latest published SemVer tag."""
    remote_tag_sha = fetch_remote_tag_commit(
        ctx.tag, repo=ctx.repo, repo_root=ctx.repo_root, runner=runner, gh_bin=tools.gh
    )
    if remote_tag_sha is not None and remote_tag_sha != ctx.head_sha:
        raise RuntimeError(
            f"remote tag refs/tags/{ctx.tag} in {ctx.repo} points to {remote_tag_sha}, "
            f"expected HEAD {ctx.head_sha}"
        )

    latest_tag = fetch_latest_published_semver_tag(
        repo=ctx.repo, repo_root=ctx.repo_root, runner=runner, gh_bin=tools.gh, exclude_tag=ctx.tag
    )
    if latest_tag is None:
        return
    remote_latest_sha = fetch_remote_tag_commit(
        latest_tag, repo=ctx.repo, repo_root=ctx.repo_root, runner=runner, gh_bin=tools.gh
    )
    if remote_latest_sha is None:
        return
    git_env = _clean_git_env(env)
    local_res = runner(
        [tools.git, "rev-parse", "--verify", "--quiet", f"refs/tags/{latest_tag}^{{commit}}"],
        cwd=ctx.repo_root,
        env=git_env,
        capture=True,
    )
    local_latest_sha = local_res.stdout.strip().lower() if local_res.returncode == 0 else ""
    if local_latest_sha != remote_latest_sha:
        raise RuntimeError(
            f"latest published release tag {latest_tag} ({remote_latest_sha}) is missing or out "
            f"of date locally (local={local_latest_sha or 'missing'}); run 'git fetch --tags' "
            f"before completing release {ctx.tag}"
        )


def run_prechecks(
    config: ReleaseCompletionConfig,
    *,
    runner: CommandRunner = default_run,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[ValidatedReleaseContext, ToolPaths]:
    """Run all fail-closed prechecks and return ``(context, tools)``."""
    tag, version, prerelease = validate_release_tag(config.tag)
    validate_host_environment(
        sys_platform=config.sys_platform, machine=config.machine, pcan_library=config.pcan_library
    )
    repo_root = config.repo_root.resolve()
    validate_local_version_parity(version, repo_root=repo_root, env=config.env)

    tools = ToolPaths(
        git=_require_executable("git", which=which),
        gh=_require_executable("gh", which=which),
        uv=_require_executable("uv", which=which),
    )
    head_sha = validate_git_state(
        tag, repo_root=repo_root, runner=runner, git_bin=tools.git, env=config.env
    )
    windows_asset_name, macos_asset_name = expected_asset_names(version)
    draft = fetch_draft_release(
        tag, repo=config.repo, repo_root=repo_root, runner=runner, gh_bin=tools.gh
    )
    win_asset = validate_draft_release_assets(
        draft,
        head_sha=head_sha,
        windows_asset_name=windows_asset_name,
        macos_asset_name=macos_asset_name,
    )
    build_env = (
        config.build_env.resolve()
        if config.build_env.is_absolute()
        else (repo_root / config.build_env).resolve()
    )
    ctx = ValidatedReleaseContext(
        tag=tag,
        version=version,
        prerelease=prerelease,
        repo=config.repo,
        repo_root=repo_root,
        head_sha=head_sha,
        database_id=draft.database_id,
        windows_asset=win_asset,
        macos_asset_name=macos_asset_name,
        build_env=build_env,
    )
    validate_remote_tags(ctx, runner=runner, tools=tools, env=config.env)
    return ctx, tools


def download_windows_installer(
    ctx: ValidatedReleaseContext, *, assets_dir: Path, runner: CommandRunner, gh_bin: str
) -> Path:
    """Download the Windows installer from the draft release and verify size and digest."""
    expected_size = ctx.windows_asset.size
    expected_digest = ctx.windows_asset.digest_sha256
    if expected_size is None or expected_size <= 0:
        raise RuntimeError(
            f"Windows installer asset {ctx.windows_asset.name!r} is missing expected positive size"
        )
    if expected_digest is None:
        raise RuntimeError(
            f"Windows installer asset {ctx.windows_asset.name!r} is missing expected SHA-256 digest"
        )

    assets_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        gh_bin,
        "release",
        "download",
        ctx.tag,
        "--repo",
        ctx.repo,
        "--pattern",
        ctx.windows_asset.name,
        "--dir",
        str(assets_dir),
        "--clobber",
    ]
    run_checked(runner, cmd, cwd=ctx.repo_root)

    win_path = assets_dir / ctx.windows_asset.name
    if not win_path.is_file():
        raise RuntimeError(f"downloaded Windows installer missing at expected path: {win_path}")
    actual_size = win_path.stat().st_size
    if actual_size <= 0 or actual_size != expected_size:
        raise RuntimeError(
            f"downloaded {win_path.name} size mismatch: expected {expected_size} bytes, "
            f"got {actual_size} bytes"
        )
    actual_sha = file_sha256(win_path)
    if not hmac.compare_digest(actual_sha, expected_digest):
        raise RuntimeError(
            f"downloaded {win_path.name} SHA-256 mismatch: expected {expected_digest}, "
            f"got {actual_sha}"
        )
    return win_path


def _prepare_build_env_vars(
    version: str, *, base_env: Mapping[str, str] | None = None
) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    cleaned = {k: v for k, v in source.items() if k not in _CONFLICTING_BUILD_ENV_VARS}
    cleaned["UV_MANAGED_PYTHON"] = "1"
    cleaned["NULZ_VERSION"] = version
    return cleaned


def build_macos_archive(
    ctx: ValidatedReleaseContext,
    *,
    output_path: Path,
    runner: CommandRunner,
    uv_bin: str,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Prepare the locked macOS build environment, verify version parity, and build the archive."""
    build_env_vars = _prepare_build_env_vars(ctx.version, base_env=env)

    prep_cmd = [
        uv_bin,
        "run",
        "--no-project",
        "python",
        "nulz/package_macos.py",
        "--prepare-environment",
        str(ctx.build_env),
    ]
    run_checked(runner, prep_cmd, cwd=ctx.repo_root, env=build_env_vars)

    build_python = ctx.build_env / "bin" / "python"
    probe_cmd = [str(build_python), "-c", "from nulz import __version__; print(__version__)"]
    probe = run_checked(runner, probe_cmd, cwd=ctx.repo_root, env=build_env_vars, capture=True)
    resolved_ver = probe.stdout.strip()
    if resolved_ver != ctx.version:
        raise RuntimeError(
            f"build environment resolved nulz.__version__={resolved_ver!r}, "
            f"expected {ctx.version!r}"
        )

    build_cmd = [
        str(build_python),
        "nulz/package_macos.py",
        "--force",
        "--output",
        str(output_path),
    ]
    run_checked(runner, build_cmd, cwd=ctx.repo_root, env=build_env_vars)
    if not output_path.is_file() or output_path.stat().st_size <= 0:
        raise RuntimeError(f"built macOS archive is missing or empty: {output_path}")
    return output_path


def parse_and_verify_checksums(
    checksums_path: Path, *, assets_dir: Path, expected_files: Sequence[str]
) -> dict[str, str]:
    """Verify ``SHA256SUMS.txt`` covers exactly ``expected_files`` with matching on-disk hashes."""
    if not checksums_path.is_file():
        raise RuntimeError(f"missing generated checksums manifest: {checksums_path}")
    entries: dict[str, str] = {}
    for raw_line in checksums_path.read_text(encoding="ascii").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        digest, sep, filename = line.partition("  ")
        if not sep or not _SHA256_HEX_RE.fullmatch(digest) or not filename:
            raise RuntimeError(f"malformed SHA256SUMS.txt entry: {raw_line!r}")
        if filename in entries:
            raise RuntimeError(f"duplicate SHA256SUMS.txt entry for {filename!r}")
        entries[filename] = digest

    expected_set = set(expected_files)
    if set(entries) != expected_set:
        raise RuntimeError(
            f"SHA256SUMS.txt entries {sorted(entries)} do not match expected {sorted(expected_set)}"
        )
    for filename in expected_files:
        actual = file_sha256(assets_dir / filename)
        if not hmac.compare_digest(entries[filename], actual):
            raise RuntimeError(
                f"SHA256SUMS.txt digest mismatch for {filename!r}: "
                f"manifest has {entries[filename]}, disk has {actual}"
            )
    return entries


def stage_release_notes_and_checksums(
    ctx: ValidatedReleaseContext, *, assets_dir: Path, notes_path: Path
) -> StagedReleaseFiles:
    """Generate unified release notes and ``SHA256SUMS.txt`` across release artifacts."""
    bundled_catalog = ctx.repo_root / "nulz" / "plugins" / PLUGIN_CATALOG_ASSET_NAME
    staged_catalog: Path | None = None
    expected_files: list[str] = [ctx.windows_asset.name, ctx.macos_asset_name]
    if bundled_catalog.is_file() and not bundled_catalog.is_symlink():
        staged_catalog = assets_dir / PLUGIN_CATALOG_ASSET_NAME
        shutil.copyfile(bundled_catalog, staged_catalog)
        expected_files.append(PLUGIN_CATALOG_ASSET_NAME)

    checksums_path = release_notes.write_release_notes(
        assets_dir, notes_path, revision=ctx.head_sha, version=ctx.version, root=ctx.repo_root
    )
    if not notes_path.is_file() or not notes_path.read_text(encoding="utf-8").strip():
        raise RuntimeError(f"generated release notes file is missing or empty: {notes_path}")
    checksums = parse_and_verify_checksums(
        checksums_path,
        assets_dir=assets_dir,
        expected_files=tuple(expected_files),
    )
    return StagedReleaseFiles(
        macos_path=assets_dir / ctx.macos_asset_name,
        checksums_path=checksums_path,
        notes_path=notes_path,
        checksums=checksums,
        catalog_path=staged_catalog,
    )


def _verify_draft_unchanged_before_upload(
    ctx: ValidatedReleaseContext, staged: StagedReleaseFiles, *, runner: CommandRunner, gh_bin: str
) -> tuple[int, str]:
    """Re-verify draft identity, target commit, remote tag, and Windows asset digest pre-upload."""
    latest = fetch_draft_release(
        ctx.tag, repo=ctx.repo, repo_root=ctx.repo_root, runner=runner, gh_bin=gh_bin
    )
    if latest.database_id != ctx.database_id:
        raise RuntimeError(
            f"draft release {ctx.tag} databaseId changed from {ctx.database_id} to "
            f"{latest.database_id} before upload"
        )
    latest_win = validate_draft_release_assets(
        latest,
        head_sha=ctx.head_sha,
        windows_asset_name=ctx.windows_asset.name,
        macos_asset_name=ctx.macos_asset_name,
    )
    expected_win_sha = staged.checksums[ctx.windows_asset.name]
    if (
        latest_win.size is None
        or ctx.windows_asset.size is None
        or latest_win.size != ctx.windows_asset.size
        or latest_win.digest_sha256 is None
        or ctx.windows_asset.digest_sha256 is None
        or not hmac.compare_digest(latest_win.digest_sha256, ctx.windows_asset.digest_sha256)
        or not hmac.compare_digest(latest_win.digest_sha256, expected_win_sha)
    ):
        raise RuntimeError(
            f"draft release {ctx.tag} Windows installer {ctx.windows_asset.name!r} changed "
            "between download and upload; aborting to prevent checksum mismatch"
        )
    remote_tag_sha = fetch_remote_tag_commit(
        ctx.tag, repo=ctx.repo, repo_root=ctx.repo_root, runner=runner, gh_bin=gh_bin
    )
    if remote_tag_sha is not None and remote_tag_sha != ctx.head_sha:
        raise RuntimeError(
            f"remote tag refs/tags/{ctx.tag} in {ctx.repo} points to {remote_tag_sha}, "
            f"expected HEAD {ctx.head_sha}"
        )
    return latest_win.size, expected_win_sha


def upload_and_publish_release(
    ctx: ValidatedReleaseContext, staged: StagedReleaseFiles, *, runner: CommandRunner, gh_bin: str
) -> None:
    """Re-verify draft, upload macOS + ``SHA256SUMS.txt``, verify assets, and publish by ID."""
    win_size, win_sha = _verify_draft_unchanged_before_upload(
        ctx, staged, runner=runner, gh_bin=gh_bin
    )

    upload_paths = [str(staged.macos_path)]
    if staged.catalog_path is not None:
        upload_paths.append(str(staged.catalog_path))
    upload_paths.append(str(staged.checksums_path))
    upload_cmd = [
        gh_bin,
        "release",
        "upload",
        ctx.tag,
        *upload_paths,
        "--clobber",
        "--repo",
        ctx.repo,
    ]
    run_checked(runner, upload_cmd, cwd=ctx.repo_root)

    expected_assets: dict[str, tuple[int, str]] = {
        ctx.windows_asset.name: (win_size, win_sha),
        ctx.macos_asset_name: (
            staged.macos_path.stat().st_size,
            staged.checksums[ctx.macos_asset_name],
        ),
        "SHA256SUMS.txt": (
            staged.checksums_path.stat().st_size,
            file_sha256(staged.checksums_path),
        ),
    }
    if staged.catalog_path is not None:
        expected_assets[PLUGIN_CATALOG_ASSET_NAME] = (
            staged.catalog_path.stat().st_size,
            staged.checksums[PLUGIN_CATALOG_ASSET_NAME],
        )
    post_draft = fetch_draft_release(
        ctx.tag, repo=ctx.repo, repo_root=ctx.repo_root, runner=runner, gh_bin=gh_bin
    )
    validate_published_draft_assets(
        post_draft,
        expected_database_id=ctx.database_id,
        head_sha=ctx.head_sha,
        expected_assets=expected_assets,
    )

    publish_draft_release_by_id(
        ReleasePublishSpec(
            repo=ctx.repo,
            database_id=ctx.database_id,
            tag=ctx.tag,
            target_commitish=ctx.head_sha,
            title=f"{PRODUCT_NAME} {ctx.tag}",
            notes_path=staged.notes_path,
            prerelease=ctx.prerelease,
            repo_root=ctx.repo_root,
        ),
        runner=runner,
        gh_bin=gh_bin,
    )


def complete_macos_release(
    config: ReleaseCompletionConfig,
    *,
    runner: CommandRunner = default_run,
    which: Callable[[str], str | None] = shutil.which,
) -> CompletionResult:
    """Execute prechecks, download Windows asset, build macOS archive, stage checksums, publish."""
    ctx, tools = run_prechecks(config, runner=runner, which=which)
    tmp_root = ctx.repo_root / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=f"release-complete-{ctx.tag}-", dir=tmp_root
    ) as staging_raw:
        staging_dir = Path(staging_raw)
        assets_dir = staging_dir / "assets"
        notes_path = staging_dir / "release-notes.md"

        download_windows_installer(ctx, assets_dir=assets_dir, runner=runner, gh_bin=tools.gh)
        build_macos_archive(
            ctx,
            output_path=assets_dir / ctx.macos_asset_name,
            runner=runner,
            uv_bin=tools.uv,
            env=config.env,
        )
        staged = stage_release_notes_and_checksums(
            ctx, assets_dir=assets_dir, notes_path=notes_path
        )
        upload_and_publish_release(ctx, staged, runner=runner, gh_bin=tools.gh)

    return CompletionResult(
        tag=ctx.tag,
        version=ctx.version,
        commit=ctx.head_sha,
        prerelease=ctx.prerelease,
        windows_asset=ctx.windows_asset.name,
        macos_asset=ctx.macos_asset_name,
        checksums=staged.checksums,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tag", required=True, help="Canonical SemVer release tag (e.g. v1.0.0-rc.11 or v1.0.0)"
    )
    parser.add_argument(
        "--repo", default=GITHUB_REPO, help=f"GitHub repository OWNER/REPO (default: {GITHUB_REPO})"
    )
    parser.add_argument(
        "--repo-root", type=Path, default=ROOT, help="Local git checkout path (default: repo root)"
    )
    parser.add_argument(
        "--build-env",
        type=Path,
        default=DEFAULT_BUILD_ENV,
        help=f"Virtualenv path for nulz/package_macos.py (default: {DEFAULT_BUILD_ENV})",
    )
    parser.add_argument(
        "--pcan-library",
        type=Path,
        default=DEFAULT_PCAN_LIBRARY,
        help=f"Path to MacCAN libPCBUSB.dylib for CI parity (default: {DEFAULT_PCAN_LIBRARY})",
    )
    args = parser.parse_args(argv)
    config = ReleaseCompletionConfig(
        tag=args.tag,
        repo=args.repo,
        repo_root=args.repo_root,
        build_env=args.build_env,
        pcan_library=args.pcan_library,
    )
    try:
        result = complete_macos_release(config)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"release_complete_macos: ERROR: {exc}", file=sys.stderr)
        return 1
    print(
        f"release_complete_macos: PUBLISHED {result.tag} "
        f"(commit={result.commit[:12]}, prerelease={result.prerelease}, "
        f"assets={result.windows_asset}, {result.macos_asset})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
