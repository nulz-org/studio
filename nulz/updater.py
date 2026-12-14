"""Toolkit-free GitHub Releases auto-update checker, SHA-256 verifier, and installer hand-off.

Uses only the Python standard library (``urllib.request``, ``ssl``, ``hashlib``,
``zipfile``, ``plistlib``, ``subprocess``) so it can be imported and tested without
PySide6 and bundled cleanly into PyInstaller Windows/macOS builds.

Security and safety invariants:
- HTTPS-only requests restricted to official GitHub API and release-asset hosts.
- Mandatory SHA-256 verification against the published ``SHA256SUMS(.txt)``
  manifest before any installer or archive is unpacked or executed (fail-closed).
- Re-verification of the downloaded file's SHA-256 immediately before launch to
  prevent TOCTOU tampering on disk.
- Explicit safety gate blocking installer launch while telemetry recording,
  ECU flashing, or a live CAN session is active.
- Background update checks are strictly suppressed during ``--smoke-test``,
  offscreen/headless test runs, and active recording/flashing/live CAN sessions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import platform as py_platform
import plistlib
import re
import shlex
import shutil
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import threading
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from tools.can_dashboard import (
    GITHUB_REPO,
    PRODUCT_NAME,
    PRODUCT_SLUG,
    __version__,
)
from tools.can_dashboard import logfile as dashboard_log


LOG = dashboard_log.logger()

UPDATE_CHANNELS: tuple[str, ...] = ("stable", "prerelease")
DEFAULT_UPDATE_CHANNEL = "stable"

DEFAULT_API_TIMEOUT = 10.0
DEFAULT_DOWNLOAD_TIMEOUT = 30.0
DEFAULT_RELEASES_PER_PAGE = 20
DOWNLOAD_CHUNK_BYTES = 64 * 1024
MAX_API_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_BYTES = 1 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024
MAX_ZIP_ENTRIES = 50_000
MAX_REDIRECTS = 5

ALLOWED_API_HOSTS: frozenset[str] = frozenset({"api.github.com"})
ALLOWED_WEB_HOSTS: frozenset[str] = frozenset({"github.com"})
ALLOWED_ASSET_HOSTS: frozenset[str] = frozenset({"github.com", "api.github.com"})
ALLOWED_ASSET_HOST_SUFFIX = ".githubusercontent.com"

CHECKSUM_FILENAMES: frozenset[str] = frozenset({"sha256sums.txt", "sha256sums"})
HEADLESS_QPA_PLATFORMS: frozenset[str] = frozenset({"offscreen", "minimal", "vnc"})

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SEMVER_RE = re.compile(
    r"^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})[ \t]+\*?(.+?)[ \t]*$")


class UpdateError(RuntimeError):
    """Base error raised for update discovery, download, verification, or launch failures."""


class NetworkUpdateError(UpdateError):
    """Raised when the GitHub API or asset download fails due to network/HTTP errors."""


class ChecksumError(UpdateError):
    """Raised when SHA256SUMS is missing, malformed, or does not match the downloaded file."""


class UpdateCancelledError(UpdateError):
    """Raised when an operator cancels an in-flight update download or check."""


class UnsafeInstallError(UpdateError):
    """Raised when an active recording, flashing, or live CAN session blocks installation."""


@dataclass(frozen=True)
class SemVer:
    """Strict SemVer 2.0.0 version representation with total ordering."""

    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: str = ""

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    @property
    def canonical(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            return f"{base}-{'.'.join(self.prerelease)}"
        return base

    def __str__(self) -> str:
        return self.canonical

    def _cmp_key(self) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
        # SemVer 2.0.0 §11: stable release has higher precedence than any pre-release;
        # numeric identifiers have lower precedence than non-numeric identifiers.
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
    """Parse a SemVer 2.0.0 string (with optional leading ``v``)."""
    if not isinstance(raw, str):
        raise ValueError(f"version must be a string, got {type(raw).__name__}")
    cleaned = raw.strip()
    match = _SEMVER_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError(f"invalid SemVer version: {raw!r}")
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3))
    pre_raw = match.group(4) or ""
    build = match.group(5) or ""
    pre_parts: tuple[str, ...] = ()
    if pre_raw:
        parts = tuple(pre_raw.split("."))
        for ident in parts:
            if ident.isdigit() and len(ident) > 1 and ident.startswith("0"):
                raise ValueError(
                    f"invalid SemVer prerelease numeric identifier with leading zero: {raw!r}"
                )
        pre_parts = parts
    return SemVer(major=major, minor=minor, patch=patch, prerelease=pre_parts, build=build)


def is_newer_version(remote: str, current: str) -> bool:
    """Return True iff ``remote`` is strictly newer than ``current`` per SemVer 2.0.0."""
    return parse_semver(remote) > parse_semver(current)


def versions_equal(left: str, right: str) -> bool:
    """Return True when two version strings parse to the same SemVer precedence."""
    if not left or not right:
        return False
    try:
        return parse_semver(left) == parse_semver(right)
    except ValueError:
        return left.strip().lstrip("v") == right.strip().lstrip("v")


def validate_github_repo(repo: str) -> str:
    """Validate an ``owner/repo`` GitHub repository slug."""
    if not isinstance(repo, str):
        raise ValueError("GitHub repository must be a string")
    cleaned = repo.strip()
    if not _REPO_RE.fullmatch(cleaned):
        raise ValueError(f"invalid GitHub repository slug: {repo!r}")
    owner, name = cleaned.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError(f"invalid GitHub repository slug: {repo!r}")
    return cleaned


def resolve_update_repo(override: str | None = None) -> str:
    """Resolve the target GitHub ``owner/repo`` for release checks."""
    if override is not None and override.strip():
        return validate_github_repo(override)
    env_repo = os.environ.get("VQ_UPDATE_REPO", "").strip()
    if env_repo:
        return validate_github_repo(env_repo)
    return validate_github_repo(GITHUB_REPO)


def is_allowed_api_host(host: str) -> bool:
    return host.rstrip(".").lower() in ALLOWED_API_HOSTS


def is_allowed_web_host(host: str) -> bool:
    return host.rstrip(".").lower() in ALLOWED_WEB_HOSTS


def is_allowed_download_host(host: str) -> bool:
    normalized = host.rstrip(".").lower()
    if normalized in ALLOWED_ASSET_HOSTS:
        return True
    return (
        normalized.endswith(ALLOWED_ASSET_HOST_SUFFIX)
        and len(normalized) > len(ALLOWED_ASSET_HOST_SUFFIX)
        and not normalized.startswith(".")
    )


def validate_https_url(
    url: str,
    *,
    host_allowed: Callable[[str], bool],
    label: str = "URL",
) -> str:
    """Enforce strict HTTPS-only URLs without credentials on allowlisted hosts."""
    if not isinstance(url, str) or not url.strip():
        raise UpdateError(f"missing {label}")
    cleaned = url.strip()
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise UpdateError(f"rejected non-HTTPS {label}: {cleaned!r}")
    if parsed.username is not None or parsed.password is not None:
        raise UpdateError(f"rejected credentials in {label}")
    host = (parsed.hostname or "").strip().lower()
    if not host or not host_allowed(host):
        raise UpdateError(f"rejected untrusted host {host!r} for {label}")
    if parsed.port not in (None, 443):
        raise UpdateError(f"rejected non-standard HTTPS port {parsed.port} for {label}")
    return cleaned


def _create_ssl_context() -> ssl.SSLContext:
    """Create a strict TLS >= 1.2 SSLContext, with macOS system CA fallback for frozen bundles."""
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

    def __init__(self, host_allowed: Callable[[str], bool]) -> None:
        super().__init__()
        self._host_allowed = host_allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        validated = validate_https_url(
            resolved,
            host_allowed=self._host_allowed,
            label="redirect URL",
        )
        new_req = super().redirect_request(req, fp, code, msg, headers, validated)
        if new_req is not None:
            orig_host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
            next_host = (urllib.parse.urlsplit(validated).hostname or "").lower()
            if orig_host != next_host:
                new_req.remove_header("Authorization")
        return new_req


def _build_https_opener(host_allowed: Callable[[str], bool]) -> urllib.request.OpenerDirector:
    """Build an OpenerDirector capable of HTTPS only (no HTTP/file/FTP handlers)."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler(context=_create_ssl_context()))
    opener.add_handler(_SafeHttpsRedirectHandler(host_allowed))
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.UnknownHandler())
    return opener


