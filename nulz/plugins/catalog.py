"""Toolkit-free universal plugin catalog, fail-closed SHA-256 installer, and updater.

Uses only the Python standard library so plugin discovery, installation, and
update checks work identically in headless CLI sessions and desktop builds.

Security invariants:
- HTTPS-only requests restricted to allowlisted GitHub API and release-asset hosts.
- Mandatory SHA-256 verification against ``SHA256SUMS.txt`` (or ``SHA256SUMS``)
  published on the same GitHub Release before unpacking or installing (fail-closed).
- Strict ZIP member validation (no symlinks, path traversal, absolute paths,
  NUL bytes, or archive bombs) with bounded read limits.
- Atomic install/upgrade with backup and automatic rollback on failure.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import tempfile
from typing import Any, Callable, Literal, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    PluginManifest,
    is_api_compatible,
    parse_api_version,
    validate_plugin_id,
)
from nulz.plugins.host import (
    _MAX_ZIP_TOTAL_BYTES,
    _clear_zip_import_cache,
    _validate_zip_members,
)
from nulz.plugins.sdk import inspect_plugin_package, verify_plugin_contract

CATALOG_SCHEMA_VERSION = "1.0"
INSTALL_META_FILENAME = ".install-meta.json"

ALLOWED_API_HOSTS: frozenset[str] = frozenset({"api.github.com"})
ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
CHECKSUM_FILENAMES: frozenset[str] = frozenset({"sha256sums.txt", "sha256sums"})

DEFAULT_CATALOG_TIMEOUT = 10.0
DEFAULT_RELEASE_TIMEOUT = 15.0
DEFAULT_DOWNLOAD_TIMEOUT = 30.0
MAX_API_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_CHECKSUM_BYTES = 1 * 1024 * 1024
MAX_PLUGIN_ARCHIVE_BYTES = 32 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 64 * 1024
MAX_REDIRECTS = 5

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SEMVER_RE = re.compile(
    r"^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_TRAILING_SEMVER_RE = re.compile(
    r"(?:^|[-_/])v?((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)$"
)
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})[ \t]+\*?(.+?)[ \t]*$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")

UpdateStatus = Literal["up_to_date", "update_available", "error"]


class PluginCatalogError(RuntimeError):
    """Raised on plugin catalog validation, download, checksum, or install failure."""


@dataclass(frozen=True)
class SemVer:
    """Strict SemVer 2.0.0 version representation with total ordering."""

    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: str = ""

    @property
    def canonical(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            return f"{base}-{'.'.join(self.prerelease)}"
        return base

    def __str__(self) -> str:
        return self.canonical

    def _cmp_key(self) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
        if not self.prerelease:
            return (self.major, self.minor, self.patch, 1, ())
        pre_key: list[tuple[int, int | str]] = []
        for ident in self.prerelease:
            if ident.isdigit():
                pre_key.append((0, int(ident)))
            else:
                pre_key.append((1, ident))
        return (self.major, self.minor, self.patch, 0, tuple(pre_key))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() == other._cmp_key()

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() < other._cmp_key()

    def __le__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() <= other._cmp_key()

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() > other._cmp_key()

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() >= other._cmp_key()

    def __hash__(self) -> int:
        return hash(self._cmp_key())


def parse_semver(raw: str) -> SemVer:
    """Parse a SemVer 2.0.0 version string (with optional leading ``v``)."""
    if not isinstance(raw, str):
        raise ValueError(f"version must be a string, got {type(raw).__name__}")
    cleaned = raw.strip()
    match = _SEMVER_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError(f"invalid SemVer version: {raw!r}")
    pre_raw = match.group(4) or ""
    pre_parts: tuple[str, ...] = ()
    if pre_raw:
        parts = tuple(pre_raw.split("."))
        for ident in parts:
            if ident.isdigit() and len(ident) > 1 and ident.startswith("0"):
                raise ValueError(
                    f"invalid SemVer prerelease numeric identifier with leading zero: {raw!r}"
                )
        pre_parts = parts
    return SemVer(
        major=int(match.group(1)),
        minor=int(match.group(2)),
        patch=int(match.group(3)),
        prerelease=pre_parts,
        build=match.group(5) or "",
    )


def _validate_github_repo(repo: str) -> str:
    if not isinstance(repo, str):
        raise PluginCatalogError("github_repo must be a string")
    cleaned = repo.strip()
    if not _REPO_RE.fullmatch(cleaned):
        raise PluginCatalogError(f"invalid GitHub repository slug: {repo!r}")
    owner, name = cleaned.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise PluginCatalogError(f"invalid GitHub repository slug: {repo!r}")
    return cleaned


def _validate_https_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] = ALLOWED_DOWNLOAD_HOSTS,
    label: str = "URL",
) -> str:
    if not isinstance(url, str) or not url.strip():
        raise PluginCatalogError(f"missing {label}")
    cleaned = url.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise PluginCatalogError(f"rejected control character in {label}")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise PluginCatalogError(f"malformed {label}: {exc}") from exc
    if parsed.scheme.lower() != "https":
        raise PluginCatalogError(f"rejected non-HTTPS {label}: {cleaned!r}")
    if parsed.username is not None or parsed.password is not None:
        raise PluginCatalogError(f"rejected credentials in {label}")
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host or host not in allowed_hosts:
        raise PluginCatalogError(f"rejected untrusted host {host!r} for {label}")
    if port not in (None, 443):
        raise PluginCatalogError(f"rejected non-standard HTTPS port {port} for {label}")
    return cleaned


def _create_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    try:
        ca_count = ctx.cert_store_stats().get("x509_ca", 0)
    except Exception:
        ca_count = 0
    if ca_count == 0:
        for candidate in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if Path(candidate).is_file():
                ctx.load_verify_locations(cafile=candidate)
                break
        else:
            try:
                import certifi  # type: ignore[import-not-found]

                ca_file = certifi.where()
                if ca_file and Path(ca_file).is_file():
                    ctx.load_verify_locations(cafile=ca_file)
            except Exception:
                pass
    return ctx


class _SafeHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow bounded HTTPS redirects strictly onto allowlisted hosts."""

    max_redirections = MAX_REDIRECTS

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        try:
            validated = _validate_https_url(
                resolved,
                allowed_hosts=self._allowed_hosts,
                label="redirect URL",
            )
        except Exception:
            if fp is not None:
                try:
                    fp.close()
                except Exception:
                    pass
            raise
        new_req = super().redirect_request(req, fp, code, msg, headers, validated)
        if new_req is not None:
            orig_host = (urllib.parse.urlsplit(req.full_url).hostname or "").rstrip(".").lower()
            next_host = (urllib.parse.urlsplit(validated).hostname or "").rstrip(".").lower()
            if orig_host != next_host:
                new_req.remove_header("Authorization")
                new_req.remove_header("Cookie")
                new_req.remove_header("X-github-api-version")
                new_req.remove_header("X-GitHub-Api-Version")
        return new_req


