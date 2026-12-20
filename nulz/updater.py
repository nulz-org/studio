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
  ECU flashing, or a live CAN/protocol/sensor session is active.
- Background update checks are strictly suppressed during ``--smoke-test``,
  offscreen/headless runs, and active recording/flashing/live sessions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import platform as py_platform
import plistlib
import re
import secrets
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
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

from tools.can_dashboard import (
    BUNDLE_IDENTIFIER,
    GITHUB_REPO,
    PRODUCT_NAME,
    PRODUCT_SLUG,
    __version__,
)
from tools.can_dashboard import logfile as dashboard_log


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
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})[ \t]+\*?(.+?)[ \t]*$")
_LINK_ENTRY_RE = re.compile(r"<([^>]+)>([^,]*)")
_LINK_REL_RE = re.compile(r'(?:^|;)\s*rel\s*=\s*(?:"([^"]*)"|([^\s;]+))', re.IGNORECASE)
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
    in_fence = False
    fence_char = ""
    fence_len = 0
    skip_section_level: int | None = None

    for raw_line in lines:
        stripped = raw_line.strip()
        fence_match = _MD_FENCE_RE.match(raw_line)
        if fence_match:
            token = fence_match.group(1)
            trailing = raw_line[fence_match.end():]
            if not in_fence:
                if not (token[0] == "`" and "`" in trailing):
                    in_fence = True
                    fence_char = token[0]
                    fence_len = len(token)
                    if skip_section_level is None:
                        kept.append(raw_line)
                    continue
            elif token[0] == fence_char and len(token) >= fence_len and stripped == token:
                in_fence = False
                fence_char = ""
                fence_len = 0
                if skip_section_level is None:
                    kept.append(raw_line)
                continue
            elif skip_section_level is None:
                kept.append(raw_line)
                continue
            else:
                continue

        if not in_fence:
            heading_match = _MD_HEADING_RE.match(raw_line)
            if heading_match:
                level = len(heading_match.group(1))
                title = heading_match.group(2).strip().lower()
                if skip_section_level is not None:
                    if level <= skip_section_level:
                        skip_section_level = None
                    else:
                        continue
                if title in _BOILERPLATE_SECTIONS:
                    skip_section_level = level
                    continue
            elif skip_section_level is not None:
                continue
            elif stripped and _BOILERPLATE_LINE_RE.fullmatch(stripped):
                continue

        if skip_section_level is not None:
            continue

        if not in_fence:
            bullet_match = _BULLET_COMMIT_SUFFIX_RE.match(raw_line)
            if bullet_match:
                raw_line = bullet_match.group(1)

        kept.append(raw_line)

    # Trim leading/trailing blank lines and collapse consecutive blank lines.
    normalized: list[str] = []
    prev_blank = True
    for line in kept:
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


