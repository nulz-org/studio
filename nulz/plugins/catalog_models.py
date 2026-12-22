"""Plugin catalog data models, manifest loading, install metadata, and GitHub release resolution."""

from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.error
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    PluginManifest,
    is_api_compatible,
    parse_api_version,
    validate_plugin_id,
)
from nulz.plugins.catalog_net import (
    ALLOWED_API_HOSTS,
    ALLOWED_DOWNLOAD_HOSTS,
    CATALOG_SCHEMA_VERSION,
    CHECKSUM_FILENAMES,
    DEFAULT_CATALOG_TIMEOUT,
    DEFAULT_RELEASE_TIMEOUT,
    INSTALL_META_FILENAME,
    MAX_API_RESPONSE_BYTES,
    PluginCatalogError,
    SemVer,
    UpdateStatus,
    _fetch_bytes,
    _validate_github_repo,
    _validate_https_url,
    parse_semver,
)

_TRAILING_SEMVER_RE = re.compile(
    r"(?:^|[-_/])v?((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)$"
)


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
    api_version: str = PLUGIN_API_VERSION
    capabilities: tuple[str, ...] = ()
    homepage: str = ""
    tags: tuple[str, ...] = ()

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
            self,
            "capabilities",
            tuple(str(c).strip() for c in self.capabilities if str(c).strip()),
        )
        object.__setattr__(
            self,
            "tags",
            tuple(str(t).strip() for t in self.tags if str(t).strip()),
        )


@dataclass(frozen=True)
class PluginInstallMeta:
    """Install provenance stored in ``<install_dir>/.install-meta.json``."""

    plugin_id: str
    version: str
    api_version: str = PLUGIN_API_VERSION
    github_repo: str = ""
    asset_prefix: str = ""
    asset_suffix: str = ".zip"
    release_tag: str = ""
    asset_name: str = ""
    sha256: str = ""
    installed_at: str = ""
    source: str = "catalog"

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
        api_ver = str(raw.get("api_version") or PLUGIN_API_VERSION).strip()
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
    api_version: str = PLUGIN_API_VERSION
    published_at: str = ""
    html_url: str = ""
    notes: str = ""
    prerelease: bool = False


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
        entry = CatalogEntry(
            plugin_id=str(item.get("plugin_id") or ""),
            name=str(item.get("name") or ""),
            description=str(item.get("description") or ""),
            author=str(item.get("author") or ""),
            github_repo=str(item.get("github_repo") or ""),
            asset_prefix=str(item.get("asset_prefix") or ""),
            asset_suffix=str(item.get("asset_suffix") or ".zip"),
            api_version=str(item.get("api_version") or PLUGIN_API_VERSION),
            capabilities=tuple(item.get("capabilities") or ()),
            homepage=str(item.get("homepage") or ""),
            tags=tuple(item.get("tags") or ()),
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


def fetch_remote_catalog(
    url: str,
    *,
    timeout: float = DEFAULT_CATALOG_TIMEOUT,
    urlopen_fn: Callable[..., Any] | None = None,
) -> tuple[CatalogEntry, ...]:
    """Fetch a remote catalog JSON over HTTPS and merge cleanly with the bundled catalog.

    Rejects non-HTTPS or untrusted host URLs with ``PluginCatalogError`` (fail-closed).
    Falls back cleanly to the bundled catalog when offline or when remote parsing fails.
    """
    bundled = load_bundled_catalog()
    validated = _validate_https_url(
        url, allowed_hosts=ALLOWED_DOWNLOAD_HOSTS, label="remote catalog URL"
    )
    try:
        payload = _fetch_bytes(
            validated,
            max_bytes=MAX_API_RESPONSE_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
            headers={"Accept": "application/json"},
            urlopen_fn=urlopen_fn,
            label="remote catalog",
        )
        remote_entries = _parse_catalog_payload(json.loads(payload.decode("utf-8")))
    except (
        OSError,
        urllib.error.URLError,
        TimeoutError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        PluginCatalogError,
    ):
        return bundled

    merged: dict[str, CatalogEntry] = {entry.plugin_id: entry for entry in bundled}
    order = [entry.plugin_id for entry in bundled]
    for entry in remote_entries:
        if entry.plugin_id not in merged:
            order.append(entry.plugin_id)
        merged[entry.plugin_id] = entry
    return tuple(merged[pid] for pid in order)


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
) -> tuple[tuple[str, str, int] | None, tuple[str, str] | None]:
    matched_plugin_asset: tuple[str, str, int] | None = None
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
            matched_plugin_asset = (name, safe_url, size)
    return matched_plugin_asset, checksum_asset