@dataclass(frozen=True)
class PlatformTarget:
    """Current host platform classification for matching release artifacts."""

    os_name: str  # "windows" | "macos" | "linux" | "other"
    arch: str  # "x64" | "arm64" | "other"
    supported: bool
    label: str


def detect_platform_target(
    *,
    sys_platform: str | None = None,
    machine: str | None = None,
    pointer_bits: int | None = None,
) -> PlatformTarget:
    """Classify the running host OS and architecture for packaged asset selection."""
    plat = (sys.platform if sys_platform is None else sys_platform).lower()
    raw_machine = (py_platform.machine() if machine is None else machine).strip().lower()
    bits = (struct.calcsize("P") * 8) if pointer_bits is None else int(pointer_bits)

    if plat.startswith("win"):
        if raw_machine in {"amd64", "x86_64", "x64"} or (not raw_machine and bits == 64):
            return PlatformTarget("windows", "x64", True, "Windows x64")
        return PlatformTarget("windows", raw_machine or "other", False, f"Windows ({raw_machine or 'unknown'})")
    if plat == "darwin":
        if raw_machine in {"arm64", "aarch64"}:
            return PlatformTarget("macos", "arm64", True, "macOS Apple Silicon (arm64)")
        return PlatformTarget("macos", raw_machine or "other", False, f"macOS ({raw_machine or 'unknown'})")
    if plat.startswith("linux"):
        arch = "x64" if raw_machine in {"amd64", "x86_64"} else (raw_machine or "other")
        return PlatformTarget("linux", arch, False, f"Linux ({arch})")
    return PlatformTarget("other", raw_machine or "other", False, f"{plat} ({raw_machine or 'unknown'})")


def is_packaged_app() -> bool:
    """Return True when running from a PyInstaller frozen executable/bundle."""
    return bool(getattr(sys, "frozen", False))


def current_windows_install_dir(*, executable: Path | None = None) -> Path | None:
    """Return the installation directory of the running packaged Windows executable."""
    exe = Path(executable if executable is not None else sys.executable).resolve()
    if exe.is_file():
        return exe.parent
    return None


def current_macos_app_bundle(*, executable: Path | None = None) -> Path | None:
    """Return the enclosing ``.app`` bundle path for a packaged macOS executable, or None."""
    exe = Path(executable if executable is not None else sys.executable).resolve()
    # Standard macOS layout: <App>.app/Contents/MacOS/<Executable>
    if exe.parent.name == "MacOS" and exe.parent.parent.name == "Contents":
        bundle = exe.parent.parent.parent
        if bundle.suffix == ".app" and (bundle / "Contents" / "Info.plist").is_file():
            return bundle
    return None


@dataclass(frozen=True)
class ReleaseAsset:
    """One downloadable file attached to a GitHub Release."""

    name: str
    download_url: str
    size: int
    content_type: str = ""
    api_digest: str = ""  # Optional "sha256:<64hex>" reported by GitHub Releases API


@dataclass(frozen=True)
class ReleaseInfo:
    """Parsed GitHub Release candidate with resolved version and platform/checksum assets."""

    tag_name: str
    name: str
    version: str
    semver: SemVer
    prerelease: bool
    published_at: str
    html_url: str
    body: str
    platform_asset: ReleaseAsset | None
    checksums_asset: ReleaseAsset | None
    all_assets: tuple[ReleaseAsset, ...] = ()