def build_combined_changelog(
    releases: Sequence["ReleaseInfo"],
    *,
    current_version: str,
    latest: "ReleaseInfo | None" = None,
) -> str:
    """Aggregate cleaned changelogs for all releases between ``current_version`` and ``latest`` (newest first)."""
    try:
        cur_sv = parse_semver(current_version)
    except ValueError:
        return extract_changelog_markdown(latest.body) if latest is not None else ""

    max_sv = latest.semver if latest is not None else None
    included: list[ReleaseInfo] = []
    seen_versions: set[SemVer] = set()
    for rel in sorted(releases, key=lambda item: item.semver, reverse=True):
        if rel.semver <= cur_sv:
            continue
        if max_sv is not None and rel.semver > max_sv:
            continue
        if rel.semver in seen_versions:
            continue
        seen_versions.add(rel.semver)
        included.append(rel)

    if not included:
        return extract_changelog_markdown(latest.body) if latest is not None else ""

    if len(included) == 1:
        return extract_changelog_markdown(included[0].body)

    sections: list[str] = []
    for rel in included:
        cleaned = extract_changelog_markdown(rel.body)
        if not cleaned:
            continue
        first_line = cleaned.splitlines()[0].strip().lower()
        ver_tag = f"v{rel.version}".lower()
        if first_line.startswith("#") and ver_tag in first_line:
            sections.append(cleaned)
        else:
            demoted_lines: list[str] = []
            in_fence = False
            fence_char = ""
            fence_len = 0
            for ln in cleaned.splitlines():
                fm = _MD_FENCE_RE.match(ln)
                if fm is not None:
                    token = fm.group(1)
                    trailing = ln[fm.end():]
                    if not in_fence:
                        if not (token[0] == "`" and "`" in trailing):
                            in_fence = True
                            fence_char = token[0]
                            fence_len = len(token)
                    elif token[0] == fence_char and len(token) >= fence_len and ln.strip() == token:
                        in_fence = False
                        fence_char = ""
                        fence_len = 0
                    demoted_lines.append(ln)
                    continue
                if not in_fence:
                    hm = _MD_HEADING_RE.match(ln)
                    if hm is not None:
                        lvl = min(6, len(hm.group(1)) + 1)
                        demoted_lines.append(f"{'#' * lvl} {hm.group(2)}")
                        continue
                demoted_lines.append(ln)
            sections.append(f"## v{rel.version}\n\n" + "\n".join(demoted_lines))

    if sections:
        return "\n\n".join(sections)
    return extract_changelog_markdown(latest.body) if latest is not None else ""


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

    def _cmp_key(self) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
        # SemVer 2.0.0 section 11: stable release has higher precedence than any pre-release;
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

    Packaged builds ignore ``VQ_UPDATE_REPO`` to prevent environment-variable
    hijacking of the update feed; source checkouts may override via env.
    """
    if override is not None and override.strip():
        return validate_github_repo(override)
    is_pkg = is_packaged_app() if packaged is None else bool(packaged)
    if not is_pkg:
        env_repo = os.environ.get("VQ_UPDATE_REPO", "").strip()
        if env_repo:
            try:
                return validate_github_repo(env_repo)
            except ValueError:
                LOG.warning("ignoring invalid VQ_UPDATE_REPO=%r", env_repo)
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
        try:
            validated = validate_https_url(
                resolved,
                host_allowed=self._host_allowed,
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
        reasons.append("Telemetry recording or log export is active. Wait for it to finish before installing an update.")
    if state.live_connected:
        reasons.append("A live CAN/ECU/sensor session is active. Disconnect before installing an update.")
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
    """Pick the best matching installer/archive asset for ``target`` belonging to ``product_slug``."""
    if not target.supported:
        return None
    slug_prefix = f"{product_slug.lower()}-"
    if target.os_name == "windows" and target.arch == "x64":
        patterns = (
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
    except (ValueError, OSError, OverflowError):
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
            1 if (resolved_target.supported and rel.is_installable) else 0,
            rel.semver,
            _published_sort_key(rel.published_at),
        ),
        reverse=True,
    )
    return candidates


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse a ``SHA256SUMS(.txt)`` manifest into ``{filename: lowercase_hex_digest}``.

    Handles optional UTF-8 BOM and rejects path-traversal or conflicting entries (fail-closed).
    """
    if not isinstance(text, str):
        raise ChecksumError("SHA256SUMS manifest must be text")
    cleaned_text = text.lstrip("\ufeff")
    mapping: dict[str, str] = {}
    for line_no, raw_line in enumerate(cleaned_text.splitlines(), start=1):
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
    """Verify a regular (non-symlink) file against ``expected_hex`` (fail-closed)."""
    if not isinstance(expected_hex, str) or not _SHA256_HEX_RE.fullmatch(expected_hex.strip()):
        raise ChecksumError("invalid expected SHA-256 digest")
    expected = expected_hex.strip().lower()
    target = Path(path)
    if target.is_symlink():
        raise ChecksumError(f"refusing to verify symlinked update artifact: {target}")
    if not target.is_file():
        raise ChecksumError(f"file missing for SHA-256 verification: {target}")
    try:
        actual = compute_file_sha256(target)
    except OSError as exc:
        raise ChecksumError(f"failed reading {target.name} for SHA-256 verification: {exc}") from exc
    if not hmac.compare_digest(actual, expected):
        raise ChecksumError(
            f"SHA-256 mismatch for {target.name}: expected {expected[:16]}..., got {actual[:16]}..."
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


def _extract_next_link(headers: Any, *, base_url: str | None = None) -> str | None:
    if not headers:
        return None
    link_header = headers.get("Link") or headers.get("link")
    if not isinstance(link_header, str) or not link_header:
        return None
    for match in _LINK_ENTRY_RE.finditer(link_header):
        raw_url = match.group(1).strip()
        params = match.group(2)
        rel_match = _LINK_REL_RE.search(params)
        if rel_match is None:
            continue
        rel_value = rel_match.group(1) if rel_match.group(1) is not None else rel_match.group(2)
        rel_tokens = {tok.lower() for tok in (rel_value or "").split() if tok}
        if "next" not in rel_tokens:
            continue
        candidate = urllib.parse.urljoin(base_url, raw_url) if base_url else raw_url
        try:
            return validate_https_url(
                candidate,
                host_allowed=is_allowed_api_host,
                label="next releases page URL",
            )
        except UpdateError:
            return None
    return None


def _ensure_private_dir(path: Path) -> None:
    if path.is_symlink():
        raise UpdateError(f"refusing to use symlinked staging directory: {path}")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UpdateError(f"failed to create staging directory {path}: {exc}") from exc
    if path.is_symlink() or not path.is_dir():
        raise UpdateError(f"invalid staging directory: {path}")
    if os.name != "nt":
        try:
            path.chmod(0o700)
        except OSError:
            pass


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
        self.is_packaged = is_packaged_app() if is_packaged is None else bool(is_packaged)
        self.repo = resolve_update_repo(repo, packaged=self.is_packaged)
        self.current_version = parse_semver(current_version).canonical
        self.current_semver = parse_semver(current_version)
        self.product_slug = product_slug
        self.platform_target = detect_platform_target() if platform_target is None else platform_target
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
        cancel_event: threading.Event | None = None,
    ):
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelledError("Update operation cancelled")
        validated = validate_https_url(url, host_allowed=host_allowed, label="request URL")
        headers = {
            "User-Agent": self.user_agent,
            "Accept": accept,
        }
        host = (urllib.parse.urlsplit(validated).hostname or "").lower()
        if is_allowed_api_host(host):
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        req = urllib.request.Request(validated, headers=headers, method="GET")
        try:
            opener = self._opener_factory(host_allowed)
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            try:
                detail = f"HTTP {exc.code}"
                hdrs = exc.headers
                if exc.code == 429:
                    detail = "GitHub API rate limit exceeded (HTTP 429)"
                elif exc.code == 403 and hdrs and (
                    hdrs.get("X-RateLimit-Remaining") == "0" or hdrs.get("Retry-After") is not None
                ):
                    detail = "GitHub API rate limit exceeded (HTTP 403)"
                elif exc.code == 404:
                    detail = f"Release endpoint not found for {self.repo} (HTTP 404)"
                raise NetworkUpdateError(detail) from exc
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except urllib.error.URLError as exc:
            raise NetworkUpdateError(f"Network error: {exc.reason}") from exc
        except TimeoutError as exc:
            raise NetworkUpdateError("Update request timed out") from exc
        except ssl.SSLError as exc:
            raise NetworkUpdateError(f"TLS verification failed: {exc}") from exc
        except (http.client.HTTPException, OSError) as exc:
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
        try:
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
        except (UpdateCancelledError, UpdateError):
            raise
        except TimeoutError as exc:
            raise NetworkUpdateError("Update request timed out while reading response") from exc
        except ssl.SSLError as exc:
            raise NetworkUpdateError(f"TLS error while reading response: {exc}") from exc
        except (http.client.HTTPException, OSError) as exc:
            raise NetworkUpdateError(f"Network error while reading response: {exc}") from exc
        return b"".join(chunks)

    def fetch_releases(
        self,
        *,
        channel: str = DEFAULT_UPDATE_CHANNEL,
        per_page: int = DEFAULT_RELEASES_PER_PAGE,
        max_pages: int = MAX_RELEASE_PAGES,
        cancel_event: threading.Event | None = None,
    ) -> list[ReleaseInfo]:
        """Fetch and parse GitHub Releases for ``self.repo`` with bounded pagination."""
        count = max(1, min(100, int(per_page)))
        page_limit = max(1, min(10, int(max_pages)))
        next_url: str | None = f"https://api.github.com/repos/{self.repo}/releases?per_page={count}"
        raw_items: list[Any] = []
        visited_urls: set[str] = set()

        for _ in range(page_limit):
            if next_url is None or next_url in visited_urls:
                break
            visited_urls.add(next_url)
            with self._open_url(
                next_url,
                host_allowed=is_allowed_api_host,
                accept="application/vnd.github+json",
                timeout=self.api_timeout,
                cancel_event=cancel_event,
            ) as response:
                raw_bytes = self._read_bounded(
                    response,
                    max_bytes=MAX_API_RESPONSE_BYTES,
                    cancel_event=cancel_event,
                )
                page_next = _extract_next_link(
                    getattr(response, "headers", None),
                    base_url=next_url,
                )
            try:
                payload = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise UpdateError("Failed to parse GitHub Releases JSON response") from exc
            if not isinstance(payload, list):
                raise UpdateError("GitHub Releases API response must be a JSON array")
            raw_items.extend(payload)
            if not payload:
                break
            # Stop early once we have found an installable candidate (or any candidate on unsupported OS)
            # AND have either reached current_semver or exhausted pagination (so multi-release changelogs
            # include every intermediate release).
            so_far = parse_releases(
                raw_items,
                channel=channel,
                target=self.platform_target,
                product_slug=self.product_slug,
            )
            has_candidate = (
                any(rel.is_installable for rel in so_far)
                if self.platform_target.supported
                else bool(so_far)
            )
            covered_current = bool(so_far) and min(rel.semver for rel in so_far) <= self.current_semver
            if has_candidate and (covered_current or page_next is None):
                return so_far
            next_url = page_next

        return parse_releases(
            raw_items,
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
        releases_between: tuple[ReleaseInfo, ...] = ()
        changelog_md = ""
        if update_available and latest is not None:
            between_list: list[ReleaseInfo] = []
            seen_sv: set[SemVer] = set()
            for rel in sorted(releases, key=lambda item: item.semver, reverse=True):
                if self.current_semver < rel.semver <= latest.semver and rel.semver not in seen_sv:
                    seen_sv.add(rel.semver)
                    between_list.append(rel)
            releases_between = tuple(between_list)
            changelog_md = build_combined_changelog(
                releases_between,
                current_version=self.current_version,
                latest=latest,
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
            releases_between=releases_between,
            changelog_markdown=changelog_md,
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
            cancel_event=cancel_event,
        ) as response:
            raw = self._read_bounded(
                response,
                max_bytes=MAX_MANIFEST_BYTES,
                cancel_event=cancel_event,
            )
        try:
            return raw.decode("utf-8-sig")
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
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelledError("Download cancelled by operator")
        asset = release.platform_asset
        if asset is None:
            raise UpdateError(
                f"Release v{release.version} has no packaged installer for {self.platform_target.label}."
            )
        filename = _safe_asset_filename(asset.name)
        manifest_text = self.fetch_checksums_manifest(release, cancel_event=cancel_event)
        expected_sha256 = resolve_expected_sha256(manifest_text, asset)

        raw_root = default_staging_root() if staging_root is None else Path(staging_root)
        if raw_root.is_symlink():
            raise UpdateError(f"refusing to use symlinked staging root: {raw_root}")
        root = raw_root.resolve()
        _ensure_private_dir(root)
        dest_dir = root / f"v{release.version}"
        _ensure_private_dir(dest_dir)
        final_path = dest_dir / filename

        if final_path.is_symlink():
            try:
                final_path.unlink()
            except OSError as exc:
                raise UpdateError(f"refusing to overwrite symlinked artifact {final_path}: {exc}") from exc
        elif final_path.is_dir():
            raise UpdateError(f"cannot write update artifact because a directory exists at {final_path}")

        # Reuse an already downloaded regular file only if its SHA-256 matches the fresh manifest.
        if final_path.is_file():
            try:
                actual = verify_file_sha256(final_path, expected_sha256)
                size = final_path.stat().st_size
                if size > 0:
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
                pass
            try:
                final_path.unlink()
            except OSError:
                pass

        try:
            fd, part_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".part", dir=dest_dir)
        except OSError as exc:
            raise UpdateError(f"Failed to create temporary update file in {dest_dir}: {exc}") from exc
        part_path = Path(part_name)
        downloaded = 0
        hasher = hashlib.sha256()
        try:
            try:
                raw_handle = os.fdopen(fd, "wb")
            except OSError as exc:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise UpdateError(f"Failed to open temporary update file: {exc}") from exc
            try:
                with raw_handle as handle:
                    with self._open_url(
                        asset.download_url,
                        host_allowed=is_allowed_download_host,
                        accept="application/octet-stream",
                        timeout=self.download_timeout,
                        cancel_event=cancel_event,
                    ) as response:
                        total_bytes = asset.size
                        expected_len: int | None = None
                        header_len = response.headers.get("Content-Length") if response.headers else None
                        if isinstance(header_len, str) and header_len.strip().isdigit():
                            expected_len = int(header_len.strip())
                            total_bytes = expected_len
                        if total_bytes > MAX_DOWNLOAD_BYTES:
                            raise UpdateError(
                                f"Release asset {filename!r} exceeds maximum allowed size ({MAX_DOWNLOAD_BYTES} bytes)"
                            )
                        while True:
                            if cancel_event is not None and cancel_event.is_set():
                                raise UpdateCancelledError("Download cancelled by operator")
                            try:
                                chunk = response.read(DOWNLOAD_CHUNK_BYTES)
                            except TimeoutError as exc:
                                raise NetworkUpdateError("Download timed out") from exc
                            except ssl.SSLError as exc:
                                raise NetworkUpdateError(f"TLS error during download: {exc}") from exc
                            except (http.client.HTTPException, OSError) as exc:
                                raise NetworkUpdateError(f"Network error during download: {exc}") from exc
                            if not chunk:
                                break
                            downloaded += len(chunk)
                            if downloaded > MAX_DOWNLOAD_BYTES:
                                raise UpdateError(
                                    f"Downloaded bytes exceeded maximum allowed size ({MAX_DOWNLOAD_BYTES} bytes)"
                                )
                            try:
                                handle.write(chunk)
                            except OSError as exc:
                                raise UpdateError(f"Failed to write update file to disk: {exc}") from exc
                            hasher.update(chunk)
                            if on_progress is not None:
                                on_progress(downloaded, total_bytes)
                    try:
                        handle.flush()
                    except OSError as exc:
                        raise UpdateError(f"Failed to flush update file to disk: {exc}") from exc
            except OSError as exc:
                raise UpdateError(f"Failed to finalize temporary update file: {exc}") from exc
            if downloaded == 0:
                raise NetworkUpdateError(f"Downloaded 0 bytes for {filename}")
            if expected_len is not None and downloaded != expected_len:
                raise NetworkUpdateError(
                    f"Incomplete download for {filename}: received {downloaded} of {expected_len} bytes"
                )
            actual_sha256 = hasher.hexdigest().lower()
            if not hmac.compare_digest(actual_sha256, expected_sha256):
                raise ChecksumError(
                    f"SHA-256 verification failed for {filename}: "
                    f"expected {expected_sha256[:16]}..., got {actual_sha256[:16]}..."
                )
            try:
                os.replace(part_path, final_path)
            except OSError as exc:
                raise UpdateError(f"Failed to place verified update file at {final_path}: {exc}") from exc
            return VerifiedDownload(
                release=release,
                asset=asset,
                path=final_path,
                sha256=actual_sha256,
                size=downloaded,
            )
        except Exception:
            try:
                if part_path.exists() or part_path.is_symlink():
                    part_path.unlink()
            except OSError:
                pass
            raise