def _build_https_opener(
    allowed_hosts: frozenset[str] = ALLOWED_DOWNLOAD_HOSTS,
) -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler(context=_create_ssl_context()))
    opener.add_handler(_SafeHttpsRedirectHandler(allowed_hosts))
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.UnknownHandler())
    return opener


def _invoke_urlopen(
    urlopen_fn: Callable[..., Any] | None,
    req: urllib.request.Request,
    *,
    timeout: float,
    allowed_hosts: frozenset[str],
) -> Any:
    if urlopen_fn is None:
        opener = _build_https_opener(allowed_hosts)
        return opener.open(req, timeout=timeout)
    accepts_timeout = False
    try:
        sig = inspect.signature(urlopen_fn)
        params = sig.parameters
        if "timeout" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            accepts_timeout = True
    except (TypeError, ValueError):
        accepts_timeout = True
    if accepts_timeout:
        return urlopen_fn(req, timeout=timeout)
    return urlopen_fn(req)


def _fetch_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout: float,
    allowed_hosts: frozenset[str],
    headers: Mapping[str, str] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    label: str = "URL",
) -> bytes:
    validated = _validate_https_url(url, allowed_hosts=allowed_hosts, label=label)
    req_headers = {"User-Agent": "nulz-plugin-catalog/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(validated, headers=req_headers)
    resp = _invoke_urlopen(
        urlopen_fn, req, timeout=timeout, allowed_hosts=allowed_hosts
    )
    try:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(min(DOWNLOAD_CHUNK_BYTES, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise PluginCatalogError(
                    f"{label} response exceeds maximum allowed size ({max_bytes} bytes)"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        close_fn = getattr(resp, "close", None)
        if callable(close_fn):
            close_fn()


def _download_to_file(
    url: str,
    dest: Path,
    *,
    max_bytes: int,
    timeout: float,
    allowed_hosts: frozenset[str],
    expected_size: int = 0,
    urlopen_fn: Callable[..., Any] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    stage: str = "download",
    label: str = "plugin asset",
) -> int:
    validated = _validate_https_url(url, allowed_hosts=allowed_hosts, label=label)
    req = urllib.request.Request(
        validated,
        headers={
            "User-Agent": "nulz-plugin-catalog/1.0",
            "Accept": "application/octet-stream",
        },
    )
    resp = _invoke_urlopen(
        urlopen_fn, req, timeout=timeout, allowed_hosts=allowed_hosts
    )
    total_expected = max(0, int(expected_size))
    if total_expected <= 0:
        hdrs = getattr(resp, "headers", None)
        if hdrs is not None:
            raw_len = hdrs.get("Content-Length")
            if isinstance(raw_len, str) and raw_len.strip().isdigit():
                total_expected = int(raw_len.strip())
    written = 0
    try:
        with dest.open("wb") as out_fh:
            while True:
                chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise PluginCatalogError(
                        f"{label} exceeds maximum allowed size ({max_bytes} bytes)"
                    )
                out_fh.write(chunk)
                if progress_cb is not None:
                    progress_cb(stage, written, total_expected)
    finally:
        close_fn = getattr(resp, "close", None)
        if callable(close_fn):
            close_fn()
    return written


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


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
            object.__setattr__(
                self, "github_repo", _validate_github_repo(self.github_repo)
            )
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


# ---------------------------------------------------------------------------
# Catalog loading & merging
# ---------------------------------------------------------------------------


def _parse_catalog_payload(raw: Any) -> tuple[CatalogEntry, ...]:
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


# ---------------------------------------------------------------------------
# SHA-256 checksum parsing & fail-closed verification
# ---------------------------------------------------------------------------


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse ``SHA256SUMS.txt`` content into ``{filename: lowercase_64hex}``."""
    if not isinstance(text, str):
        raise PluginCatalogError("SHA256SUMS content must be a string")
    result: dict[str, str] = {}
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.fullmatch(line)
        if match is None:
            raise PluginCatalogError(f"malformed SHA256SUMS entry on line {line_no}")
        digest = match.group(1).lower()
        raw_name = match.group(2).strip()
        if raw_name.startswith("./"):
            raw_name = raw_name[2:]
        if not raw_name or "/" in raw_name or "\\" in raw_name or "\x00" in raw_name:
            raise PluginCatalogError(
                f"unsafe filename {raw_name!r} in SHA256SUMS on line {line_no}"
            )
        if raw_name in result and not hmac.compare_digest(result[raw_name], digest):
            raise PluginCatalogError(
                f"conflicting SHA-256 entries for {raw_name!r} in SHA256SUMS"
            )
        result[raw_name] = digest
    if not result:
        raise PluginCatalogError("SHA256SUMS manifest contains no checksum entries")
    return result


def compute_file_sha256(path: Path | str) -> str:
    """Return lowercase hex SHA-256 digest of ``path``."""
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def verify_file_sha256(path: Path | str, expected_sha256: str) -> str:
    """Verify ``path`` against ``expected_sha256`` (fail-closed) and return actual hex digest."""
    expected = str(expected_sha256 or "").strip().lower()
    if not _SHA256_HEX_RE.fullmatch(expected):
        raise PluginCatalogError(f"invalid expected SHA-256 digest: {expected_sha256!r}")
    actual = compute_file_sha256(path)
    if not hmac.compare_digest(actual, expected):
        raise PluginCatalogError(
            f"SHA-256 mismatch for {Path(path).name}: "
            f"expected {expected[:12]}..., got {actual[:12]}..."
        )
    return actual


# ---------------------------------------------------------------------------
# GitHub Release resolution
# ---------------------------------------------------------------------------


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
        raise PluginCatalogError(
            f"catalog entry {entry.plugin_id!r} does not define a github_repo"
        )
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
        raise PluginCatalogError(
            f"failed to query GitHub Releases for {repo}: {exc}"
        ) from exc

    if not isinstance(releases_json, list):
        raise PluginCatalogError(f"unexpected GitHub Releases payload for {repo}")

    best: tuple[SemVer, PluginReleaseInfo] | None = None
    prefix = entry.asset_prefix
    suffix = entry.asset_suffix

    for rel in releases_json:
        if not isinstance(rel, Mapping):
            continue
        if rel.get("draft"):
            continue
        is_pre = bool(rel.get("prerelease", False))
        if is_pre and not include_prereleases:
            continue
        tag_name = str(rel.get("tag_name") or "").strip()
        raw_assets = rel.get("assets")
        if not isinstance(raw_assets, list):
            continue

        matched_plugin_asset: tuple[str, str, int] | None = None
        checksum_asset: tuple[str, str] | None = None

        for asset in raw_assets:
            if not isinstance(asset, Mapping):
                continue
            name = _safe_asset_name(str(asset.get("name") or ""))
            url = str(asset.get("browser_download_url") or "").strip()
            if not name or not url:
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
            if matched_plugin_asset is None:
                prefix_ok = (not prefix) or name.startswith(prefix)
                suffix_ok = name.endswith(suffix)
                if prefix_ok and suffix_ok:
                    raw_size = asset.get("size", 0)
                    size = (
                        int(raw_size)
                        if isinstance(raw_size, int)
                        and not isinstance(raw_size, bool)
                        and raw_size >= 0
                        else 0
                    )
                    matched_plugin_asset = (name, safe_url, size)

        if matched_plugin_asset is None or checksum_asset is None:
            continue

        sv = _extract_release_semver(
            tag_name, matched_plugin_asset[0], prefix, suffix
        )
        if sv is None:
            continue
        if sv.prerelease and not include_prereleases:
            continue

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
        if best is None or sv > best[0] or (
            sv == best[0]
            and bool(info.published_at)
            and bool(best[1].published_at)
            and info.published_at > best[1].published_at
        ):
            best = (sv, info)

    if best is None:
        raise PluginCatalogError(
            f"no compatible release with matching asset ({prefix}*{suffix}) and "
            f"SHA256SUMS.txt found in {repo}"
        )
    return best[1]


# ---------------------------------------------------------------------------
# Install metadata persistence
# ---------------------------------------------------------------------------


def read_install_meta(plugin_dir: Path | str) -> PluginInstallMeta | None:
    """Read ``<plugin_dir>/.install-meta.json`` if present and valid."""
    meta_path = Path(plugin_dir) / INSTALL_META_FILENAME
    if not meta_path.is_file() or meta_path.is_symlink():
        return None
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        return PluginInstallMeta.from_dict(raw)
    except Exception:
        return None


def write_install_meta(plugin_dir: Path | str, meta: PluginInstallMeta) -> None:
    """Atomically write ``<plugin_dir>/.install-meta.json``."""
    target_dir = Path(plugin_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    meta_path = target_dir / INSTALL_META_FILENAME
    payload = json.dumps(meta.to_dict(), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".install_meta_", suffix=".tmp", dir=target_dir
    )
    tmp_path = Path(tmp_name)
    try:
        with open(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        tmp_path.replace(meta_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Safe archive extraction & atomic installation
# ---------------------------------------------------------------------------


def _remove_path_entry(path: Path) -> None:
    if path.is_symlink():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink(missing_ok=True)


def _extract_plugin_zip(zip_path: Path, dest_dir: Path) -> None:
    """Safely unpack a validated plugin ``.zip`` archive into ``dest_dir``."""
    dest_resolved = dest_dir.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as archive:
        _validate_zip_members(archive)
        total_written = 0
        for info in archive.infolist():
            norm = info.filename.replace("\\", "/")
            parts = [p for p in norm.split("/") if p and p != "."]
            if not parts:
                continue
            target = (dest_resolved.joinpath(*parts)).resolve()
            if not target.is_relative_to(dest_resolved):
                raise PluginCatalogError(
                    f"unsafe zip member escaping destination: {info.filename!r}"
                )
            mode = info.external_attr >> 16
            if info.is_dir() or stat.S_ISDIR(mode):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, "r") as src_fh, target.open("wb") as dst_fh:
                while True:
                    chunk = src_fh.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    total_written += len(chunk)
                    if total_written > _MAX_ZIP_TOTAL_BYTES:
                        raise PluginCatalogError(
                            f"unpacked plugin archive exceeds maximum size "
                            f"({_MAX_ZIP_TOTAL_BYTES} bytes)"
                        )
                    dst_fh.write(chunk)


def install_from_catalog(
    entry: CatalogEntry,
    target_root: Path | str,
    *,
    release: PluginReleaseInfo | None = None,
    verify_contract: bool = True,
    urlopen_fn: Callable[..., Any] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
) -> PluginInstallResult:
    """Download, SHA-256 verify, contract-check, and atomically install a catalog plugin."""
    resolved_release = (
        release
        if release is not None
        else resolve_latest_release(
            entry,
            urlopen_fn=urlopen_fn,
            timeout=timeout,
            include_prereleases=include_prereleases,
            host_api_version=host_api_version,
        )
    )

    _validate_https_url(
        resolved_release.asset_url,
        allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
        label="plugin asset URL",
    )
    _validate_https_url(
        resolved_release.checksums_url,
        allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
        label="SHA256SUMS URL",
    )

    dest_root = Path(target_root).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="nulz_plugin_dl_") as tmp_dl:
        dl_dir = Path(tmp_dl)

        # 1. Fetch & parse mandatory SHA256SUMS manifest (fail-closed).
        if progress_cb is not None:
            progress_cb("checksums", 0, 0)
        try:
            checksum_bytes = _fetch_bytes(
                resolved_release.checksums_url,
                max_bytes=MAX_CHECKSUM_BYTES,
                timeout=timeout,
                allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
                urlopen_fn=urlopen_fn,
                label=resolved_release.checksums_name,
            )
            checksums = parse_sha256sums(checksum_bytes.decode("utf-8"))
        except PluginCatalogError:
            raise
        except Exception as exc:
            raise PluginCatalogError(
                f"failed to fetch or parse {resolved_release.checksums_name}: {exc}"
            ) from exc

        expected_sha256 = checksums.get(resolved_release.asset_name)
        if not expected_sha256:
            raise PluginCatalogError(
                f"asset {resolved_release.asset_name!r} is missing from "
                f"{resolved_release.checksums_name} (fail-closed)"
            )

        # 2. Download plugin archive into temporary directory.
        zip_path = dl_dir / resolved_release.asset_name
        try:
            _download_to_file(
                resolved_release.asset_url,
                zip_path,
                max_bytes=MAX_PLUGIN_ARCHIVE_BYTES,
                timeout=timeout,
                allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
                expected_size=resolved_release.asset_size,
                urlopen_fn=urlopen_fn,
                progress_cb=progress_cb,
                stage="download",
                label=resolved_release.asset_name,
            )
        except PluginCatalogError:
            raise
        except Exception as exc:
            raise PluginCatalogError(
                f"failed to download {resolved_release.asset_name}: {exc}"
            ) from exc

        # 3. Fail-closed SHA-256 verification.
        if progress_cb is not None:
            progress_cb("verify_sha256", 0, 1)
        actual_sha256 = verify_file_sha256(zip_path, expected_sha256)
        if progress_cb is not None:
            progress_cb("verify_sha256", 1, 1)

        # 4. Inspect package structure, manifest, plugin_id, and API compatibility.
        try:
            manifest, _entrypoint = inspect_plugin_package(zip_path)
        except Exception as exc:
            raise PluginCatalogError(
                f"downloaded plugin archive failed package inspection: {exc}"
            ) from exc

        if entry.plugin_id and manifest.plugin_id != entry.plugin_id:
            raise PluginCatalogError(
                f"downloaded plugin id {manifest.plugin_id!r} does not match "
                f"catalog entry {entry.plugin_id!r}"
            )
        if not is_api_compatible(manifest.api_version, host_api_version):
            raise PluginCatalogError(
                f"plugin {manifest.plugin_id!r} requires API {manifest.api_version}, "
                f"incompatible with host API {host_api_version}"
            )

        # 5. Optional Plugin API contract verification.
        if verify_contract:
            if progress_cb is not None:
                progress_cb("verify_contract", 0, 1)
            report = verify_plugin_contract(zip_path, api_version=host_api_version)
            if not report.passed:
                err_text = "; ".join(i.message for i in report.errors)
                raise PluginCatalogError(
                    f"plugin {manifest.plugin_id!r} failed contract verification: {err_text}"
                )
            if progress_cb is not None:
                progress_cb("verify_contract", 1, 1)

        # 6. Atomically stage, write .install-meta.json, and swap with rollback on error.
        dest_dir = dest_root / manifest.plugin_id
        alt_zip = dest_root / f"{manifest.plugin_id}.zip"
        if dest_dir.parent != dest_root or alt_zip.parent != dest_root:
            raise PluginCatalogError(
                f"unsafe install path derived from plugin_id {manifest.plugin_id!r}"
            )

        previous_version = ""
        upgraded = False
        if dest_dir.is_dir() and not dest_dir.is_symlink():
            upgraded = True
            prev_meta = read_install_meta(dest_dir)
            if prev_meta is not None:
                previous_version = prev_meta.version
            else:
                try:
                    prev_manifest, _ = inspect_plugin_package(dest_dir)
                    previous_version = prev_manifest.version
                except Exception:
                    previous_version = ""
        elif alt_zip.is_file() and not alt_zip.is_symlink():
            upgraded = True
            try:
                prev_manifest, _ = inspect_plugin_package(alt_zip)
                previous_version = prev_manifest.version
            except Exception:
                previous_version = ""

        meta = PluginInstallMeta(
            plugin_id=manifest.plugin_id,
            version=manifest.version,
            api_version=manifest.api_version,
            github_repo=resolved_release.github_repo or entry.github_repo,
            asset_prefix=entry.asset_prefix,
            asset_suffix=entry.asset_suffix,
            release_tag=resolved_release.tag_name,
            asset_name=resolved_release.asset_name,
            sha256=actual_sha256,
            installed_at=datetime.now(timezone.utc).isoformat(),
            source="catalog",
        )

        if progress_cb is not None:
            progress_cb("install", 0, 1)
        tmp_stage = Path(
            tempfile.mkdtemp(prefix=".plugin_catalog_", dir=dest_root)
        )
        staged_dir = tmp_stage / manifest.plugin_id
        backup_dir: Path | None = None
        alt_backup: Path | None = None
        swapped = False
        try:
            _extract_plugin_zip(zip_path, staged_dir)
            write_install_meta(staged_dir, meta)

            if alt_zip.exists() or alt_zip.is_symlink():
                alt_backup = (
                    dest_root / f".plugin_alt_backup_{manifest.plugin_id}_{tmp_stage.name}"
                )
                alt_zip.rename(alt_backup)
            if dest_dir.exists() or dest_dir.is_symlink():
                backup_dir = (
                    dest_root / f".plugin_backup_{manifest.plugin_id}_{tmp_stage.name}"
                )
                dest_dir.rename(backup_dir)

            staged_dir.rename(dest_dir)
            swapped = True

            if backup_dir is not None and (backup_dir.exists() or backup_dir.is_symlink()):
                _remove_path_entry(backup_dir)
            if alt_backup is not None and (alt_backup.exists() or alt_backup.is_symlink()):
                _remove_path_entry(alt_backup)
                _clear_zip_import_cache(alt_zip)
        except BaseException:
            if swapped and (dest_dir.exists() or dest_dir.is_symlink()):
                try:
                    _remove_path_entry(dest_dir)
                except OSError:
                    pass
            if (
                backup_dir is not None
                and (backup_dir.exists() or backup_dir.is_symlink())
                and not (dest_dir.exists() or dest_dir.is_symlink())
            ):
                try:
                    backup_dir.rename(dest_dir)
                except OSError:
                    pass
            if (
                alt_backup is not None
                and (alt_backup.exists() or alt_backup.is_symlink())
                and not (alt_zip.exists() or alt_zip.is_symlink())
            ):
                try:
                    alt_backup.rename(alt_zip)
                except OSError:
                    pass
            raise
        finally:
            shutil.rmtree(tmp_stage, ignore_errors=True)

        if progress_cb is not None:
            progress_cb("install", 1, 1)

        detail = (
            f"Upgraded {manifest.plugin_id} from {previous_version or 'unknown'} to {manifest.version}"
            if upgraded
            else f"Installed {manifest.plugin_id} {manifest.version}"
        )
        return PluginInstallResult(
            ok=True,
            plugin_id=manifest.plugin_id,
            version=manifest.version,
            install_path=dest_dir,
            sha256=actual_sha256,
            manifest=manifest,
            meta=meta,
            upgraded=upgraded,
            previous_version=previous_version,
            detail=detail,
        )


# ---------------------------------------------------------------------------
# Update checking & safe upgrade
# ---------------------------------------------------------------------------


def _resolve_entry_for_installed(
    plugin_id: str,
    catalog_by_id: Mapping[str, CatalogEntry],
    meta: PluginInstallMeta | None,
    manifest: PluginManifest | None,
) -> CatalogEntry | None:
    entry = catalog_by_id.get(plugin_id)
    if entry is not None and entry.github_repo:
        return entry
    if meta is not None and meta.github_repo:
        return CatalogEntry(
            plugin_id=plugin_id,
            name=manifest.name if manifest is not None else plugin_id,
            github_repo=meta.github_repo,
            asset_prefix=meta.asset_prefix,
            asset_suffix=meta.asset_suffix,
            api_version=meta.api_version,
        )
    return None


def check_plugin_updates(
    plugins_root: Path | str,
    catalog: Sequence[CatalogEntry],
    *,
    urlopen_fn: Callable[..., Any] | None = None,
    timeout: float = DEFAULT_RELEASE_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
) -> list[PluginUpdateInfo]:
    """Check installed external plugins under ``plugins_root`` for GitHub Release updates."""
    root = Path(plugins_root)
    if not root.is_dir():
        return []
    catalog_by_id = {entry.plugin_id: entry for entry in catalog}
    results: list[PluginUpdateInfo] = []
    seen_ids: set[str] = set()

    for item in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if item.name.startswith((".", "_")) or item.is_symlink():
            continue
        if not (item.is_dir() or (item.is_file() and item.suffix.lower() == ".zip")):
            continue
        try:
            manifest, _ = inspect_plugin_package(item)
        except Exception:
            continue
        pid = manifest.plugin_id
        if pid in seen_ids:
            continue
        meta = read_install_meta(item) if item.is_dir() else None
        entry = _resolve_entry_for_installed(pid, catalog_by_id, meta, manifest)
        if entry is None:
            continue
        seen_ids.add(pid)
        installed_version = manifest.version
        try:
            local_sv = parse_semver(installed_version)
            effective_include_pre = bool(include_prereleases) or bool(
                local_sv.prerelease
            )
            release = resolve_latest_release(
                entry,
                urlopen_fn=urlopen_fn,
                timeout=timeout,
                include_prereleases=effective_include_pre,
                host_api_version=host_api_version,
            )
            remote_sv = parse_semver(release.version)
            is_update = remote_sv > local_sv
            if not is_update and remote_sv == local_sv and meta is not None:
                if (
                    meta.release_tag
                    and release.tag_name
                    and meta.release_tag != release.tag_name
                ):
                    is_update = True
                elif meta.sha256 and release.checksums_url:
                    try:
                        cs_bytes = _fetch_bytes(
                            release.checksums_url,
                            max_bytes=MAX_CHECKSUM_BYTES,
                            timeout=timeout,
                            allowed_hosts=ALLOWED_DOWNLOAD_HOSTS,
                            urlopen_fn=urlopen_fn,
                            label=release.checksums_name,
                        )
                        cs_map = parse_sha256sums(
                            cs_bytes.decode("utf-8", errors="replace")
                        )
                        remote_sha = cs_map.get(release.asset_name, "").lower()
                        if remote_sha and remote_sha != meta.sha256.lower():
                            is_update = True
                    except (PluginCatalogError, OSError, urllib.error.URLError, ValueError):
                        pass
            status: UpdateStatus = (
                "update_available" if is_update else "up_to_date"
            )
            results.append(
                PluginUpdateInfo(
                    plugin_id=pid,
                    installed_version=installed_version,
                    latest_version=release.version,
                    status=status,
                    release=release,
                    github_repo=entry.github_repo,
                )
            )
        except Exception as exc:
            results.append(
                PluginUpdateInfo(
                    plugin_id=pid,
                    installed_version=installed_version,
                    status="error",
                    github_repo=entry.github_repo,
                    error=str(exc),
                )
            )
    return results


def update_installed_plugin(
    plugin_id: str,
    plugins_root: Path | str,
    catalog: Sequence[CatalogEntry],
    *,
    safety_check: Callable[[], Sequence[str] | str | bool | None] | None = None,
    verify_contract: bool = True,
    urlopen_fn: Callable[..., Any] | None = None,
    progress_cb: Callable[[str, int, int], None] | None = None,
    timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
    include_prereleases: bool = False,
    host_api_version: str = PLUGIN_API_VERSION,
) -> PluginInstallResult:
    """Safely upgrade an already-installed external plugin with backup and rollback."""
    pid = validate_plugin_id(plugin_id)

    if safety_check is not None:
        outcome = safety_check()
        if outcome is False:
            raise PluginCatalogError(
                f"update for plugin {pid!r} blocked by active session safety check"
            )
        if isinstance(outcome, str) and outcome.strip():
            raise PluginCatalogError(
                f"update for plugin {pid!r} blocked: {outcome.strip()}"
            )
        if isinstance(outcome, Sequence) and not isinstance(outcome, (str, bytes)):
            reasons = [str(r).strip() for r in outcome if str(r).strip()]
            if reasons:
                raise PluginCatalogError(
                    f"update for plugin {pid!r} blocked: {'; '.join(reasons)}"
                )

    root = Path(plugins_root).resolve()
    dir_path = root / pid
    zip_path = root / f"{pid}.zip"
    if dir_path.is_dir() and not dir_path.is_symlink():
        installed_path = dir_path
    elif zip_path.is_file() and not zip_path.is_symlink():
        installed_path = zip_path
    else:
        raise PluginCatalogError(
            f"plugin {pid!r} is not installed under {root}"
        )

    try:
        manifest, _ = inspect_plugin_package(installed_path)
    except Exception:
        manifest = None
    meta = read_install_meta(installed_path) if installed_path.is_dir() else None
    catalog_by_id = {entry.plugin_id: entry for entry in catalog}
    entry = _resolve_entry_for_installed(pid, catalog_by_id, meta, manifest)
    if entry is None:
        raise PluginCatalogError(
            f"no catalog entry or GitHub repository metadata found for plugin {pid!r}"
        )

    local_prerelease = False
    if manifest is not None:
        try:
            local_prerelease = bool(parse_semver(manifest.version).prerelease)
        except ValueError:
            local_prerelease = False

    return install_from_catalog(
        entry,
        root,
        verify_contract=verify_contract,
        urlopen_fn=urlopen_fn,
        progress_cb=progress_cb,
        timeout=timeout,
        include_prereleases=bool(include_prereleases) or local_prerelease,
        host_api_version=host_api_version,
    )


__all__ = [
    "ALLOWED_API_HOSTS",
    "ALLOWED_DOWNLOAD_HOSTS",
    "CATALOG_SCHEMA_VERSION",
    "CHECKSUM_FILENAMES",
    "INSTALL_META_FILENAME",
    "CatalogEntry",
    "PluginCatalogError",
    "PluginInstallMeta",
    "PluginInstallResult",
    "PluginReleaseInfo",
    "PluginUpdateInfo",
    "SemVer",
    "UpdateStatus",
    "check_plugin_updates",
    "compute_file_sha256",
    "fetch_remote_catalog",
    "install_from_catalog",
    "load_bundled_catalog",
    "parse_semver",
    "parse_sha256sums",
    "read_install_meta",
    "resolve_latest_release",
    "update_installed_plugin",
    "verify_file_sha256",
    "write_install_meta",
]
