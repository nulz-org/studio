"""GitHub Release body sanitization and multi-release changelog aggregation."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from nulz._updater_types import ReleaseInfo, SemVer, parse_semver

if TYPE_CHECKING:
    from collections.abc import Sequence

_MD_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_MD_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:"
    r"build from commit\b.*"
    r"|changes since\b.*"
    r"|up to \d+ recent commits\.?"
    r"|the checksums are also available in\b.*"
    r")$",
    re.IGNORECASE,
)
_BOILERPLATE_SECTIONS: frozenset[str] = frozenset(
    {"artifacts", "checksums", "sha-256", "sha256", "downloads"}
)
_BULLET_COMMIT_SUFFIX_RE = re.compile(
    r"^(\s*[-*+]\s+.+?)\s+\((?:`?[0-9a-fA-F]{7,40}`?|\[`?[0-9a-fA-F]{7,40}`?\]\([^)]+\))\)\s*$"
)


class _FenceTracker:
    __slots__ = ("char", "in_fence", "length")

    def __init__(self) -> None:
        self.in_fence = False
        self.char = ""
        self.length = 0

    def step(self, line: str) -> bool:
        """Advance fence state for ``line``; return True if ``line`` is a fence marker."""
        fence_match = _MD_FENCE_RE.match(line)
        if fence_match is None:
            return False
        token = fence_match.group(1)
        trailing = line[fence_match.end() :]
        if not self.in_fence:
            if not (token[0] == "`" and "`" in trailing):
                self.in_fence = True
                self.char = token[0]
                self.length = len(token)
                return True
            return False
        if token[0] == self.char and len(token) >= self.length and line.strip() == token:
            self.in_fence = False
            self.char = ""
            self.length = 0
        return True


def _normalize_blank_lines(lines: list[str]) -> str:
    normalized: list[str] = []
    prev_blank = True
    for line in lines:
        if not line.strip():
            if not prev_blank:
                normalized.append("")
                prev_blank = True
            continue
        normalized.append(line.rstrip())
        prev_blank = False
    while normalized and not normalized[-1]:
        normalized.pop()
    return "\n".join(normalized)


def _update_skip_section(raw_line: str, skip_level: int | None) -> tuple[int | None, bool]:
    """Update boilerplate section state; return ``(new_skip_level, should_skip_line)``."""
    heading_match = _MD_HEADING_RE.match(raw_line)
    if heading_match is not None:
        level = len(heading_match.group(1))
        title = heading_match.group(2).strip().lower()
        if skip_level is not None and level <= skip_level:
            skip_level = None
        if skip_level is not None:
            return skip_level, True
        if title in _BOILERPLATE_SECTIONS:
            return level, True
        return None, False
    if skip_level is not None:
        return skip_level, True
    stripped = raw_line.strip()
    if stripped and _BOILERPLATE_LINE_RE.fullmatch(stripped):
        return None, True
    return None, False


def extract_changelog_markdown(body: str) -> str:
    """Return only human-readable changelog entries from a GitHub Release body.

    Strips automated build metadata headers, the Artifacts/checksums table section,
    checksum footer lines, and trailing short commit hashes on bullet items while
    leaving hand-written release notes intact.
    """
    if not body or not body.strip():
        return ""
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept: list[str] = []
    fence = _FenceTracker()
    skip_section_level: int | None = None

    for raw_line in lines:
        if fence.step(raw_line):
            if skip_section_level is None:
                kept.append(raw_line)
            continue
        if not fence.in_fence:
            skip_section_level, skip_line = _update_skip_section(raw_line, skip_section_level)
            if skip_line:
                continue
            bullet_match = _BULLET_COMMIT_SUFFIX_RE.match(raw_line)
            kept.append(bullet_match.group(1) if bullet_match is not None else raw_line)
        elif skip_section_level is None:
            kept.append(raw_line)

    return _normalize_blank_lines(kept)


def _demote_markdown_headings(cleaned: str) -> str:
    demoted_lines: list[str] = []
    fence = _FenceTracker()
    for ln in cleaned.splitlines():
        if fence.step(ln) or fence.in_fence:
            demoted_lines.append(ln)
            continue
        hm = _MD_HEADING_RE.match(ln)
        if hm is not None:
            lvl = min(6, len(hm.group(1)) + 1)
            demoted_lines.append(f"{'#' * lvl} {hm.group(2)}")
        else:
            demoted_lines.append(ln)
    return "\n".join(demoted_lines)


def _format_release_section(rel: ReleaseInfo) -> str | None:
    cleaned = extract_changelog_markdown(rel.body)
    if not cleaned:
        return None
    first_line = cleaned.splitlines()[0].strip().lower()
    ver_tag = f"v{rel.version}".lower()
    if first_line.startswith("#") and ver_tag in first_line:
        return cleaned
    return f"## v{rel.version}\n\n{_demote_markdown_headings(cleaned)}"


def build_combined_changelog(
    releases: Sequence[ReleaseInfo],
    *,
    current_version: str,
    latest: ReleaseInfo | None = None,
) -> str:
    """Aggregate cleaned changelogs between ``current_version`` and ``latest`` (newest first)."""
    try:
        cur_sv = parse_semver(current_version)
    except ValueError:
        return extract_changelog_markdown(latest.body) if latest is not None else ""

    max_sv = latest.semver if latest is not None else None
    included: list[ReleaseInfo] = []
    seen_versions: set[SemVer] = set()
    for rel in sorted(releases, key=lambda item: item.semver, reverse=True):
        if rel.semver <= cur_sv or (max_sv is not None and rel.semver > max_sv):
            continue
        if rel.semver not in seen_versions:
            seen_versions.add(rel.semver)
            included.append(rel)

    if not included:
        return extract_changelog_markdown(latest.body) if latest is not None else ""
    if len(included) == 1:
        return extract_changelog_markdown(included[0].body)

    sections = [
        section for rel in included if (section := _format_release_section(rel)) is not None
    ]
    if sections:
        return "\n\n".join(sections)
    return extract_changelog_markdown(latest.body) if latest is not None else ""