# ---------------------------------------------------------------------------
# Platform installation hand-off (Windows Inno Setup & macOS .app/.dmg)
# ---------------------------------------------------------------------------


def _path_is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def plan_windows_installer_command(
    download: VerifiedDownload,
    *,
    install_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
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
        resolved_dir = Path(install_dir).resolve()
        env = os.environ if environ is None else environ
        pf_candidates = [
            Path(env[key])
            for key in ("ProgramFiles", "ProgramFiles(x86)", "PROGRAMFILES", "ProgramW6432")
            if env.get(key)
        ]
        user_candidates = [
            Path(env[key])
            for key in ("LOCALAPPDATA", "USERPROFILE")
            if env.get(key)
        ]
        if any(_path_is_within(resolved_dir, base) for base in pf_candidates):
            cmd.append("/ALLUSERS")
        elif any(_path_is_within(resolved_dir, base) for base in user_candidates):
            cmd.append("/CURRENTUSER")
        cmd.append(f"/DIR={resolved_dir}")
    return cmd


def _norm_zip_segment(segment: str) -> str:
    """Normalize a path segment for case-insensitive and Unicode NFD/NFC collision checks."""
    return unicodedata.normalize("NFD", segment).casefold()


def _norm_zip_parts(parts: Sequence[str]) -> tuple[str, ...]:
    return tuple(_norm_zip_segment(part) for part in parts)


def _rmtree_force(path: Path) -> None:
    """Remove a directory tree strictly inside ``path``, unlocking restrictive modes first."""
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        try:
            path.unlink()
        except OSError:
            pass
        return

    stack: list[Path] = [path]
    while stack:
        cur = stack.pop()
        if cur.is_symlink():
            continue
        if os.name != "nt":
            try:
                os.chmod(cur, 0o700)
            except OSError:
                pass
        try:
            with os.scandir(cur) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif os.name != "nt":
                            os.chmod(entry.path, 0o600)
                    except OSError:
                        pass
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)