@dataclass(frozen=True)
class UpdateCheckResult:
    """Structured result of checking GitHub Releases against the running version."""

    current_version: str
    channel: str
    repo: str
    platform_target: PlatformTarget
    is_packaged: bool
    latest: ReleaseInfo | None
    update_available: bool
    skipped: bool

    @property
    def should_notify(self) -> bool:
        """True when a background check should alert the operator."""
        return self.update_available and not self.skipped


@dataclass(frozen=True)
class VerifiedDownload:
    """Local release asset whose SHA-256 digest has been verified against SHA256SUMS."""

    release: ReleaseInfo
    asset: ReleaseAsset
    path: Path
    sha256: str
    size: int


@dataclass(frozen=True)
class InstallSafetyState:
    """Runtime session flags checked before launching any update installer."""

    recording: bool = False
    flashing: bool = False
    live_connected: bool = False


def check_install_safety(state: InstallSafetyState) -> tuple[str, ...]:
    """Return human-readable reasons blocking update installation, or () when safe."""
    reasons: list[str] = []
    if state.flashing:
        reasons.append("ECU flashing is in progress. Wait for flashing to finish before updating.")
    if state.recording:
        reasons.append("Telemetry recording is active. Stop recording before installing an update.")
    if state.live_connected:
        reasons.append("A live CAN session is connected. Disconnect before installing an update.")
    return tuple(reasons)


def should_run_background_check(
    *,
    auto_check_updates: bool,
    smoke_test: bool,
    safety: InstallSafetyState,
    qpa_platform: str | None = None,
) -> bool:
    """Return True only when an automatic startup background update check is allowed."""
    if smoke_test or not auto_check_updates:
        return False
    qpa = (
        os.environ.get("QT_QPA_PLATFORM", "")
        if qpa_platform is None
        else qpa_platform
    ).strip().lower()
    if qpa in HEADLESS_QPA_PLATFORMS:
        return False
    if check_install_safety(safety):
        return False
    return True


def _safe_asset_filename(name: str) -> str:
    cleaned = name.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        raise UpdateError(f"unsafe release asset filename: {name!r}")
    if cleaned in {".", ".."} or Path(cleaned).name != cleaned:
        raise UpdateError(f"unsafe release asset filename: {name!r}")
    return cleaned