def _candidate_from_release(
    rel: object,
    entry: CatalogEntry,
    repo: str,
    *,
    include_prereleases: bool,
) -> tuple[SemVer, PluginReleaseInfo] | None:
    if not isinstance(rel, Mapping) or rel.get("draft"):
        return None
    is_pre = bool(rel.get("prerelease", False))
    if is_pre and not include_prereleases:
        return None
    tag_name = str(rel.get("tag_name") or "").strip()
    raw_assets = rel.get("assets")
    if not isinstance(raw_assets, list):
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

    html_url = str(rel.get("html_url") or "").strip()
    if html_url:
        try:
            html_url = _validate_https_url(
                html_url,
                allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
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
        api_version=entry.api_version,
        published_at=str(rel.get("published_at") or "").strip(),
        html_url=html_url,
        notes=str(rel.get("body") or "").strip(),
        prerelease=is_pre or bool(sv.prerelease),
    )
    return sv, info


def _is_newer_release(
    candidate: tuple[SemVer, PluginReleaseInfo],
    current: tuple[SemVer, PluginReleaseInfo] | None,
) -> bool:
    if current is None:
        return True
    sv, info = candidate
    cur_sv, cur_info = current
    if sv > cur_sv:
        return True
    return (
        sv == cur_sv
        and bool(info.published_at)
        and bool(cur_info.published_at)
        and info.published_at > cur_info.published_at
    )


def resolve_latest_release(
    entry: CatalogEntry,
    *,
    urlopen_fn: Callable[..., Any] | None = None,
    timeout: float = DEFAULT_RELEASE_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
) -> PluginReleaseInfo:
    """Query GitHub Releases API for ``entry`` and return the newest compatible release."""
    if not entry.github_repo:
        raise PluginCatalogError(f"catalog entry {entry.plugin_id!r} does not define a github_repo")
    if not is_api_compatible(entry.api_version, host_api_version):
        raise PluginCatalogError(
            f"plugin {entry.plugin_id!r} requires API {entry.api_version}, "
            f"incompatible with host API {host_api_version}"
        )
    repo = _validate_github_repo(entry.github_repo)
    api_url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    try:
        raw_bytes = _fetch_bytes(
            api_url,
            max_bytes=MAX_API_RESPONSE_BYTES,
            timeout=timeout,
            allowed_hosts=ALLOWED_API_HOSTS,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            urlopen_fn=urlopen_fn,
            label=f"GitHub Releases API ({repo})",
        )
        releases_json = json.loads(raw_bytes.decode("utf-8"))
    except PluginCatalogError:
        raise
    except Exception as exc:
        raise PluginCatalogError(f"failed to query GitHub Releases for {repo}: {exc}") from exc

    if not isinstance(releases_json, list):
        raise PluginCatalogError(f"unexpected GitHub Releases payload for {repo}")

    best: tuple[SemVer, PluginReleaseInfo] | None = None
    for rel in releases_json:
        cand = _candidate_from_release(rel, entry, repo, include_prereleases=include_prereleases)
        if cand is not None and _is_newer_release(cand, best):
            best = cand

    if best is None:
        pat = f"{entry.asset_prefix}*{entry.asset_suffix}"
        raise PluginCatalogError(
            f"no compatible release with matching asset ({pat}) and SHA256SUMS.txt found in {repo}"
        )
    return best[1]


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


__all__ = [
    "CatalogEntry",
    "PluginInstallMeta",
    "PluginInstallResult",
    "PluginReleaseInfo",
    "PluginUpdateInfo",
    "fetch_remote_catalog",
    "load_bundled_catalog",
    "read_install_meta",
    "resolve_latest_release",
    "write_install_meta",
]
