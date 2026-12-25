"""Generate GitHub Release notes and SHA256SUMS.txt for packaged nulz artifacts."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nulz import PLUGIN_CATALOG_ASSET_NAME, PRODUCT_NAME, PRODUCT_SLUG, __version__  # noqa: E402

HEADINGS = (
    "Features",
    "Fixes",
    "Refactoring and Architecture",
    "Docs, CI, and Other Changes",
)
COMMIT_TYPES = {
    "feat": HEADINGS[0],
    "fix": HEADINGS[1],
    "perf": HEADINGS[1],
    "refactor": HEADINGS[2],
}
CONVENTIONAL_SUBJECT = re.compile(r"^([a-z]+)(?:\(([^()]+)\))?: (.+)$")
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


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _GIT_REPO_ENV_VARS}


def _git_binary() -> str:
    git_bin = shutil.which("git")
    if git_bin is None:
        raise FileNotFoundError("git executable not found on PATH")
    return git_bin


def _git(root: Path, *arguments: str) -> str:
    return subprocess.check_output(
        [_git_binary(), *arguments],
        cwd=root,
        env=_clean_git_env(),
        encoding="utf-8",
    ).strip()


def previous_release_tag(root: Path, commit: str) -> str | None:
    """Return the nearest ancestor SemVer release tag (``v*.*.*``) before ``commit``."""
    current_tags = _git(root, "tag", "--list", "v*.*.*", "--points-at", commit).splitlines()
    exclusions = [f"--exclude={tag}" for tag in current_tags if tag]
    result = subprocess.run(
        [
            _git_binary(),
            "describe",
            "--tags",
            "--first-parent",
            "--abbrev=0",
            "--match=v*.*.*",
            *exclusions,
            commit,
        ],
        cwd=root,
        env=_clean_git_env(),
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _markdown(text: str) -> str:
    return re.sub(r"([\\`*_\[\]~])", r"\\\1", escape(text, quote=False))


def expected_artifacts(
    *,
    version: str = __version__,
    product_slug: str = PRODUCT_SLUG,
) -> dict[str, str]:
    """Return the release artifact table entries compatible with ``nulz.updater``."""
    ver = version.lstrip("v")
    prefix = f"{product_slug}-v{ver}"
    return {
        f"Windows x64 Installer (v{ver})": f"{prefix}-windows-x64-setup.exe",
        f"macOS Apple Silicon App Archive (v{ver})": f"{prefix}-macos-arm64.zip",
    }


def write_release_notes(
    assets: Path,
    output: Path,
    *,
    revision: str = "HEAD",
    version: str = __version__,
    root: Path = ROOT,
) -> Path:
    """Write Markdown release notes to ``output`` and ``SHA256SUMS.txt`` inside ``assets``."""
    assets = Path(assets)
    output = Path(output)
    commit = _git(root, "rev-parse", "--verify", f"{revision}^{{commit}}")
    previous = previous_release_tag(root, commit)
    ver = version.lstrip("v")

    artifact_rows: list[str] = []
    checksums: list[str] = []
    for label, filename in expected_artifacts(version=ver).items():
        artifact_path = assets / filename
        if not artifact_path.is_file():
            raise FileNotFoundError(f"missing expected release artifact: {artifact_path}")
        with artifact_path.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        artifact_rows.append(f"| {label} | `{filename}` | `{digest}` |")
        checksums.append(f"{digest}  {filename}")

    catalog_path = assets / PLUGIN_CATALOG_ASSET_NAME
    if catalog_path.is_file():
        with catalog_path.open("rb") as source:
            catalog_digest = hashlib.file_digest(source, "sha256").hexdigest()
        artifact_rows.append(
            f"| Plugin Catalog | `{PLUGIN_CATALOG_ASSET_NAME}` | `{catalog_digest}` |"
        )
        checksums.append(f"{catalog_digest}  {PLUGIN_CATALOG_ASSET_NAME}")

    lines: list[str] = [
        f"# {PRODUCT_NAME} v{ver}",
        "",
        f"Build from commit `{commit}`.",
        "",
    ]
    if previous is not None and previous:
        lines.extend([f"Changes since `{previous}`.", ""])
        history = [f"{previous}..{commit}"]
    else:
        lines.extend(["Up to 20 recent commits.", ""])
        history = ["--max-count=20", commit]

    groups: dict[str, list[str]] = {heading: [] for heading in HEADINGS}
    log_output = _git(root, "log", "--format=%h%x09%s", *history)
    for entry in log_output.splitlines():
        if not entry.strip():
            continue
        short, _, subject = entry.partition("\t")
        heading = HEADINGS[-1]
        match = CONVENTIONAL_SUBJECT.fullmatch(subject)
        if match is not None:
            kind, scope, description = match.groups()
            heading = COMMIT_TYPES.get(kind, heading)
            rendered = (
                f"**{_markdown(scope)}** - {_markdown(description)}"
                if scope
                else _markdown(description)
            )
        else:
            rendered = _markdown(subject)
        groups[heading].append(f"- {rendered} (`{short}`)")

    for heading, entries in groups.items():
        if entries:
            lines.extend([f"## {heading}", "", *entries, ""])

    lines.extend(
        [
            "## Artifacts",
            "",
            "| Artifact | File | SHA-256 |",
            "| --- | --- | --- |",
            *artifact_rows,
            "",
            "The checksums are also available in `SHA256SUMS.txt`.",
        ]
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    checksum_path = assets / "SHA256SUMS.txt"
    checksum_path.write_text("\n".join(checksums) + "\n", encoding="ascii")
    return checksum_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--commit",
        default="HEAD",
        help="Git revision to build release notes for (default: HEAD)",
    )
    parser.add_argument(
        "--version",
        default=__version__,
        help="SemVer version string (default: nulz.__version__)",
    )
    parser.add_argument(
        "--assets",
        type=Path,
        required=True,
        help="Directory containing packaged release assets",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Output Markdown file path for GitHub Release notes",
    )
    args = parser.parse_args(argv)
    write_release_notes(
        args.assets,
        args.output,
        revision=args.commit,
        version=args.version,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