def _parse_api_digest(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if cleaned.lower().startswith("sha256:"):
        hex_part = cleaned[7:].strip()
        if _SHA256_HEX_RE.fullmatch(hex_part):
            return f"sha256:{hex_part.lower()}"
    return ""


def _parse_asset(raw: Any) -> ReleaseAsset | None:
    if not isinstance(raw, Mapping):
        return None
    raw_name = raw.get("name")
    raw_url = raw.get("browser_download_url") or raw.get("url")
    if not isinstance(raw_name, str) or not isinstance(raw_url, str):
        return None
    try:
        name = _safe_asset_filename(raw_name)
        download_url = validate_https_url(
            raw_url,
            host_allowed=is_allowed_download_host,
            label=f"asset URL for {name}",
        )
    except UpdateError:
        return None
    raw_size = raw.get("size", 0)
    size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else 0
    content_type = str(raw.get("content_type") or "")
    api_digest = _parse_api_digest(raw.get("digest"))
    return ReleaseAsset(
        name=name,
        download_url=download_url,
        size=size,
        content_type=content_type,
        api_digest=api_digest,
    )


def find_checksums_asset(assets: Sequence[ReleaseAsset]) -> ReleaseAsset | None:
    """Locate the published ``SHA256SUMS.txt`` or ``SHA256SUMS`` manifest asset."""
    exact_txt: ReleaseAsset | None = None
    fallback: ReleaseAsset | None = None
    for asset in assets:
        lower = asset.name.lower()
        if lower == "sha256sums.txt":
            exact_txt = asset
            break
        if lower in CHECKSUM_FILENAMES and fallback is None:
            fallback = asset
    return exact_txt or fallback


def _asset_version_regex(slug: str) -> re.Pattern[str]:
    return re.compile(
        rf"^{re.escape(slug)}-v([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)"
        r"-(?:windows|macos|linux)-[A-Za-z0-9_.-]+$",
        re.IGNORECASE,
    )


def match_platform_asset(
    assets: Sequence[ReleaseAsset],
    target: PlatformTarget,
    *,
    product_slug: str = PRODUCT_SLUG,
) -> ReleaseAsset | None:
    """Pick the best matching installer/archive asset for ``target``."""
    if not target.supported:
        return None
    slug_low = product_slug.lower()
    if target.os_name == "windows" and target.arch == "x64":
        patterns = (
            lambda n: n.startswith(f"{slug_low}-") and n.endswith("-windows-x64-setup.exe"),
            lambda n: n.endswith("-windows-x64-setup.exe"),
            lambda n: n.startswith(f"{slug_low}-") and n.endswith("-windows-x64.exe"),
        )
    elif target.os_name == "macos" and target.arch == "arm64":
        patterns = (
            lambda n: n.startswith(f"{slug_low}-") and n.endswith("-macos-arm64.zip"),
            lambda n: n.startswith(f"{slug_low}-") and n.endswith("-macos-arm64.dmg"),
            lambda n: n.endswith("-macos-arm64.zip"),
            lambda n: n.endswith("-macos-arm64.dmg"),
        )
    else:
        return None

    for predicate in patterns:
        for asset in assets:
            if predicate(asset.name.lower()):
                return asset
    return None


def extract_release_version(
    release_doc: Mapping[str, Any],
    assets: Sequence[ReleaseAsset],
    platform_asset: ReleaseAsset | None,
    *,
    product_slug: str = PRODUCT_SLUG,
) -> SemVer | None:
    """Extract the dashboard SemVer from release asset filenames or the GitHub tag."""
    asset_re = _asset_version_regex(product_slug)
    ordered_assets: list[ReleaseAsset] = []
    if platform_asset is not None:
        ordered_assets.append(platform_asset)
    ordered_assets.extend(a for a in assets if a is not platform_asset)
    for asset in ordered_assets:
        match = asset_re.match(asset.name)
        if match is not None:
            try:
                return parse_semver(match.group(1))
            except ValueError:
                continue
    raw_tag = release_doc.get("tag_name")
    if isinstance(raw_tag, str) and raw_tag.strip():
        try:
            return parse_semver(raw_tag.strip())
        except ValueError:
            pass
    return None


def _published_sort_key(published_at: str) -> float:
    if not published_at:
        return 0.0
    try:
        cleaned = published_at.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        return datetime.fromisoformat(cleaned).timestamp()
    except ValueError:
        return 0.0


def parse_releases(
    payload: Any,
    *,
    channel: str = DEFAULT_UPDATE_CHANNEL,
    target: PlatformTarget | None = None,
    product_slug: str = PRODUCT_SLUG,
) -> list[ReleaseInfo]:
    """Parse GitHub Releases JSON into channel-filtered ``ReleaseInfo`` candidates."""
    if not isinstance(payload, list):
        raise UpdateError("GitHub Releases API response must be a JSON array")
    norm_channel = channel if channel in UPDATE_CHANNELS else DEFAULT_UPDATE_CHANNEL
    resolved_target = detect_platform_target() if target is None else target

    candidates: list[ReleaseInfo] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        if item.get("draft") is True:
            continue
        is_pre = item.get("prerelease") is True
        if norm_channel == "stable" and is_pre:
            continue

        raw_assets = item.get("assets")
        parsed_assets: list[ReleaseAsset] = []
        if isinstance(raw_assets, list):
            for raw_asset in raw_assets:
                parsed = _parse_asset(raw_asset)
                if parsed is not None:
                    parsed_assets.append(parsed)
        assets_tuple = tuple(parsed_assets)
        platform_asset = match_platform_asset(
            assets_tuple, resolved_target, product_slug=product_slug
        )
        checksums_asset = find_checksums_asset(assets_tuple)

        semver = extract_release_version(
            item, assets_tuple, platform_asset, product_slug=product_slug
        )
        if semver is None:
            continue
        if norm_channel == "stable" and semver.is_prerelease:
            continue

        raw_html = str(item.get("html_url") or "").strip()
        html_url = ""
        if raw_html:
            try:
                html_url = validate_https_url(
                    raw_html,
                    host_allowed=is_allowed_web_host,
                    label="release HTML URL",
                )
            except UpdateError:
                html_url = ""

        tag_name = str(item.get("tag_name") or "").strip()
        rel_name = str(item.get("name") or tag_name).strip()
        published_at = str(item.get("published_at") or "").strip()
        body = str(item.get("body") or "")

        candidates.append(
            ReleaseInfo(
                tag_name=tag_name,
                name=rel_name,
                version=semver.canonical,
                semver=semver,
                prerelease=is_pre or semver.is_prerelease,
                published_at=published_at,
                html_url=html_url,
                body=body,
                platform_asset=platform_asset,
                checksums_asset=checksums_asset,
                all_assets=assets_tuple,
            )
        )

    candidates.sort(
        key=lambda rel: (
            rel.semver,
            1 if (rel.platform_asset is not None and rel.checksums_asset is not None) else 0,
            _published_sort_key(rel.published_at),
        ),
        reverse=True,
    )
    return candidates


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse a ``SHA256SUMS(.txt)`` manifest into ``{filename: lowercase_hex_digest}``.

    Rejects path-traversal entries and conflicting duplicate filenames (fail-closed).
    """
    if not isinstance(text, str):
        raise ChecksumError("SHA256SUMS manifest must be text")
    mapping: dict[str, str] = {}
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.fullmatch(line)
        if match is None:
            raise ChecksumError(f"malformed SHA256SUMS line {line_no}")
        digest = match.group(1).lower()
        raw_name = match.group(2).strip()
        if raw_name.startswith("./"):
            raw_name = raw_name[2:]
        try:
            filename = _safe_asset_filename(raw_name)
        except UpdateError as exc:
            raise ChecksumError(f"unsafe filename on SHA256SUMS line {line_no}: {raw_name!r}") from exc
        existing = mapping.get(filename)
        if existing is not None and not hmac.compare_digest(existing, digest):
            raise ChecksumError(f"conflicting SHA-256 entries for {filename!r}")
        mapping[filename] = digest
    if not mapping:
        raise ChecksumError("SHA256SUMS manifest contains no checksum entries")
    return mapping


def resolve_expected_sha256(manifest_text: str, asset: ReleaseAsset) -> str:
    """Resolve and cross-check the expected SHA-256 hex digest for ``asset``."""
    entries = parse_sha256sums(manifest_text)
    expected = entries.get(asset.name)
    if expected is None:
        raise ChecksumError(f"SHA256SUMS manifest does not contain an entry for {asset.name!r}")
    if asset.api_digest:
        api_hex = asset.api_digest.split(":", 1)[1].lower()
        if not hmac.compare_digest(expected, api_hex):
            raise ChecksumError(
                f"SHA256SUMS digest for {asset.name!r} disagrees with GitHub release asset digest"
            )
    return expected


def compute_file_sha256(path: Path) -> str:
    """Compute the lowercase SHA-256 hex digest of ``path``."""
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def verify_file_sha256(path: Path, expected_hex: str) -> str:
    """Verify ``path`` against ``expected_hex`` (fail-closed, constant-time compare)."""
    if not isinstance(expected_hex, str) or not _SHA256_HEX_RE.fullmatch(expected_hex.strip()):
        raise ChecksumError("invalid expected SHA-256 digest")
    expected = expected_hex.strip().lower()
    if not Path(path).is_file():
        raise ChecksumError(f"file missing for SHA-256 verification: {path}")
    actual = compute_file_sha256(Path(path))
    if not hmac.compare_digest(actual, expected):
        raise ChecksumError(
            f"SHA-256 mismatch for {Path(path).name}: expected {expected[:16]}..., got {actual[:16]}..."
        )
    return actual


def default_staging_root(
    product_name: str = PRODUCT_NAME,
    product_slug: str = PRODUCT_SLUG,
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the per-user update staging directory."""
    plat = sys.platform if platform is None else platform
    env = os.environ if environ is None else environ
    home = Path(env.get("HOME") or Path.home())
    if plat == "darwin":
        return home / "Library" / "Caches" / product_name / "Updates"
    if plat.startswith("win"):
        base = env.get("LOCALAPPDATA") or env.get("TEMP")
        root = Path(base) if base else home / "AppData" / "Local"
        return root / product_name / "Updates"
    base = env.get("XDG_CACHE_HOME")
    root = Path(base) if base else home / ".cache"
    return root / product_slug / "updates"


class UpdateClient:
    """Stateless GitHub Releases client for discovery, download, and SHA-256 verification."""

    def __init__(
        self,
        *,
        repo: str | None = None,
        current_version: str = __version__,
        product_slug: str = PRODUCT_SLUG,
        platform_target: PlatformTarget | None = None,
        is_packaged: bool | None = None,
        api_timeout: float = DEFAULT_API_TIMEOUT,
        download_timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
        opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    ) -> None:
        self.repo = resolve_update_repo(repo)
        self.current_version = parse_semver(current_version).canonical
        self.current_semver = parse_semver(current_version)
        self.product_slug = product_slug
        self.platform_target = detect_platform_target() if platform_target is None else platform_target
        self.is_packaged = is_packaged_app() if is_packaged is None else bool(is_packaged)
        self.api_timeout = float(api_timeout)
        self.download_timeout = float(download_timeout)
        self._opener_factory = _build_https_opener if opener_factory is None else opener_factory

    @property
    def user_agent(self) -> str:
        return f"{self.product_slug}/{self.current_version}"

    def _open_url(
        self,
        url: str,
        *,
        host_allowed: Callable[[str], bool],
        accept: str,
        timeout: float,
    ):
        validated = validate_https_url(url, host_allowed=host_allowed, label="request URL")
        req = urllib.request.Request(
            validated,
            headers={
                "User-Agent": self.user_agent,
                "Accept": accept,
                "X-GitHub-Api-Version": "2022-11-28",
            },
            method="GET",
        )
        opener = self._opener_factory(host_allowed)
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            detail = f"HTTP {exc.code}"
            if exc.code == 403 and exc.headers and exc.headers.get("X-RateLimit-Remaining") == "0":
                detail = "GitHub API rate limit exceeded (HTTP 403)"
            elif exc.code == 404:
                detail = f"Release endpoint not found for {self.repo} (HTTP 404)"
            raise NetworkUpdateError(detail) from exc
        except urllib.error.URLError as exc:
            raise NetworkUpdateError(f"Network error: {exc.reason}") from exc
        except TimeoutError as exc:
            raise NetworkUpdateError("Update request timed out") from exc
        except ssl.SSLError as exc:
            raise NetworkUpdateError(f"TLS verification failed: {exc}") from exc
        except OSError as exc:
            raise NetworkUpdateError(f"Connection error: {exc}") from exc

    def _read_bounded(
        self,
        response: Any,
        *,
        max_bytes: int,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise UpdateCancelledError("Update check cancelled")
            chunk = response.read(DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise UpdateError(f"response exceeded maximum allowed size ({max_bytes} bytes)")
            chunks.append(chunk)
        return b"".join(chunks)

    def fetch_releases(
        self,
        *,
        channel: str = DEFAULT_UPDATE_CHANNEL,
        per_page: int = DEFAULT_RELEASES_PER_PAGE,
        cancel_event: threading.Event | None = None,
    ) -> list[ReleaseInfo]:
        """Fetch and parse GitHub Releases for ``self.repo``."""
        count = max(1, min(100, int(per_page)))
        url = f"https://api.github.com/repos/{self.repo}/releases?per_page={count}"
        with self._open_url(
            url,
            host_allowed=is_allowed_api_host,
            accept="application/vnd.github+json",
            timeout=self.api_timeout,
        ) as response:
            raw_bytes = self._read_bounded(
                response,
                max_bytes=MAX_API_RESPONSE_BYTES,
                cancel_event=cancel_event,
            )
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise UpdateError("Failed to parse GitHub Releases JSON response") from exc
        return parse_releases(
            payload,
            channel=channel,
            target=self.platform_target,
            product_slug=self.product_slug,
        )

    def check_for_updates(
        self,
        *,
        channel: str = DEFAULT_UPDATE_CHANNEL,
        skipped_version: str = "",
        cancel_event: threading.Event | None = None,
    ) -> UpdateCheckResult:
        """Query GitHub Releases and compare the newest matching version against current."""
        norm_channel = channel if channel in UPDATE_CHANNELS else DEFAULT_UPDATE_CHANNEL
        releases = self.fetch_releases(channel=norm_channel, cancel_event=cancel_event)
        latest = releases[0] if releases else None
        update_available = bool(latest is not None and latest.semver > self.current_semver)
        skipped = bool(
            update_available
            and latest is not None
            and skipped_version
            and versions_equal(latest.version, skipped_version)
        )
        return UpdateCheckResult(
            current_version=self.current_version,
            channel=norm_channel,
            repo=self.repo,
            platform_target=self.platform_target,
            is_packaged=self.is_packaged,
            latest=latest,
            update_available=update_available,
            skipped=skipped,
        )

    def fetch_checksums_manifest(
        self,
        release: ReleaseInfo,
        *,
        cancel_event: threading.Event | None = None,
    ) -> str:
        """Download the release's ``SHA256SUMS(.txt)`` manifest (fail-closed if absent)."""
        if release.checksums_asset is None:
            raise ChecksumError(
                f"Release v{release.version} does not publish a SHA256SUMS manifest; "
                "refusing to download unverified binaries."
            )
        with self._open_url(
            release.checksums_asset.download_url,
            host_allowed=is_allowed_download_host,
            accept="application/octet-stream",
            timeout=self.api_timeout,
        ) as response:
            raw = self._read_bounded(
                response,
                max_bytes=MAX_MANIFEST_BYTES,
                cancel_event=cancel_event,
            )
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ChecksumError("SHA256SUMS manifest is not valid UTF-8 text") from exc

    def download_and_verify(
        self,
        release: ReleaseInfo,
        *,
        staging_root: Path | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> VerifiedDownload:
        """Download ``release.platform_asset`` and enforce mandatory SHA-256 verification."""
        asset = release.platform_asset
        if asset is None:
            raise UpdateError(
                f"Release v{release.version} has no packaged installer for {self.platform_target.label}."
            )
        filename = _safe_asset_filename(asset.name)
        manifest_text = self.fetch_checksums_manifest(release, cancel_event=cancel_event)
        expected_sha256 = resolve_expected_sha256(manifest_text, asset)

        root = (default_staging_root() if staging_root is None else Path(staging_root)).resolve()
        dest_dir = root / f"v{release.version}"
        dest_dir.mkdir(parents=True, exist_ok=True)
        final_path = dest_dir / filename

        # Reuse an already downloaded file only if its SHA-256 matches the fresh manifest.
        if final_path.is_file():
            try:
                actual = verify_file_sha256(final_path, expected_sha256)
                size = final_path.stat().st_size
                if on_progress is not None:
                    on_progress(size, size)
                return VerifiedDownload(
                    release=release,
                    asset=asset,
                    path=final_path,
                    sha256=actual,
                    size=size,
                )
            except ChecksumError:
                try:
                    final_path.unlink()
                except OSError:
                    pass

        fd, part_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".part", dir=dest_dir)
        part_path = Path(part_name)
        downloaded = 0
        hasher = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as handle:
                with self._open_url(
                    asset.download_url,
                    host_allowed=is_allowed_download_host,
                    accept="application/octet-stream",
                    timeout=self.download_timeout,
                ) as response:
                    total_bytes = asset.size
                    header_len = response.headers.get("Content-Length") if response.headers else None
                    if header_len and header_len.isdigit():
                        total_bytes = int(header_len)
                    if total_bytes > MAX_DOWNLOAD_BYTES:
                        raise UpdateError(
                            f"Release asset {filename!r} exceeds maximum allowed size ({MAX_DOWNLOAD_BYTES} bytes)"
                        )
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise UpdateCancelledError("Download cancelled by operator")
                        chunk = response.read(DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > MAX_DOWNLOAD_BYTES:
                            raise UpdateError(
                                f"Downloaded bytes exceeded maximum allowed size ({MAX_DOWNLOAD_BYTES} bytes)"
                            )
                        handle.write(chunk)
                        hasher.update(chunk)
                        if on_progress is not None:
                            on_progress(downloaded, total_bytes)
            actual_sha256 = hasher.hexdigest().lower()
            if not hmac.compare_digest(actual_sha256, expected_sha256):
                raise ChecksumError(
                    f"SHA-256 verification failed for {filename}: "
                    f"expected {expected_sha256[:16]}..., got {actual_sha256[:16]}..."
                )
            os.replace(part_path, final_path)
            return VerifiedDownload(
                release=release,
                asset=asset,
                path=final_path,
                sha256=actual_sha256,
                size=downloaded,
            )
        except Exception:
            try:
                if part_path.exists():
                    part_path.unlink()
            except OSError:
                pass
            raise


# ---------------------------------------------------------------------------
# Platform installation hand-off (Windows Inno Setup & macOS .app/.dmg)
# ---------------------------------------------------------------------------


def plan_windows_installer_command(
    download: VerifiedDownload,
    *,
    install_dir: Path | None = None,
) -> list[str]:
    """Build Inno Setup command-line arguments for a clean in-place Windows upgrade."""
    installer = Path(download.path).resolve()
    if installer.suffix.lower() != ".exe":
        raise UpdateError(f"expected Windows .exe installer, got {installer.name!r}")
    cmd = [
        str(installer),
        "/SP-",
        "/CLOSEAPPLICATIONS",
        "/NORESTART",
    ]
    if install_dir is not None:
        cmd.append(f"/DIR={Path(install_dir).resolve()}")
    return cmd


def validate_macos_zip_archive(zip_path: Path) -> str:
    """Validate a macOS release ``.zip`` against zip-slip, symlink escape, and zip bombs.

    Returns the top-level ``<AppName>.app`` bundle directory name inside the archive.
    """
    zip_path = Path(zip_path)
    if not zip_path.is_file():
        raise UpdateError(f"macOS archive does not exist: {zip_path}")
    virtual_root = Path("/__stage_root__")
    top_bundles: set[str] = set()
    total_uncompressed = 0
    entry_count = 0

    with zipfile.ZipFile(zip_path, "r") as archive:
        for info in archive.infolist():
            entry_count += 1
            if entry_count > MAX_ZIP_ENTRIES:
                raise UpdateError("macOS update archive contains too many entries")
            name = info.filename
            if not name or "\x00" in name or name.startswith("/") or "\\" in name:
                raise UpdateError(f"unsafe path in macOS archive: {name!r}")
            parts = Path(name).parts
            if not parts or any(part in {"", ".", ".."} for part in parts):
                raise UpdateError(f"unsafe relative component in macOS archive: {name!r}")
            if not parts[0].endswith(".app"):
                raise UpdateError(
                    f"unexpected top-level entry {parts[0]!r} in macOS archive (expected .app bundle)"
                )
            top_bundles.add(parts[0])
            if len(top_bundles) > 1:
                raise UpdateError("macOS update archive must contain exactly one .app bundle")

            total_uncompressed += max(0, int(info.file_size))
            if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise UpdateError("macOS update archive exceeds uncompressed size limit")

            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                target_raw = archive.read(info).decode("utf-8", errors="strict")
                if not target_raw or "\x00" in target_raw or target_raw.startswith("/"):
                    raise UpdateError(
                        f"unsafe symlink target in macOS archive: {name!r} -> {target_raw!r}"
                    )
                entry_path = virtual_root.joinpath(*parts)
                resolved_target = Path(os.path.normpath(str(entry_path.parent / target_raw)))
                try:
                    resolved_target.relative_to(virtual_root / parts[0])
                except ValueError as exc:
                    raise UpdateError(
                        f"symlink escapes .app bundle in macOS archive: {name!r} -> {target_raw!r}"
                    ) from exc

    if len(top_bundles) != 1:
        raise UpdateError("macOS update archive does not contain an .app bundle")
    return next(iter(top_bundles))


def validate_staged_macos_app(
    staged_app: Path,
    *,
    expected_version: str,
    expected_bundle_id: str | None = None,
    verify_codesign: bool = True,
    codesign_runner: Callable[[Sequence[str]], None] | None = None,
) -> Path:
    """Validate an extracted macOS ``.app`` bundle's Info.plist, executable, and signature."""
    staged_app = Path(staged_app).resolve()
    info_path = staged_app / "Contents" / "Info.plist"
    if not info_path.is_file() or info_path.is_symlink():
        raise UpdateError(f"staged macOS bundle is missing Contents/Info.plist: {staged_app}")
    try:
        with info_path.open("rb") as handle:
            info = plistlib.load(handle)
    except Exception as exc:
        raise UpdateError(f"failed to parse staged Info.plist: {exc}") from exc

    bundle_id = str(info.get("CFBundleIdentifier") or "").strip()
    if expected_bundle_id and bundle_id != expected_bundle_id:
        raise UpdateError(
            f"staged bundle identifier {bundle_id!r} does not match installed {expected_bundle_id!r}"
        )
    bundle_ver = str(info.get("CFBundleShortVersionString") or "").strip()
    if not versions_equal(bundle_ver, expected_version):
        raise UpdateError(
            f"staged bundle version {bundle_ver!r} does not match expected {expected_version!r}"
        )
    exec_name = str(info.get("CFBundleExecutable") or "").strip()
    if not exec_name or "/" in exec_name or "\\" in exec_name or exec_name in {".", ".."}:
        raise UpdateError(f"invalid CFBundleExecutable in staged Info.plist: {exec_name!r}")
    executable = (staged_app / "Contents" / "MacOS" / exec_name).resolve()
    try:
        executable.relative_to(staged_app)
    except ValueError as exc:
        raise UpdateError("staged CFBundleExecutable escapes .app bundle") from exc
    if not executable.is_file():
        raise UpdateError(f"staged bundle executable is missing: {executable}")
    if not os.access(executable, os.X_OK):
        raise UpdateError(f"staged bundle executable is not executable: {executable}")

    if verify_codesign:
        cmd = ("codesign", "--verify", "--deep", "--strict", str(staged_app))
        if codesign_runner is not None:
            codesign_runner(cmd)
        else:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip()
                raise UpdateError(f"codesign verification failed for staged app: {detail}")
    return staged_app


def render_macos_replace_script(
    *,
    parent_pid: int,
    staged_app: Path,
    target_app: Path,
    stage_root: Path,
    relaunch: bool = True,
    wait_seconds: int = 30,
) -> str:
    """Render an atomic rollback-safe POSIX shell script for macOS ``.app`` replacement."""
    backup_app = target_app.with_name(f"{target_app.stem}.backup{target_app.suffix}")
    polls = max(1, int(wait_seconds) * 2)
    relaunch_line = (
        f'open -n {shlex.quote(str(target_app))} >/dev/null 2>&1 || true\n'
        if relaunch
        else ""
    )
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        f"PARENT_PID={int(parent_pid)}\n"
        f"STAGED={shlex.quote(str(staged_app))}\n"
        f"TARGET={shlex.quote(str(target_app))}\n"
        f"BACKUP={shlex.quote(str(backup_app))}\n"
        f"STAGE_ROOT={shlex.quote(str(stage_root))}\n"
        "\n"
        "# Wait for the running app process to exit cleanly before swapping bundles.\n"
        "i=0\n"
        f"while [ \"$i\" -lt {polls} ]; do\n"
        "  if ! kill -0 \"$PARENT_PID\" 2>/dev/null; then\n"
        "    break\n"
        "  fi\n"
        "  sleep 0.5\n"
        "  i=$((i + 1))\n"
        "done\n"
        "if kill -0 \"$PARENT_PID\" 2>/dev/null; then\n"
        "  exit 1\n"
        "fi\n"
        "\n"
        "if [ ! -d \"$STAGED\" ]; then\n"
        "  exit 1\n"
        "fi\n"
        "rm -rf \"$BACKUP\"\n"
        "had_target=0\n"
        "if [ -e \"$TARGET\" ] || [ -L \"$TARGET\" ]; then\n"
        "  had_target=1\n"
        "  mv \"$TARGET\" \"$BACKUP\"\n"
        "fi\n"
        "if ! mv \"$STAGED\" \"$TARGET\"; then\n"
        "  if [ \"$had_target\" -eq 1 ] && [ -e \"$BACKUP\" ]; then\n"
        "    mv \"$BACKUP\" \"$TARGET\" || true\n"
        "  fi\n"
        "  exit 1\n"
        "fi\n"
        "if [ \"$had_target\" -eq 1 ]; then\n"
        "  rm -rf \"$BACKUP\" || true\n"
        "fi\n"
        f"{relaunch_line}"
        "rm -rf \"$STAGE_ROOT\" || true\n"
    )


def stage_macos_zip_update(
    download: VerifiedDownload,
    target_app: Path,
    *,
    parent_pid: int | None = None,
    verify_codesign: bool = True,
    extractor: Callable[[Path, Path], None] | None = None,
    codesign_runner: Callable[[Sequence[str]], None] | None = None,
    relaunch: bool = True,
) -> Path:
    """Verify, extract, validate, and prepare a rollback-safe macOS replacement script.

    Returns the path to the generated executable helper script inside a fresh staging directory.
    """
    target_app = Path(target_app).resolve()
    if target_app.suffix != ".app":
        raise UpdateError(f"target macOS path is not an .app bundle: {target_app}")
    if not os.access(target_app.parent, os.W_OK):
        raise UpdateError(
            f"Cannot write to {target_app.parent}. Move the app to a writable folder "
            "or install the verified archive manually."
        )

    # Re-verify SHA-256 right before unpacking to close any TOCTOU window.
    verify_file_sha256(download.path, download.sha256)
    bundle_name = validate_macos_zip_archive(download.path)

    expected_bundle_id: str | None = None
    current_plist = target_app / "Contents" / "Info.plist"
    if current_plist.is_file():
        try:
            with current_plist.open("rb") as handle:
                current_info = plistlib.load(handle)
            expected_bundle_id = str(current_info.get("CFBundleIdentifier") or "").strip() or None
        except Exception:
            expected_bundle_id = None

    stage_root = Path(
        tempfile.mkdtemp(
            prefix=f"{PRODUCT_SLUG}-apply-v{download.release.version}-",
            dir=download.path.parent,
        )
    )
    extract_dir = stage_root / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    try:
        if extractor is not None:
            extractor(download.path, extract_dir)
        else:
            res = subprocess.run(
                ("ditto", "-x", "-k", str(download.path), str(extract_dir)),
                capture_output=True,
                text=True,
                timeout=120,
            )
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip()
                raise UpdateError(f"failed to extract macOS update archive: {detail}")

        staged_app = extract_dir / bundle_name
        validate_staged_macos_app(
            staged_app,
            expected_version=download.release.version,
            expected_bundle_id=expected_bundle_id,
            verify_codesign=verify_codesign,
            codesign_runner=codesign_runner,
        )
        script_path = stage_root / "apply_update.sh"
        script_text = render_macos_replace_script(
            parent_pid=os.getpid() if parent_pid is None else int(parent_pid),
            staged_app=staged_app,
            target_app=target_app,
            stage_root=stage_root,
            relaunch=relaunch,
        )
        script_path.write_text(script_text, encoding="utf-8")
        script_path.chmod(0o700)
        return script_path
    except Exception:
        shutil.rmtree(stage_root, ignore_errors=True)
        raise


@dataclass(frozen=True)
class LaunchInstallResult:
    """Outcome of handing off a verified update package to the OS installer/helper."""

    should_quit: bool
    message: str
    command: tuple[str, ...] = ()


def launch_verified_update(
    download: VerifiedDownload,
    *,
    safety: InstallSafetyState,
    sys_platform: str | None = None,
    packaged: bool | None = None,
    executable: Path | None = None,
    popen_fn: Callable[..., Any] | None = None,
) -> LaunchInstallResult:
    """Re-verify SHA-256, enforce safety gates, and launch the platform updater."""
    blockers = check_install_safety(safety)
    if blockers:
        raise UnsafeInstallError(" ".join(blockers))

    # Mandatory fail-closed re-verification right before execution.
    verify_file_sha256(download.path, download.sha256)

    plat = (sys.platform if sys_platform is None else sys_platform).lower()
    is_pkg = is_packaged_app() if packaged is None else bool(packaged)
    spawn = subprocess.Popen if popen_fn is None else popen_fn

    if plat.startswith("win"):
        install_dir = current_windows_install_dir(executable=executable) if is_pkg else None
        cmd = plan_windows_installer_command(download, install_dir=install_dir)
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        spawn(cmd, close_fds=True, creationflags=creationflags)
        return LaunchInstallResult(
            should_quit=is_pkg,
            message=(
                f"Launched {download.asset.name}. Closing {PRODUCT_NAME} to complete the upgrade."
                if is_pkg
                else f"Launched {download.asset.name}."
            ),
            command=tuple(cmd),
        )

    if plat == "darwin":
        suffix = download.path.suffix.lower()
        if suffix == ".dmg":
            cmd = ["open", str(download.path)]
            spawn(cmd, close_fds=True, start_new_session=True)
            return LaunchInstallResult(
                should_quit=False,
                message=f"Opened verified disk image {download.asset.name}. Drag the app into Applications to update.",
                command=tuple(cmd),
            )
        if suffix == ".zip":
            target_bundle = current_macos_app_bundle(executable=executable) if is_pkg else None
            if target_bundle is None:
                cmd = ["open", "-R", str(download.path)]
                spawn(cmd, close_fds=True, start_new_session=True)
                return LaunchInstallResult(
                    should_quit=False,
                    message=(
                        f"Verified archive saved to {download.path}. "
                        "Running from source, so automatic bundle replacement was skipped."
                    ),
                    command=tuple(cmd),
                )
            script_path = stage_macos_zip_update(download, target_bundle)
            cmd = ["/bin/sh", str(script_path)]
            spawn(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
            return LaunchInstallResult(
                should_quit=True,
                message=f"Staged v{download.release.version}. Closing {PRODUCT_NAME} to swap the application bundle.",
                command=tuple(cmd),
            )
        raise UpdateError(f"unsupported macOS update artifact type: {download.asset.name!r}")

    raise UpdateError(f"automatic installation is not supported on platform {plat!r}")
