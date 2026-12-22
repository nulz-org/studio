"""Core types, SemVer ordering, release parsing, URL allowlisting, and SHA-256 verification."""

from __future__ import annotations

import contextlib
import os
import platform as py_platform
import re
import struct
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from nulz import (
    BUNDLE_IDENTIFIER,
    GITHUB_REPO,
    PRODUCT_SLUG,
)
from nulz import logfile as dashboard_log

LOG = dashboard_log.logger()

UPDATE_CHANNELS: tuple[str, ...] = ("stable", "prerelease")
DEFAULT_UPDATE_CHANNEL = "stable"
DEFAULT_MACOS_BUNDLE_ID = BUNDLE_IDENTIFIER

DEFAULT_API_TIMEOUT = 10.0
DEFAULT_DOWNLOAD_TIMEOUT = 30.0
DEFAULT_RELEASES_PER_PAGE = 50
MAX_RELEASE_PAGES = 4
DOWNLOAD_CHUNK_BYTES = 64 * 1024
MAX_API_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_BYTES = 1 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024
MAX_ZIP_ENTRIES = 50_000
MAX_SYMLINK_TARGET_BYTES = 4096
MAX_SYMLINK_DEPTH = 32
MAX_REDIRECTS = 5

ALLOWED_API_HOSTS: frozenset[str] = frozenset({"api.github.com"})
ALLOWED_WEB_HOSTS: frozenset[str] = frozenset({"github.com"})
ALLOWED_ASSET_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)

