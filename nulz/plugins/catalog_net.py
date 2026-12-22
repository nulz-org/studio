"""HTTPS transport, allowlist validation, SemVer 2.0.0, and SHA-256 helpers for plugin catalog."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import logging
import re
import ssl
import urllib.parse
import urllib.request
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from http.client import HTTPMessage

_logger = logging.getLogger(__name__)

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
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})[ \t]+\*?(.+?)[ \t]*$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")

UpdateStatus = Literal["up_to_date", "update_available", "error"]


class PluginCatalogError(RuntimeError):
    """Raised on plugin catalog validation, download, checksum, or install failure."""


def _compare_prerelease_ident(left: str, right: str) -> int:
    left_num = left.isdigit()
    right_num = right.isdigit()
    if left_num and right_num:
        li, ri = int(left), int(right)
        return -1 if li < ri else (1 if li > ri else 0)
    if left_num != right_num:
        return -1 if left_num else 1
    return -1 if left < right else (1 if left > right else 0)


def _compare_semver(left: SemVer, right: SemVer) -> int:
    l_core = (left.major, left.minor, left.patch)
    r_core = (right.major, right.minor, right.patch)
    if l_core != r_core:
        return -1 if l_core < r_core else 1
    if left.prerelease == right.prerelease:
        return 0
    if not left.prerelease or not right.prerelease:
        return 1 if not left.prerelease else -1
    for l_id, r_id in zip(left.prerelease, right.prerelease, strict=False):
        cmp_val = _compare_prerelease_ident(l_id, r_id)
        if cmp_val != 0:
            return cmp_val
    return -1 if len(left.prerelease) < len(right.prerelease) else 1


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

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return _compare_semver(self, other) == 0

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return _compare_semver(self, other) < 0

    def __le__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return _compare_semver(self, other) <= 0

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return _compare_semver(self, other) > 0

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return _compare_semver(self, other) >= 0

    def __hash__(self) -> int:
        return hash((self.major, self.minor, self.patch, self.prerelease))


def parse_semver(raw: str) -> SemVer:
    """Parse a SemVer 2.0.0 version string (with optional leading ``v``)."""
    if not isinstance(raw, str):
        raise ValueError(f"version must be a string, got {type(raw).__name__}")
    cleaned = raw.strip()
    match = _SEMVER_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError(f"invalid SemVer version: {raw!r}")
    g4 = match.group(4)
    pre_raw = g4 if isinstance(g4, str) else ""
    pre_parts: tuple[str, ...] = ()
    if pre_raw:
        parts = tuple(pre_raw.split("."))
        for ident in parts:
            if ident.isdigit() and len(ident) > 1 and ident.startswith("0"):
                raise ValueError(
                    f"invalid SemVer prerelease numeric identifier with leading zero: {raw!r}"
                )
        pre_parts = parts
    g5 = match.group(5)
    build_str = g5 if isinstance(g5, str) else ""
    return SemVer(
        major=int(match.group(1)),
        minor=int(match.group(2)),
        patch=int(match.group(3)),
        prerelease=pre_parts,
        build=build_str,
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
    except Exception:  # noqa: BLE001
        ca_count = 0
    if ca_count == 0:
        for candidate in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if Path(candidate).is_file():
                ctx.load_verify_locations(cafile=candidate)
                break
        else:
            try:
                import certifi  # noqa: PLC0415  # ty: ignore[import-not-found]

                ca_file = certifi.where()
                if ca_file and Path(ca_file).is_file():
                    ctx.load_verify_locations(cafile=ca_file)
            except Exception:
                _logger.debug("Optional certifi CA bundle unavailable", exc_info=True)
    return ctx


class _SafeHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow bounded HTTPS redirects strictly onto allowlisted hosts."""

    max_redirections = MAX_REDIRECTS

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts

    def redirect_request(  # noqa: PLR0913, PLR0917
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        try:
            validated = _validate_https_url(
                resolved,
                allowed_hosts=self._allowed_hosts,
                label="redirect URL",
            )
        except Exception:
            with suppress(Exception):
                fp.close()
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
) -> Any:  # noqa: ANN401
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


def _fetch_bytes(  # noqa: PLR0913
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
    if headers is not None:
        req_headers.update(headers)
    req = urllib.request.Request(validated, headers=req_headers)  # noqa: S310
    resp = _invoke_urlopen(urlopen_fn, req, timeout=timeout, allowed_hosts=allowed_hosts)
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


def _download_to_file(  # noqa: PLR0913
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
    req = urllib.request.Request(  # noqa: S310
        validated,
        headers={
            "User-Agent": "nulz-plugin-catalog/1.0",
            "Accept": "application/octet-stream",
        },
    )
    resp = _invoke_urlopen(urlopen_fn, req, timeout=timeout, allowed_hosts=allowed_hosts)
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
        raw_name = match.group(2).strip().removeprefix("./")
        if not raw_name or "/" in raw_name or "\\" in raw_name or "\x00" in raw_name:
            raise PluginCatalogError(
                f"unsafe filename {raw_name!r} in SHA256SUMS on line {line_no}"
            )
        if raw_name in result and not hmac.compare_digest(result[raw_name], digest):
            raise PluginCatalogError(f"conflicting SHA-256 entries for {raw_name!r} in SHA256SUMS")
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


__all__ = [
    "ALLOWED_API_HOSTS",
    "ALLOWED_DOWNLOAD_HOSTS",
    "CATALOG_SCHEMA_VERSION",
    "CHECKSUM_FILENAMES",
    "DEFAULT_CATALOG_TIMEOUT",
    "DEFAULT_DOWNLOAD_TIMEOUT",
    "DEFAULT_RELEASE_TIMEOUT",
    "DOWNLOAD_CHUNK_BYTES",
    "INSTALL_META_FILENAME",
    "MAX_API_RESPONSE_BYTES",
    "MAX_CHECKSUM_BYTES",
    "MAX_PLUGIN_ARCHIVE_BYTES",
    "MAX_REDIRECTS",
    "PluginCatalogError",
    "SemVer",
    "UpdateStatus",
    "_SafeHttpsRedirectHandler",
    "_build_https_opener",
    "_create_ssl_context",
    "_download_to_file",
    "_fetch_bytes",
    "_invoke_urlopen",
    "_validate_github_repo",
    "_validate_https_url",
    "compute_file_sha256",
    "parse_semver",
    "parse_sha256sums",
    "verify_file_sha256",
]
