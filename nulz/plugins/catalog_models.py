"""Plugin catalog data models, local/remote catalog cache, install metadata, and release lookup."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz._updater_types import _published_sort_key, versions_equal
from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    PluginManifest,
    is_api_compatible,
    parse_api_version,
    validate_plugin_id,
)
from nulz.plugins.catalog_net import (
    ALLOWED_DOWNLOAD_HOSTS,
    ALLOWED_WEB_HOSTS,
    CATALOG_SCHEMA_VERSION,
    CATALOG_TRANSPORT_ERRORS,
    CATALOG_USER_AGENT,
    CHECKSUM_FILENAMES,
    DEFAULT_PLUGIN_RELEASES_PER_PAGE,
    DEFAULT_RELEASE_TIMEOUT,
    INSTALL_META_FILENAME,
    MAX_PLUGIN_RELEASE_PAGES,
    PluginCatalogError,
    ReleaseETagCache,
    SemVer,
    UpdateStatus,
    _validate_github_repo,
    _validate_https_url,
    fetch_paginated_releases_json,
    parse_api_digest,
    parse_semver,
)

if TYPE_CHECKING:
    import threading

_TRAILING_SEMVER_RE = re.compile(
    r"(?:^|[-_/])v?((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)$"
)


@dataclass(frozen=True)
class ReleaseApiVersionRule:
    """Minimum plugin SemVer -> required Plugin API version mapping rule."""

    min_version: str
    api_version: str

    def __post_init__(self) -> None:
        sv = parse_semver(str(self.min_version or "").strip())
        api = str(self.api_version or "").strip()
        parse_api_version(api)
        object.__setattr__(self, "min_version", sv.canonical)
        object.__setattr__(self, "api_version", api)

    @property
    def semver(self) -> SemVer:
        return parse_semver(self.min_version)

    def to_dict(self) -> dict[str, str]:
        return {"min_version": self.min_version, "api_version": self.api_version}


def _normalize_release_api_rules(
    raw_rules: object,
    *,
    entry_label: str,
) -> tuple[ReleaseApiVersionRule, ...]:
    if raw_rules is None:
        return ()
    if isinstance(raw_rules, (str, bytes)) or not isinstance(raw_rules, Sequence):
        raise ValueError(f"catalog entry {entry_label!r}: 'release_api_versions' must be a list")
    deduped: dict[SemVer, ReleaseApiVersionRule] = {}
    for raw_rule in raw_rules:
        if isinstance(raw_rule, ReleaseApiVersionRule):
            rule = raw_rule
        elif isinstance(raw_rule, Mapping):
            rule = ReleaseApiVersionRule(
                min_version=str(raw_rule.get("min_version") or ""),
                api_version=str(raw_rule.get("api_version") or ""),
            )
        else:
            raise TypeError(
                f"catalog entry {entry_label!r}: release_api_versions items must be objects"
            )
        deduped[rule.semver] = rule
    return tuple(deduped[sv] for sv in sorted(deduped))


@dataclass(frozen=True)
class CatalogEntry:
    """Declarative entry describing a downloadable external plugin."""

    plugin_id: str
    name: str
    description: str = ""
    author: str = ""
    github_repo: str = ""
    asset_prefix: str = ""
    asset_suffix: str = ".zip"
    api_version: str = "1.0"
    capabilities: tuple[str, ...] = ()
    homepage: str = ""
    tags: tuple[str, ...] = ()
    release_api_versions: tuple[ReleaseApiVersionRule, ...] = ()

    def __post_init__(self) -> None:
        norm_id = validate_plugin_id(self.plugin_id)
        object.__setattr__(self, "plugin_id", norm_id)
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError(f"catalog entry {norm_id!r}: name must be non-empty")
        parse_api_version(self.api_version)
        if self.github_repo:
            object.__setattr__(self, "github_repo", _validate_github_repo(self.github_repo))
        suffix = str(self.asset_suffix or ".zip").strip() or ".zip"
        object.__setattr__(self, "asset_suffix", suffix)
        object.__setattr__(self, "asset_prefix", str(self.asset_prefix or "").strip())
        object.__setattr__(self, "description", str(self.description or "").strip())
        object.__setattr__(self, "author", str(self.author or "").strip())
        object.__setattr__(self, "homepage", str(self.homepage or "").strip())
        object.__setattr__(
            self, "capabilities", tuple(str(c).strip() for c in self.capabilities if str(c).strip())
        )
        object.__setattr__(self, "tags", tuple(str(t).strip() for t in self.tags if str(t).strip()))
        object.__setattr__(
            self,
            "release_api_versions",
            _normalize_release_api_rules(self.release_api_versions, entry_label=norm_id),
        )

    def api_version_for_release(self, version: str | SemVer) -> str:
        """Resolve effective required Plugin API version for ``version``."""
        sv = version if isinstance(version, SemVer) else parse_semver(version)
        sv_core = (sv.major, sv.minor, sv.patch)
        has_pre_for_core = bool(sv.prerelease) and any(
            r.semver.prerelease and (r.semver.major, r.semver.minor, r.semver.patch) == sv_core
            for r in self.release_api_versions
        )
        matched: str | None = None
        for rule in self.release_api_versions:
            rsv = rule.semver
            r_core = (rsv.major, rsv.minor, rsv.patch)
            if r_core > sv_core:
                break
            if rsv <= sv or (
                sv.prerelease and not has_pre_for_core and not rsv.prerelease and r_core == sv_core
            ):
                matched = rule.api_version
        return matched if matched is not None else self.api_version

    def has_compatible_api_version(self, host_api_version: str = PLUGIN_API_VERSION) -> bool:
        """Return True if the base entry or any release rule is compatible with the host API."""
        return is_api_compatible(self.api_version, host_api_version) or any(
            is_api_compatible(r.api_version, host_api_version) for r in self.release_api_versions
        )

    def min_api_version(self) -> str:
        """Return the lowest Plugin API version referenced by this catalog entry."""
        candidates = [self.api_version, *(r.api_version for r in self.release_api_versions)]
        return min(candidates, key=parse_api_version)

    def to_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "plugin_id": self.plugin_id,
            "name": self.name,
            "description": self.description,
            "author": self.author,
            "github_repo": self.github_repo,
            "asset_prefix": self.asset_prefix,
            "asset_suffix": self.asset_suffix,
            "api_version": self.api_version,
            "capabilities": list(self.capabilities),
            "homepage": self.homepage,
            "tags": list(self.tags),
        }
        if self.release_api_versions:
            doc["release_api_versions"] = [r.to_dict() for r in self.release_api_versions]
        return doc


@dataclass(frozen=True)
class PluginReleaseIdentity:
    """Composite identity distinguishing rolling builds sharing a SemVer."""

    plugin_id: str
    version: str
    release_tag: str = ""
    sha256: str = ""


@dataclass(frozen=True)
class PluginInstallMeta:
    """Install provenance stored in ``<install_dir>/.install-meta.json``."""

    plugin_id: str
    version: str
    api_version: str = "1.0"
    github_repo: str = ""
    asset_prefix: str = ""
    asset_suffix: str = ".zip"
    release_tag: str = ""
    asset_name: str = ""
    sha256: str = ""
    installed_at: str = ""
    source: str = "catalog"

    def release_identity(self) -> PluginReleaseIdentity:
        return PluginReleaseIdentity(
            plugin_id=self.plugin_id,
            version=self.version,
            release_tag=self.release_tag,
            sha256=self.sha256,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "version": self.version,
            "api_version": self.api_version,
            "github_repo": self.github_repo,
            "asset_prefix": self.asset_prefix,
            "asset_suffix": self.asset_suffix,
            "release_tag": self.release_tag,
            "asset_name": self.asset_name,
            "sha256": self.sha256,
            "installed_at": self.installed_at,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PluginInstallMeta:
        if not isinstance(raw, Mapping):
            raise ValueError("install metadata must be a JSON object")
        pid = validate_plugin_id(str(raw.get("plugin_id") or ""))
        ver = str(raw.get("version") or "").strip()
        if not ver:
            raise ValueError(f"install metadata for {pid!r} missing version")
        api_ver = str(raw.get("api_version") or "1.0").strip()
        parse_api_version(api_ver)
        repo = str(raw.get("github_repo") or "").strip()
        if repo:
            repo = _validate_github_repo(repo)
        return cls(
            plugin_id=pid,
            version=ver,
            api_version=api_ver,
            github_repo=repo,
            asset_prefix=str(raw.get("asset_prefix") or "").strip(),
            asset_suffix=str(raw.get("asset_suffix") or ".zip").strip() or ".zip",
            release_tag=str(raw.get("release_tag") or "").strip(),
            asset_name=str(raw.get("asset_name") or "").strip(),
            sha256=str(raw.get("sha256") or "").strip().lower(),
            installed_at=str(raw.get("installed_at") or "").strip(),
            source=str(raw.get("source") or "catalog").strip() or "catalog",
        )


def plugin_skip_key(version: str, release_tag: str = "", sha256: str = "") -> str:
    """Build the canonical per-plugin skip identifier including rolling tags and digests."""
    ver = str(version or "").strip()
    tag = str(release_tag or "").strip()
    sha = str(sha256 or "").strip().lower()
    base = f"{ver}@{tag}" if (ver and tag) else (tag or ver)
    if base and sha:
        return f"{base}#{sha[:12]}"
    return base


def is_plugin_release_skipped(
    plugin_id: str,
    version: str,
    release_tag: str = "",
    skipped_releases: Mapping[str, str] | None = None,
    *,
    sha256: str = "",
) -> bool:
    """Return True when ``(plugin_id, version, release_tag, sha256)`` matches a skipped token."""
    if skipped_releases is None or not skipped_releases:
        return False
    raw_token = skipped_releases.get(str(plugin_id or "").strip().lower())
    token = raw_token.strip() if isinstance(raw_token, str) else ""
    if not token:
        return False
    norm_tag = str(release_tag or "").strip()
    if "#" in token:
        norm_sha = str(sha256 or "").strip().lower()
        if not norm_sha:
            return False
        composite = plugin_skip_key(version, norm_tag, norm_sha)
        return token == composite or bool(norm_tag and token == f"{norm_tag}#{norm_sha[:12]}")
    base = plugin_skip_key(version, norm_tag)
    return (
        bool(base and token == base)
        or bool(norm_tag and token == norm_tag)
        or bool(not norm_tag and version and versions_equal(version, token))
    )


@dataclass(frozen=True)
class PluginReleaseInfo:
    """Resolved compatible GitHub Release for a catalog plugin."""

    plugin_id: str
    github_repo: str
    tag_name: str
    version: str
    asset_name: str
    asset_url: str
    asset_size: int
    checksums_name: str
    checksums_url: str
    api_version: str = "1.0"
    published_at: str = ""
    html_url: str = ""
    notes: str = ""
    prerelease: bool = False
    asset_api_digest: str = ""

    @property
    def api_sha256(self) -> str:
        norm = parse_api_digest(self.asset_api_digest)
        return norm.split(":", 1)[1].lower() if norm else ""

    @property
    def body(self) -> str:
        return self.notes

    @property
    def semver(self) -> SemVer:
        return parse_semver(self.version)

    @property
    def skip_key(self) -> str:
        return plugin_skip_key(self.version, self.tag_name, self.api_sha256)

    def release_identity(self, *, sha256: str = "") -> PluginReleaseIdentity:
        return PluginReleaseIdentity(
            plugin_id=self.plugin_id,
            version=self.version,
            release_tag=self.tag_name,
            sha256=(sha256 or self.api_sha256).lower(),
        )


@dataclass(frozen=True)
class PluginUpdateInfo:
    """Update status for one installed external plugin."""

    plugin_id: str
    installed_version: str
    latest_version: str = ""
    status: UpdateStatus = "up_to_date"
    release: PluginReleaseInfo | None = None
    github_repo: str = ""
    error: str = ""
    installed_tag: str = ""
    installed_sha256: str = ""
    remote_sha256: str = ""
    releases_between: tuple[PluginReleaseInfo, ...] = ()
    changelog_markdown: str = ""
    skipped: bool = False
    display_name: str = ""

    @property
    def effective_remote_sha256(self) -> str:
        if self.remote_sha256:
            return self.remote_sha256.strip().lower()
        if self.release is not None and self.release.api_sha256:
            return self.release.api_sha256
        return ""

    @property
    def skip_key(self) -> str:
        tag = self.release.tag_name if self.release is not None else ""
        return plugin_skip_key(self.latest_version, tag, self.effective_remote_sha256)

    @property
    def should_notify(self) -> bool:
        return self.status == "update_available" and not self.skipped and self.release is not None


@dataclass(frozen=True)
class PluginInstallResult:
    """Outcome of installing or upgrading a plugin from the catalog."""

    ok: bool
    plugin_id: str
    version: str
    install_path: Path
    sha256: str
    manifest: PluginManifest
    meta: PluginInstallMeta
    upgraded: bool = False
    previous_version: str = ""
    detail: str = ""


def _parse_catalog_payload(raw: object) -> tuple[CatalogEntry, ...]:
    if not isinstance(raw, Mapping):
        raise PluginCatalogError("plugin catalog payload must be a JSON object")
    schema = str(raw.get("schema_version") or "").strip()
    if schema != CATALOG_SCHEMA_VERSION:
        raise PluginCatalogError(
            f"unsupported plugin catalog schema_version {schema!r} "
            f"(expected {CATALOG_SCHEMA_VERSION!r})"
        )
    raw_plugins = raw.get("plugins")
    if not isinstance(raw_plugins, list):
        raise PluginCatalogError("plugin catalog must contain a 'plugins' list")
    entries: list[CatalogEntry] = []
    seen_ids: set[str] = set()
    for item in raw_plugins:
        if not isinstance(item, Mapping):
            continue
        raw_rules = item.get("release_api_versions")
        try:
            rules = _normalize_release_api_rules(
                raw_rules, entry_label=str(item.get("plugin_id") or "")
            )
        except (TypeError, ValueError) as exc:
            raise PluginCatalogError(f"invalid release_api_versions: {exc}") from exc
        entry = CatalogEntry(
            plugin_id=str(item.get("plugin_id") or ""),
            name=str(item.get("name") or ""),
            description=str(item.get("description") or ""),
            author=str(item.get("author") or ""),
            github_repo=str(item.get("github_repo") or ""),
            asset_prefix=str(item.get("asset_prefix") or ""),
            asset_suffix=str(item.get("asset_suffix") or ".zip"),
            api_version=str(item.get("api_version") or "1.0"),
            capabilities=tuple(item.get("capabilities") or ()),
            homepage=str(item.get("homepage") or ""),
            tags=tuple(item.get("tags") or ()),
            release_api_versions=rules,
        )
        if entry.plugin_id not in seen_ids:
            seen_ids.add(entry.plugin_id)
            entries.append(entry)
    return tuple(entries)


def load_bundled_catalog() -> tuple[CatalogEntry, ...]:
    """Load the bundled ``plugin-catalog.json`` shipped alongside this module."""
    catalog_path = Path(__file__).with_name("plugin-catalog.json")
    raw = json.loads(catalog_path.read_text(encoding="utf-8"))
    return _parse_catalog_payload(raw)


def _safe_asset_name(name: str) -> str | None:
    cleaned = str(name or "").strip()
    if (
        not cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or cleaned in {".", ".."}
        or Path(cleaned).name != cleaned
    ):
        return None
    return cleaned


def _extract_release_semver(
    tag_name: str,
    asset_name: str,
    asset_prefix: str,
    asset_suffix: str,
) -> SemVer | None:
    try:
        return parse_semver(tag_name)
    except ValueError:
        pass
    if asset_name:
        trimmed = asset_name
        if asset_prefix and trimmed.startswith(asset_prefix):
            trimmed = trimmed[len(asset_prefix) :]
        if asset_suffix and trimmed.endswith(asset_suffix):
            trimmed = trimmed[: -len(asset_suffix)]
        trimmed = trimmed.lstrip("-_")
        if trimmed:
            try:
                return parse_semver(trimmed)
            except ValueError:
                pass
    match = _TRAILING_SEMVER_RE.search(tag_name.strip())
    if match is not None:
        try:
            return parse_semver(match.group(1))
        except ValueError:
            pass
    return None


def _select_release_assets(
    raw_assets: list[Any],
    *,
    prefix: str,
    suffix: str,
) -> tuple[tuple[str, str, int, str] | None, tuple[str, str] | None]:
    matched_plugin_asset: tuple[str, str, int, str] | None = None
    checksum_asset: tuple[str, str] | None = None
    for asset in raw_assets:
        if not isinstance(asset, Mapping):
            continue
        name = _safe_asset_name(str(asset.get("name") or ""))
        url = str(asset.get("browser_download_url") or "").strip()
        if name is None or not url:
            continue
        try:
            safe_url = _validate_https_url(
                url,
                allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
                label=f"asset URL ({name})",
            )
        except PluginCatalogError:
            continue
        lower_name = name.lower()
        if lower_name in CHECKSUM_FILENAMES:
            if checksum_asset is None or lower_name == "sha256sums.txt":
                checksum_asset = (name, safe_url)
            continue
        if (
            matched_plugin_asset is None
            and ((not prefix) or name.startswith(prefix))
            and name.endswith(suffix)
        ):
            raw_size = asset.get("size", 0)
            size = (
                int(raw_size)
                if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0
                else 0
            )
            api_digest = parse_api_digest(asset.get("digest"))
            matched_plugin_asset = (name, safe_url, size, api_digest)
    return matched_plugin_asset, checksum_asset


def _candidate_from_release(
    rel: object,
    entry: CatalogEntry,
    repo: str,
    *,
    include_prereleases: bool,
    host_api_version: str | None = None,
) -> tuple[SemVer, PluginReleaseInfo] | None:
    if not isinstance(rel, Mapping) or rel.get("draft"):
        return None
    is_pre = bool(rel.get("prerelease", False))
    tag_name = str(rel.get("tag_name") or "").strip()
    raw_assets = rel.get("assets")
    if (is_pre and not include_prereleases) or not isinstance(raw_assets, list):
        return None

    matched_plugin_asset, checksum_asset = _select_release_assets(
        raw_assets, prefix=entry.asset_prefix, suffix=entry.asset_suffix
    )
    if matched_plugin_asset is None or checksum_asset is None:
        return None

    sv = _extract_release_semver(
        tag_name, matched_plugin_asset[0], entry.asset_prefix, entry.asset_suffix
    )
    if sv is None or (sv.prerelease and not include_prereleases):
        return None
    rel_api = entry.api_version_for_release(sv)
    if host_api_version is not None and not is_api_compatible(rel_api, host_api_version):
        return None

    html_url = str(rel.get("html_url") or "").strip()
    if html_url:
        try:
            html_url = _validate_https_url(
                html_url,
                allowed_hosts=ALLOWED_WEB_HOSTS,
                label="release html_url",
            )
        except PluginCatalogError:
            html_url = ""

    info = PluginReleaseInfo(
        plugin_id=entry.plugin_id,
        github_repo=repo,
        tag_name=tag_name,
        version=sv.canonical,
        asset_name=matched_plugin_asset[0],
        asset_url=matched_plugin_asset[1],
        asset_size=matched_plugin_asset[2],
        checksums_name=checksum_asset[0],
        checksums_url=checksum_asset[1],
        api_version=rel_api,
        published_at=str(rel.get("published_at") or "").strip(),
        html_url=html_url,
        notes=str(rel.get("body") or "").strip(),
        prerelease=is_pre or bool(sv.prerelease),
        asset_api_digest=matched_plugin_asset[3],
    )
    return sv, info


def _parse_plugin_releases(
    raw_items: Sequence[object],
    entry: CatalogEntry,
    repo: str,
    *,
    include_prereleases: bool,
    host_api_version: str | None = None,
) -> list[PluginReleaseInfo]:
    candidates: list[tuple[SemVer, float, PluginReleaseInfo]] = []
    for rel in raw_items:
        cand = _candidate_from_release(
            rel,
            entry,
            repo,
            include_prereleases=include_prereleases,
            host_api_version=host_api_version,
        )
        if cand is not None:
            sv, info = cand
            candidates.append((sv, _published_sort_key(info.published_at), info))
    candidates.sort(key=lambda item: (item[0], item[1], item[2].tag_name), reverse=True)
    return [item[2] for item in candidates]


def resolve_plugin_releases(  # noqa: PLR0913
    entry: CatalogEntry,
    *,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    timeout: float = DEFAULT_RELEASE_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
    current_version: str = "",
    current_tag: str = "",
    per_page: int = DEFAULT_PLUGIN_RELEASES_PER_PAGE,
    max_pages: int = MAX_PLUGIN_RELEASE_PAGES,
) -> tuple[list[PluginReleaseInfo], bool]:
    """Query GitHub Releases for ``entry`` with Link pagination and ETag/304 caching.

    Returns ``(compatible_releases_newest_first, all_pages_not_modified)``.
    """
    if not entry.github_repo:
        raise PluginCatalogError(f"catalog entry {entry.plugin_id!r} does not define a github_repo")
    if not entry.has_compatible_api_version(host_api_version):
        raise PluginCatalogError(
            f"plugin {entry.plugin_id!r} requires API {entry.min_api_version()}, "
            f"incompatible with host API {host_api_version}"
        )
    repo = _validate_github_repo(entry.github_repo)
    cur_sv: SemVer | None = None
    if current_version:
        with suppress(ValueError):
            cur_sv = parse_semver(current_version)
    norm_cur_tag = current_tag.strip()

    def _should_stop(raw_items: list[object], page_next: str | None) -> bool:
        parsed = _parse_plugin_releases(
            raw_items,
            entry,
            repo,
            include_prereleases=include_prereleases,
            host_api_version=host_api_version,
        )
        if not parsed:
            return page_next is None
        if cur_sv is None or page_next is None:
            return True
        covered_tag = bool(norm_cur_tag) and any(r.tag_name == norm_cur_tag for r in parsed)
        covered_ver = min(r.semver for r in parsed) < cur_sv or (
            not norm_cur_tag and min(r.semver for r in parsed) <= cur_sv
        )
        return covered_tag or covered_ver

    raw_items, not_modified = fetch_paginated_releases_json(
        repo,
        per_page=per_page,
        max_pages=max_pages,
        user_agent=CATALOG_USER_AGENT,
        timeout=timeout,
        opener_factory=opener_factory,
        urlopen_fn=urlopen_fn,
        cancel_event=cancel_event,
        etag_cache=etag_cache,
        stop_predicate=_should_stop,
        errors=CATALOG_TRANSPORT_ERRORS,
    )
    releases = _parse_plugin_releases(
        raw_items,
        entry,
        repo,
        include_prereleases=include_prereleases,
        host_api_version=host_api_version,
    )
    if not releases:
        pat = f"{entry.asset_prefix}*{entry.asset_suffix}"
        raise PluginCatalogError(
            f"no compatible release for host API {host_api_version} with matching asset "
            f"({pat}) and SHA256SUMS.txt found in {repo}"
        )
    return releases, not_modified


def resolve_latest_release(  # noqa: PLR0913
    entry: CatalogEntry,
    *,
    urlopen_fn: Callable[..., Any] | None = None,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    timeout: float = DEFAULT_RELEASE_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
    cancel_event: threading.Event | None = None,
    etag_cache: ReleaseETagCache | None = None,
) -> PluginReleaseInfo:
    """Query GitHub Releases API for ``entry`` and return the newest compatible release."""
    releases, _not_modified = resolve_plugin_releases(
        entry,
        urlopen_fn=urlopen_fn,
        opener_factory=opener_factory,
        timeout=timeout,
        include_prereleases=include_prereleases,
        host_api_version=host_api_version,
        cancel_event=cancel_event,
        etag_cache=etag_cache,
    )
    return releases[0]


def read_install_meta(plugin_dir: Path | str) -> PluginInstallMeta | None:
    """Read ``<plugin_dir>/.install-meta.json`` if present and valid."""
    meta_path = Path(plugin_dir) / INSTALL_META_FILENAME
    if not meta_path.is_file() or meta_path.is_symlink():
        return None
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        return PluginInstallMeta.from_dict(raw)
    except Exception:  # noqa: BLE001
        return None


def write_install_meta(plugin_dir: Path | str, meta: PluginInstallMeta) -> None:
    """Atomically write ``<plugin_dir>/.install-meta.json``."""
    target_dir = Path(plugin_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    meta_path = target_dir / INSTALL_META_FILENAME
    payload = json.dumps(meta.to_dict(), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".install_meta_", suffix=".tmp", dir=target_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        tmp_path.replace(meta_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


from nulz.plugins.catalog_remote import (  # noqa: E402
    default_catalog_cache_path,
    fetch_remote_catalog,
    load_cached_catalog,
    refresh_catalog_from_github_releases,
    refresh_remote_catalog_cache,
    save_catalog_cache,
)

__all__ = [
    "CatalogEntry",
    "PluginInstallMeta",
    "PluginInstallResult",
    "PluginReleaseIdentity",
    "PluginReleaseInfo",
    "PluginUpdateInfo",
    "ReleaseApiVersionRule",
    "default_catalog_cache_path",
    "fetch_remote_catalog",
    "is_plugin_release_skipped",
    "load_bundled_catalog",
    "load_cached_catalog",
    "plugin_skip_key",
    "read_install_meta",
    "refresh_catalog_from_github_releases",
    "refresh_remote_catalog_cache",
    "resolve_latest_release",
    "resolve_plugin_releases",
    "save_catalog_cache",
    "write_install_meta",
]