CHECKSUM_FILENAMES: frozenset[str] = frozenset({"sha256sums.txt", "sha256sums"})
HEADLESS_QPA_PLATFORMS: frozenset[str] = frozenset({"offscreen", "minimal", "vnc"})

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SEMVER_RE = re.compile(
    r"^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class UpdateError(RuntimeError):
    """Base error raised for update discovery, download, verification, or launch failures."""


class NetworkUpdateError(UpdateError):
    """Raised when the GitHub API or asset download fails due to network/HTTP errors."""


class ChecksumError(UpdateError):
    """Raised when SHA256SUMS is missing, malformed, or does not match the downloaded file."""


class UpdateCancelledError(UpdateError):
    """Raised when an operator cancels an in-flight update download or check."""


class UnsafeInstallError(UpdateError):
    """Raised when an active recording, flashing, or live session blocks installation."""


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

    def _cmp_key(self) -> tuple[int, int, int, int, tuple[tuple[int, int, str], ...]]:
        # SemVer 2.0.0 section 11: stable release has higher precedence than any pre-release;
        # numeric identifiers have lower precedence than non-numeric identifiers.
        if not self.prerelease:
            return (self.major, self.minor, self.patch, 1, ())
        pre_key: list[tuple[int, int, str]] = []
        for ident in self.prerelease:
            if ident.isdigit():
                pre_key.append((0, int(ident), ""))
            else:
                pre_key.append((1, 0, ident))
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
        parts = tuple(str(seg) for seg in pre_raw.split("."))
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


def _strip_single_v(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned[0] in ("v", "V") and cleaned[1].isdigit():
        return cleaned[1:]
    return cleaned


def versions_equal(left: str, right: str) -> bool:
    """Return True when two version strings parse to the same SemVer precedence."""
    if not left or not right:
        return False
    try:
        return parse_semver(left) == parse_semver(right)
    except ValueError:
        return _strip_single_v(left) == _strip_single_v(right)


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


def is_packaged_app() -> bool:
    """Return True when running from a PyInstaller frozen executable/bundle."""
    return bool(getattr(sys, "frozen", False))


def resolve_update_repo(
    override: str | None = None,
    *,
    packaged: bool | None = None,
) -> str:
    """Resolve the target GitHub ``owner/repo`` for release checks.

    Packaged builds ignore ``NULZ_UPDATE_REPO`` to prevent environment-variable
    hijacking of the update feed; source checkouts may override via env.
    """
    if override is not None and override.strip():
        return validate_github_repo(override)
    is_pkg = is_packaged_app() if packaged is None else bool(packaged)
    if not is_pkg:
        env_repo = os.environ.get("NULZ_UPDATE_REPO", "").strip()
        if env_repo:
            try:
                return validate_github_repo(env_repo)
            except ValueError:
                LOG.warning("ignoring invalid NULZ_UPDATE_REPO=%r", env_repo)
    return validate_github_repo(GITHUB_REPO)


def is_allowed_api_host(host: str) -> bool:
    return host.rstrip(".").lower() in ALLOWED_API_HOSTS


def is_allowed_web_host(host: str) -> bool:
    return host.rstrip(".").lower() in ALLOWED_WEB_HOSTS


def is_allowed_download_host(host: str) -> bool:
    return host.rstrip(".").lower() in ALLOWED_ASSET_HOSTS


def validate_https_url(
    url: str,
    *,
    host_allowed: Callable[[str], bool],
    label: str = "URL",
) -> str:
    """Enforce strict HTTPS-only URLs without credentials or control chars on allowlisted hosts."""
    import urllib.parse  # noqa: PLC0415

    if not isinstance(url, str) or not url.strip():
        raise UpdateError(f"missing {label}")
    cleaned = url.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise UpdateError(f"rejected control character in {label}")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise UpdateError(f"malformed {label}: {exc}") from exc
    if parsed.scheme.lower() != "https":
        raise UpdateError(f"rejected non-HTTPS {label}: {cleaned!r}")
    if parsed.username is not None or parsed.password is not None:
        raise UpdateError(f"rejected credentials in {label}")
    host = (parsed.hostname or "").strip().lower()
    if not host or not host_allowed(host):
        raise UpdateError(f"rejected untrusted host {host!r} for {label}")
    if port not in (None, 443):
        raise UpdateError(f"rejected non-standard HTTPS port {port} for {label}")
    return cleaned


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
            return PlatformTarget("windows", "x64", supported=True, label="Windows x64")
        return PlatformTarget(
            "windows",
            raw_machine or "other",
            supported=False,
            label=f"Windows ({raw_machine or 'unknown'})",
        )
    if plat == "darwin":
        if raw_machine in {"arm64", "aarch64"}:
            return PlatformTarget(
                "macos",
                "arm64",
                supported=True,
                label="macOS Apple Silicon (arm64)",
            )
        return PlatformTarget(
            "macos",
            raw_machine or "other",
            supported=False,
            label=f"macOS ({raw_machine or 'unknown'})",
        )
    if plat.startswith("linux"):
        arch = "x64" if raw_machine in {"amd64", "x86_64"} else (raw_machine or "other")
        return PlatformTarget("linux", arch, supported=False, label=f"Linux ({arch})")
    return PlatformTarget(
        "other",
        raw_machine or "other",
        supported=False,
        label=f"{plat} ({raw_machine or 'unknown'})",
    )


def current_windows_install_dir(*, executable: Path | None = None) -> Path | None:
    """Return the installation directory of the running packaged Windows executable."""
    exe = Path(executable if executable is not None else sys.executable).resolve()
    if exe.is_file():
        return exe.parent
    return None


def current_macos_app_bundle(*, executable: Path | None = None) -> Path | None:
    """Return the enclosing ``.app`` bundle path for a packaged macOS executable, or None."""
    exe = Path(executable if executable is not None else sys.executable).resolve()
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

    @property
    def is_installable(self) -> bool:
        return self.platform_asset is not None and self.checksums_asset is not None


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
    releases_between: tuple[ReleaseInfo, ...] = ()
    changelog_markdown: str = ""

    @property
    def should_notify(self) -> bool:
        """True when a background check should alert the operator."""
        return (
            self.update_available
            and not self.skipped
            and self.latest is not None
            and self.latest.is_installable
        )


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
        reasons.append(
            "Telemetry recording or log export is active. "
            "Wait for it to finish before installing an update."
        )
    if state.live_connected:
        reasons.append(
            "A live CAN/ECU/sensor session is active. Disconnect before installing an update."
        )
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
        (os.environ.get("QT_QPA_PLATFORM", "") if qpa_platform is None else qpa_platform)
        .strip()
        .lower()
    )
    if qpa in HEADLESS_QPA_PLATFORMS:
        return False
    return not check_install_safety(safety)


def _safe_asset_filename(name: str) -> str:
    cleaned = name.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        raise UpdateError(f"unsafe release asset filename: {name!r}")
    if cleaned in {".", ".."} or Path(cleaned).name != cleaned:
        raise UpdateError(f"unsafe release asset filename: {name!r}")
    return cleaned


def _parse_api_digest(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if cleaned.lower().startswith("sha256:"):
        hex_part = cleaned[7:].strip()
        if _SHA256_HEX_RE.fullmatch(hex_part):
            return f"sha256:{hex_part.lower()}"
    return ""


def _parse_asset(raw: object) -> ReleaseAsset | None:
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
    size = (
        int(raw_size)
        if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0
        else 0
    )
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
    """Pick the best matching installer/archive asset for ``target`` and ``product_slug``."""
    if not target.supported:
        return None
    slug_prefix = f"{product_slug.lower()}-"
    if target.os_name == "windows" and target.arch == "x64":
        patterns: tuple[Callable[[str], bool], ...] = (
            lambda n: n.startswith(slug_prefix) and n.endswith("-windows-x64-setup.exe"),
            lambda n: n.startswith(slug_prefix) and n.endswith("-windows-x64.exe"),
        )
    elif target.os_name == "macos" and target.arch == "arm64":
        patterns = (
            lambda n: n.startswith(slug_prefix) and n.endswith("-macos-arm64.zip"),
            lambda n: n.startswith(slug_prefix) and n.endswith("-macos-arm64.dmg"),
        )
    else:
        return None

    for predicate in patterns:
        for asset in assets:
            if predicate(asset.name.lower()):
                return asset
    return None


def extract_release_version(
    release_doc: Mapping[str, object],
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
        with contextlib.suppress(ValueError):
            return parse_semver(raw_tag.strip())
    return None


def _published_sort_key(published_at: str) -> float:
    if not published_at:
        return 0.0
    try:
        cleaned = published_at.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        return datetime.fromisoformat(cleaned).timestamp()
    except (ValueError, OSError, OverflowError):
        return 0.0


def _parse_single_release(
    item: object,
    *,
    norm_channel: str,
    resolved_target: PlatformTarget,
    product_slug: str,
) -> ReleaseInfo | None:
    if not isinstance(item, Mapping) or item.get("draft") is True:
        return None
    is_pre = item.get("prerelease") is True
    if norm_channel == "stable" and is_pre:
        return None

    raw_assets = item.get("assets")
    parsed_assets = (
        [parsed for raw_a in raw_assets if (parsed := _parse_asset(raw_a)) is not None]
        if isinstance(raw_assets, list)
        else []
    )
    assets_tuple = tuple(parsed_assets)
    platform_asset = match_platform_asset(assets_tuple, resolved_target, product_slug=product_slug)
    checksums_asset = find_checksums_asset(assets_tuple)

    semver = extract_release_version(item, assets_tuple, platform_asset, product_slug=product_slug)
    if semver is None or (norm_channel == "stable" and semver.is_prerelease):
        return None

    raw_html = str(item.get("html_url") or "").strip()
    html_url = ""
    if raw_html:
        with contextlib.suppress(UpdateError):
            html_url = validate_https_url(
                raw_html,
                host_allowed=is_allowed_web_host,
                label="release HTML URL",
            )

    tag_name = str(item.get("tag_name") or "").strip()
    rel_name = str(item.get("name") or tag_name).strip()
    published_at = str(item.get("published_at") or "").strip()
    body = str(item.get("body") or "")
    return ReleaseInfo(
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


def parse_releases(
    payload: object,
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
        rel = _parse_single_release(
            item,
            norm_channel=norm_channel,
            resolved_target=resolved_target,
            product_slug=product_slug,
        )
        if rel is not None:
            candidates.append(rel)

    candidates.sort(
        key=lambda rel: (
            1 if (resolved_target.supported and rel.is_installable) else 0,
            rel.semver,
            _published_sort_key(rel.published_at),
        ),
        reverse=True,
    )
    return candidates
