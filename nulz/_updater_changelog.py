"""GitHub Release body sanitization and multi-release changelog aggregation.

Shared across application and external plugin updates, including tag- and
timestamp-bounded aggregation for rolling builds that share a SemVer.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Protocol

from nulz._updater_types import SemVer, _published_sort_key, parse_semver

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


class ChangelogReleaseLike(Protocol):
    """Minimal structural interface satisfied by ``ReleaseInfo`` and ``PluginReleaseInfo``."""

    @property
    def version(self) -> str: ...

    @property
    def tag_name(self) -> str: ...

    @property
    def published_at(self) -> str: ...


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


def _release_body(rel: ChangelogReleaseLike) -> str:
    raw = getattr(rel, "body", None)
    if isinstance(raw, str):
        return raw
    notes = getattr(rel, "notes", None)
    return notes if isinstance(notes, str) else ""


def _release_semver(rel: ChangelogReleaseLike) -> SemVer | None:
    cached = getattr(rel, "semver", None)
    if isinstance(cached, SemVer):
        return cached
    try:
        return parse_semver(rel.version)
    except ValueError:
        return None


def _format_release_section(
    rel: ChangelogReleaseLike,
    *,
    include_tag: bool = False,
) -> str | None:
    cleaned = extract_changelog_markdown(_release_body(rel))
    if not cleaned:
        return None
    first_line = cleaned.splitlines()[0].strip().lower()
    ver_tag = f"v{rel.version}".lower()
    tag_suffix = f" ({rel.tag_name})" if (include_tag and rel.tag_name) else ""
    if not tag_suffix and first_line.startswith("#") and ver_tag in first_line:
        return cleaned
    if tag_suffix and first_line.startswith("#") and rel.tag_name.lower() in first_line:
        return cleaned
    return f"## v{rel.version}{tag_suffix}\n\n{_demote_markdown_headings(cleaned)}"


def _resolve_current_timestamp(
    parsed: Sequence[tuple[SemVer, float, ChangelogReleaseLike]],
    *,
    norm_cur_tag: str,
    current_published_at: str,
) -> float:
    cur_ts = _published_sort_key(current_published_at)
    if norm_cur_tag and cur_ts <= 0.0:
        for _sv, rel_ts, rel in parsed:
            if rel.tag_name == norm_cur_tag and rel_ts > 0.0:
                return rel_ts
    return cur_ts


def _release_within_bounds(  # noqa: PLR0913
    sv: SemVer,
    rel_ts: float,
    rel: ChangelogReleaseLike,
    *,
    cur_sv: SemVer,
    cur_ts: float,
    norm_cur_tag: str,
    max_sv: SemVer | None,
    max_ts: float,
    latest: ChangelogReleaseLike | None,
    dedupe_by_tag: bool,
) -> bool:
    if max_sv is not None and (
        sv > max_sv or (dedupe_by_tag and sv == max_sv and max_ts > 0.0 and rel_ts > max_ts)
    ):
        return False
    if sv < cur_sv:
        return False
    if sv > cur_sv:
        return True
    if not dedupe_by_tag or (norm_cur_tag and rel.tag_name == norm_cur_tag):
        return False
    if cur_ts > 0.0:
        return rel_ts > cur_ts
    return latest is None or rel.tag_name == latest.tag_name


def _select_releases_between(  # noqa: PLR0913
    releases: Sequence[ChangelogReleaseLike],
    *,
    cur_sv: SemVer,
    latest: ChangelogReleaseLike | None,
    current_tag: str,
    current_published_at: str,
    dedupe_by_tag: bool,
) -> list[ChangelogReleaseLike]:
    parsed = [
        (sv, _published_sort_key(rel.published_at), rel)
        for rel in releases
        if (sv := _release_semver(rel)) is not None
    ]
    parsed.sort(key=lambda item: (item[0], item[1], item[2].tag_name), reverse=True)

    max_sv = _release_semver(latest) if latest is not None else None
    max_ts = _published_sort_key(latest.published_at) if latest is not None else 0.0
    norm_cur_tag = current_tag.strip()
    cur_ts = _resolve_current_timestamp(
        parsed,
        norm_cur_tag=norm_cur_tag,
        current_published_at=current_published_at,
    )

    included: list[ChangelogReleaseLike] = []
    seen_keys: set[object] = set()
    for sv, rel_ts, rel in parsed:
        if not _release_within_bounds(
            sv,
            rel_ts,
            rel,
            cur_sv=cur_sv,
            cur_ts=cur_ts,
            norm_cur_tag=norm_cur_tag,
            max_sv=max_sv,
            max_ts=max_ts,
            latest=latest,
            dedupe_by_tag=dedupe_by_tag,
        ):
            continue
        dedupe_key: object = (
            ("tag", rel.tag_name) if (dedupe_by_tag and rel.tag_name) else ("sv", sv)
        )
        if dedupe_key not in seen_keys:
            seen_keys.add(dedupe_key)
            included.append(rel)
    return included


def build_combined_changelog(  # noqa: PLR0913
    releases: Sequence[ChangelogReleaseLike],
    *,
    current_version: str,
    latest: ChangelogReleaseLike | None = None,
    current_tag: str = "",
    current_published_at: str = "",
    dedupe_by_tag: bool = False,
) -> str:
    """Aggregate cleaned changelogs between ``current_version`` and ``latest`` (newest first).

    When ``dedupe_by_tag=True``, rolling releases sharing ``current_version`` with
    newer tags/timestamps are included and deduplicated by ``tag_name`` rather than
    SemVer alone.
    """
    try:
        cur_sv = parse_semver(current_version)
    except ValueError:
        return extract_changelog_markdown(_release_body(latest)) if latest is not None else ""

    included = _select_releases_between(
        releases,
        cur_sv=cur_sv,
        latest=latest,
        current_tag=current_tag,
        current_published_at=current_published_at,
        dedupe_by_tag=dedupe_by_tag,
    )
    if not included:
        return extract_changelog_markdown(_release_body(latest)) if latest is not None else ""
    if len(included) == 1:
        return extract_changelog_markdown(_release_body(included[0]))

    version_counts: dict[str, int] = {}
    for rel in included:
        version_counts[rel.version] = version_counts.get(rel.version, 0) + 1

    sections = [
        section
        for rel in included
        if (
            section := _format_release_section(
                rel,
                include_tag=dedupe_by_tag and version_counts.get(rel.version, 0) > 1,
            )
        )
        is not None
    ]
    if sections:
        return "\n\n".join(sections)
    return extract_changelog_markdown(_release_body(latest)) if latest is not None else ""