def _resolve_virtual_path(
    norm_path_parts: tuple[str, ...],
    symlinks: Mapping[tuple[str, ...], str],
    norm_bundle_name: str,
) -> tuple[str, ...]:
    """Iteratively resolve a normalized virtual path inside ``norm_bundle_name`` following ``symlinks``."""
    queue = list(norm_path_parts)
    resolved: list[str] = []
    hops = 0
    while queue:
        part = queue.pop(0)
        if not part or part == ".":
            continue
        if part == "..":
            if len(resolved) <= 1:
                raise UpdateError("symlink chain escapes .app bundle in macOS archive")
            resolved.pop()
            continue
        resolved.append(_norm_zip_segment(part))
        cur_tuple = tuple(resolved)
        if cur_tuple in symlinks:
            hops += 1
            if hops > MAX_SYMLINK_DEPTH:
                raise UpdateError("symlink loop or excessive depth in macOS archive")
            target_raw = symlinks[cur_tuple]
            if not target_raw or "\x00" in target_raw or target_raw.startswith("/") or "\\" in target_raw:
                raise UpdateError(f"unsafe symlink target in macOS archive: {target_raw!r}")
            resolved.pop()
            target_parts = [seg for seg in target_raw.split("/") if seg != ""]
            queue = target_parts + queue
    if not resolved or resolved[0] != norm_bundle_name:
        raise UpdateError("symlink target escapes .app bundle in macOS archive")
    return tuple(resolved)


def validate_macos_zip_archive(zip_path: Path) -> str:
    """Validate a macOS release ``.zip`` against zip-slip, symlink chains, duplicates, and bombs.

    Returns the top-level ``<AppName>.app`` bundle directory name inside the archive.
    """
    zip_path = Path(zip_path)
    if zip_path.is_symlink() or not zip_path.is_file():
        raise UpdateError(f"macOS archive does not exist or is a symlink: {zip_path}")

    top_bundles: set[str] = set()
    top_bundles_norm: set[str] = set()
    seen_norm: set[tuple[str, ...]] = set()
    entry_norm_parts_list: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    symlinks: dict[tuple[str, ...], str] = {}
    total_uncompressed = 0
    entry_count = 0

    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            for info in archive.infolist():
                entry_count += 1
                if entry_count > MAX_ZIP_ENTRIES:
                    raise UpdateError("macOS update archive contains too many entries")
                name = info.filename
                if not name or "\x00" in name or name.startswith("/") or "\\" in name:
                    raise UpdateError(f"unsafe path in macOS archive: {name!r}")

                mode = info.external_attr >> 16
                file_type = stat.S_IFMT(mode)
                is_trailing_dir = name.endswith("/")
                if file_type not in (0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
                    raise UpdateError(f"disallowed special file type in macOS archive: {name!r}")
                if (mode & 0o7000) != 0:
                    raise UpdateError(f"disallowed setuid/setgid/sticky mode in macOS archive: {name!r}")
                if (file_type == stat.S_IFDIR or (is_trailing_dir and mode != 0)) and (mode & 0o700) != 0o700:
                    raise UpdateError(f"unreadable directory mode in macOS archive: {name!r}")

                if is_trailing_dir and file_type not in (0, stat.S_IFDIR):
                    raise UpdateError(f"non-directory entry has trailing slash in macOS archive: {name!r}")
                raw_path = name[:-1] if is_trailing_dir else name
                if not raw_path:
                    raise UpdateError(f"unsafe path in macOS archive: {name!r}")
                parts = tuple(raw_path.split("/"))
                if not parts or any(part in {"", ".", ".."} for part in parts):
                    raise UpdateError(f"unsafe relative component in macOS archive: {name!r}")
                if not parts[0].endswith(".app"):
                    raise UpdateError(
                        f"unexpected top-level entry {parts[0]!r} in macOS archive (expected .app bundle)"
                    )
                top_bundles.add(parts[0])
                top_bundles_norm.add(_norm_zip_segment(parts[0]))
                if len(top_bundles) > 1 or len(top_bundles_norm) > 1:
                    raise UpdateError("macOS update archive must contain exactly one .app bundle")

                norm_parts = _norm_zip_parts(parts)
                if norm_parts in seen_norm:
                    raise UpdateError(f"duplicate or case-colliding path in macOS archive: {name!r}")
                seen_norm.add(norm_parts)

                total_uncompressed += max(0, int(info.file_size))
                if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise UpdateError("macOS update archive exceeds uncompressed size limit")

                if len(parts) == 1 and file_type not in (0, stat.S_IFDIR):
                    raise UpdateError("top-level .app entry in macOS archive must be a directory")

                entry_norm_parts_list.append((parts, norm_parts))
                if stat.S_ISLNK(mode):
                    with archive.open(info, "r") as stream:
                        raw_target = stream.read(MAX_SYMLINK_TARGET_BYTES + 1)
                    if len(raw_target) > MAX_SYMLINK_TARGET_BYTES:
                        raise UpdateError(f"symlink target exceeds maximum length in macOS archive: {name!r}")
                    target_raw = raw_target.decode("utf-8", errors="strict")
                    if not target_raw or "\x00" in target_raw or target_raw.startswith("/") or "\\" in target_raw:
                        raise UpdateError(
                            f"unsafe symlink target in macOS archive: {name!r} -> {target_raw!r}"
                        )
                    symlinks[norm_parts] = target_raw
    except UpdateError:
        raise
    except (
        zipfile.BadZipFile,
        zlib.error,
        UnicodeDecodeError,
        EOFError,
        OSError,
        RuntimeError,
        NotImplementedError,
    ) as exc:
        raise UpdateError(f"corrupt or unreadable macOS update archive: {exc}") from exc

    if len(top_bundles) != 1:
        raise UpdateError("macOS update archive does not contain an .app bundle")
    bundle_name = next(iter(top_bundles))
    norm_bundle_name = _norm_zip_segment(bundle_name)

    # Reject any entry whose parent traverses through a symlink inside the archive
    # (case-insensitive and Unicode NFD/NFC normalized for APFS safety).
    for raw_parts, norm_parts in entry_norm_parts_list:
        for depth in range(1, len(norm_parts)):
            prefix = norm_parts[:depth]
            if prefix in symlinks:
                raise UpdateError(
                    f"macOS archive entry traverses through symlink {'/'.join(raw_parts[:depth])!r}: "
                    f"{'/'.join(raw_parts)!r}"
                )

    # Iteratively resolve every symlink chain to ensure none escape bundle_name.
    for link_norm_parts in symlinks:
        _resolve_virtual_path(link_norm_parts, symlinks, norm_bundle_name)

    return bundle_name


def _validate_extracted_tree(staged_app: Path) -> None:
    """Post-extraction audit: enforce size/entry limits, file types, modes, and symlink confinement."""
    if staged_app.is_symlink() or not staged_app.is_dir():
        raise UpdateError(f"extracted macOS bundle is not a regular directory: {staged_app}")

    def _on_walk_error(exc: OSError) -> None:
        raise UpdateError(f"failed to inspect extracted macOS bundle directory: {exc}") from exc

    entry_count = 0
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(staged_app, followlinks=False, onerror=_on_walk_error):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry_count += 1
            if entry_count > MAX_ZIP_ENTRIES:
                raise UpdateError("extracted macOS bundle exceeds entry limit")
            item = base / name
            try:
                st = item.lstat()
            except OSError as exc:
                raise UpdateError(f"failed to inspect extracted bundle entry {item}: {exc}") from exc
            mode = st.st_mode
            if (mode & 0o6000) != 0:
                raise UpdateError(f"extracted macOS bundle contains setuid/setgid entry: {item}")
            if stat.S_ISLNK(mode):
                try:
                    raw_target = os.readlink(item)
                except OSError as exc:
                    raise UpdateError(f"failed to read extracted symlink {item}: {exc}") from exc
                if raw_target.startswith("/") or "\x00" in raw_target:
                    raise UpdateError(f"extracted symlink has unsafe target: {item} -> {raw_target!r}")
                try:
                    resolved = item.resolve()
                except (RuntimeError, OSError) as exc:
                    raise UpdateError(f"extracted symlink loop or invalid target: {item} -> {raw_target!r}") from exc
                try:
                    resolved.relative_to(staged_app)
                except ValueError as exc:
                    raise UpdateError(
                        f"extracted symlink escapes .app bundle: {item} -> {raw_target!r}"
                    ) from exc
            elif stat.S_ISREG(mode):
                total_bytes += st.st_size
                if total_bytes > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise UpdateError("extracted macOS bundle exceeds uncompressed size limit")
            elif not stat.S_ISDIR(mode):
                raise UpdateError(f"extracted macOS bundle contains special file: {item}")


def validate_staged_macos_app(
    staged_app: Path,
    *,
    expected_version: str,
    expected_bundle_id: str | None = None,
    verify_codesign: bool = True,
    codesign_runner: Callable[[Sequence[str]], None] | None = None,
) -> Path:
    """Validate an extracted macOS ``.app`` bundle's tree, Info.plist, executable, and signature."""
    raw_app = Path(staged_app)
    if raw_app.is_symlink() or not raw_app.is_dir():
        raise UpdateError(f"staged macOS bundle is missing or not a directory: {raw_app}")
    staged_app = raw_app.resolve()
    _validate_extracted_tree(staged_app)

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
    raw_exec = staged_app / "Contents" / "MacOS" / exec_name
    if raw_exec.is_symlink():
        raise UpdateError("staged CFBundleExecutable must not be a symlink")
    executable = raw_exec.resolve()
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
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            except subprocess.TimeoutExpired as exc:
                raise UpdateError("codesign verification timed out for staged app") from exc
            except OSError as exc:
                raise UpdateError(f"failed to run codesign verification: {exc}") from exc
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
    backup_app: Path | None = None,
    relaunch: bool = True,
    wait_seconds: int = 30,
    path_env: str = "/usr/bin:/bin:/usr/sbin:/sbin",
    log_path: Path | None = None,
) -> str:
    """Render an atomic rollback-safe POSIX shell script for macOS ``.app`` replacement."""
    if backup_app is None:
        token = secrets.token_hex(8)
        backup_app = target_app.with_name(
            f".{target_app.stem}.backup.{int(parent_pid)}.{token}{target_app.suffix}"
        )
    polls = max(1, int(wait_seconds) * 2)
    path_line = f"PATH={shlex.quote(path_env)}\nexport PATH\n" if path_env else ""
    log_lines = ""
    if log_path is not None:
        quoted_log = shlex.quote(str(log_path))
        log_lines = (
            f"if [ ! -L {quoted_log} ] && ( : > {quoted_log} ) 2>/dev/null; then\n"
            f"  exec >{quoted_log} 2>&1\n"
            "fi\n"
        )
    relaunch_line = (
        f'open -n {shlex.quote(str(target_app))} >/dev/null 2>&1 || true\n'
        if relaunch
        else ""
    )
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        f"{path_line}"
        f"PARENT_PID={int(parent_pid)}\n"
        f"STAGED={shlex.quote(str(staged_app))}\n"
        f"TARGET={shlex.quote(str(target_app))}\n"
        f"BACKUP={shlex.quote(str(backup_app))}\n"
        f"STAGE_ROOT={shlex.quote(str(stage_root))}\n"
        "cleanup() {\n"
        "  chmod -R u+rwX -- \"$STAGE_ROOT\" 2>/dev/null || true\n"
        "  rm -rf -- \"$STAGE_ROOT\" || true\n"
        "}\n"
        "trap cleanup EXIT\n"
        f"{log_lines}"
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
        "  echo \"Timed out waiting for parent PID $PARENT_PID to exit.\" >&2\n"
        "  exit 1\n"
        "fi\n"
        "\n"
        "if [ ! -d \"$STAGED\" ]; then\n"
        "  echo \"Staged bundle missing: $STAGED\" >&2\n"
        "  exit 1\n"
        "fi\n"
        "if [ -e \"$BACKUP\" ] || [ -L \"$BACKUP\" ]; then\n"
        "  echo \"Backup target already exists: $BACKUP\" >&2\n"
        "  exit 1\n"
        "fi\n"
        "had_target=0\n"
        "if [ -e \"$TARGET\" ] || [ -L \"$TARGET\" ]; then\n"
        "  had_target=1\n"
        "  mv -- \"$TARGET\" \"$BACKUP\"\n"
        "fi\n"
        "if ! mv -- \"$STAGED\" \"$TARGET\"; then\n"
        "  if [ \"$had_target\" -eq 1 ] && ( [ -e \"$BACKUP\" ] || [ -L \"$BACKUP\" ] ); then\n"
        "    rm -rf -- \"$TARGET\" || true\n"
        "    mv -- \"$BACKUP\" \"$TARGET\" || true\n"
        "  fi\n"
        "  echo \"Failed to move staged bundle into place; rolled back.\" >&2\n"
        "  exit 1\n"
        "fi\n"
        "if [ \"$had_target\" -eq 1 ]; then\n"
        "  chmod -R u+rwX -- \"$BACKUP\" 2>/dev/null || true\n"
        "  rm -rf -- \"$BACKUP\" || true\n"
        "fi\n"
        f"{relaunch_line}"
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
    log_path: Path | None = None,
) -> Path:
    """Verify, extract, validate, and prepare a same-filesystem rollback-safe macOS helper.

    Stages inside ``target_app.parent`` so ``mv`` is an atomic same-filesystem ``rename(2)``.
    Returns the path to the generated executable helper script inside the staging directory.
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

    expected_bundle_id: str = DEFAULT_MACOS_BUNDLE_ID
    current_plist = target_app / "Contents" / "Info.plist"
    if current_plist.is_file() and not current_plist.is_symlink():
        try:
            with current_plist.open("rb") as handle:
                current_info = plistlib.load(handle)
            found_id = str(current_info.get("CFBundleIdentifier") or "").strip()
            if found_id:
                expected_bundle_id = found_id
        except Exception:
            pass

    # Stage in target_app.parent so mv "$STAGED" "$TARGET" is guaranteed same-filesystem atomic rename.
    try:
        stage_root = Path(
            tempfile.mkdtemp(
                prefix=f".{PRODUCT_SLUG}-apply-v{download.release.version}-",
                dir=target_app.parent,
            )
        )
    except OSError as exc:
        raise UpdateError(
            f"Cannot create staging directory in {target_app.parent}: {exc}"
        ) from exc
    extract_dir = stage_root / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    try:
        if extractor is not None:
            extractor(download.path, extract_dir)
        else:
            try:
                res = subprocess.run(
                    ("ditto", "-x", "-k", str(download.path), str(extract_dir)),
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
            except subprocess.TimeoutExpired as exc:
                raise UpdateError("timed out extracting macOS update archive") from exc
            except OSError as exc:
                raise UpdateError(f"failed to run macOS archive extractor: {exc}") from exc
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
            log_path=log_path,
        )
        script_path.write_text(script_text, encoding="utf-8")
        script_path.chmod(0o700)
        return script_path
    except Exception:
        _rmtree_force(stage_root)
        raise


@dataclass(frozen=True)
class LaunchInstallResult:
    """Outcome of handing off a verified update package to the OS installer/helper."""

    should_quit: bool
    message: str
    command: tuple[str, ...] = ()


@dataclass(frozen=True)
class PreparedUpdate:
    """Verified, staged update ready to execute immediately after close-guards succeed."""

    download: VerifiedDownload
    command: tuple[str, ...]
    should_quit: bool
    message: str
    spawn_kwargs: Mapping[str, Any]
    cleanup_dir: Path | None = None

    def cleanup(self) -> None:
        if self.cleanup_dir is not None:
            _rmtree_force(self.cleanup_dir)


def prepare_verified_update(
    download: VerifiedDownload,
    *,
    safety: InstallSafetyState,
    sys_platform: str | None = None,
    packaged: bool | None = None,
    executable: Path | None = None,
) -> PreparedUpdate:
    """Re-verify SHA-256, enforce safety gates, and prepare/stage the launch command.

    Does NOT spawn any external process yet so GUI close-guards can confirm unsaved
    work before any installer or bundle-swap timer starts.
    """
    blockers = check_install_safety(safety)
    if blockers:
        raise UnsafeInstallError(" ".join(blockers))

    # Mandatory fail-closed re-verification right before staging/execution.
    verify_file_sha256(download.path, download.sha256)

    plat = (sys.platform if sys_platform is None else sys_platform).lower()
    is_pkg = is_packaged_app() if packaged is None else bool(packaged)

    if plat.startswith("win"):
        if not is_pkg:
            cmd = ("explorer.exe", f"/select,{Path(download.path).resolve()}")
            return PreparedUpdate(
                download=download,
                command=cmd,
                should_quit=False,
                message=(
                    f"Verified installer saved to {download.path}. "
                    "Running from source, so automatic installation was skipped."
                ),
                spawn_kwargs={"close_fds": True},
            )
        install_dir = current_windows_install_dir(executable=executable)
        cmd = tuple(plan_windows_installer_command(download, install_dir=install_dir))
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        return PreparedUpdate(
            download=download,
            command=cmd,
            should_quit=True,
            message=f"Launched {download.asset.name}. Closing {PRODUCT_NAME} to complete the upgrade.",
            spawn_kwargs={"close_fds": True, "creationflags": creationflags},
        )

    if plat == "darwin":
        suffix = download.path.suffix.lower()
        if suffix == ".dmg":
            return PreparedUpdate(
                download=download,
                command=("open", str(download.path)),
                should_quit=False,
                message=(
                    f"Opened verified disk image {download.asset.name}. "
                    "Drag the app into Applications to update."
                ),
                spawn_kwargs={"close_fds": True, "start_new_session": True},
            )
        if suffix == ".zip":
            target_bundle = current_macos_app_bundle(executable=executable) if is_pkg else None
            if target_bundle is None:
                return PreparedUpdate(
                    download=download,
                    command=("open", "-R", str(download.path)),
                    should_quit=False,
                    message=(
                        f"Verified archive saved to {download.path}. "
                        "Running from source, so automatic bundle replacement was skipped."
                    ),
                    spawn_kwargs={"close_fds": True, "start_new_session": True},
                )
            apply_log: Path | None = None
            try:
                log_root = default_staging_root()
                _ensure_private_dir(log_root)
                apply_log = log_root / "last-apply.log"
            except Exception:
                apply_log = None
            script_path = stage_macos_zip_update(
                download,
                target_bundle,
                log_path=apply_log,
            )
            return PreparedUpdate(
                download=download,
                command=("/bin/sh", str(script_path)),
                should_quit=True,
                message=(
                    f"Staged v{download.release.version}. "
                    f"Closing {PRODUCT_NAME} to swap the application bundle."
                ),
                spawn_kwargs={
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                    "close_fds": True,
                    "start_new_session": True,
                },
                cleanup_dir=script_path.parent,
            )
        raise UpdateError(f"unsupported macOS update artifact type: {download.asset.name!r}")

    if plat.startswith("linux") and not is_pkg:
        return PreparedUpdate(
            download=download,
            command=("xdg-open", str(Path(download.path).resolve().parent)),
            should_quit=False,
            message=f"Verified package saved to {download.path}.",
            spawn_kwargs={"close_fds": True, "start_new_session": True},
        )

    raise UpdateError(f"automatic installation is not supported on platform {plat!r}")


def execute_prepared_update(
    prepared: PreparedUpdate,
    *,
    safety: InstallSafetyState,
    popen_fn: Callable[..., Any] | None = None,
) -> LaunchInstallResult:
    """Spawn a previously prepared update after re-checking safety gates and SHA-256."""
    blockers = check_install_safety(safety)
    if blockers:
        prepared.cleanup()
        raise UnsafeInstallError(" ".join(blockers))
    try:
        verify_file_sha256(prepared.download.path, prepared.download.sha256)
        spawn = subprocess.Popen if popen_fn is None else popen_fn
        spawn(list(prepared.command), **dict(prepared.spawn_kwargs))
    except Exception:
        prepared.cleanup()
        raise
    return LaunchInstallResult(
        should_quit=prepared.should_quit,
        message=prepared.message,
        command=prepared.command,
    )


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
    prepared = prepare_verified_update(
        download,
        safety=safety,
        sys_platform=sys_platform,
        packaged=packaged,
        executable=executable,
    )
    return execute_prepared_update(prepared, safety=safety, popen_fn=popen_fn)
