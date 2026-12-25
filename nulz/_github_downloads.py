"""Shared SHA-256 verification and verified artifact download streaming for GitHub Releases."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import http.client
import os
import re
import ssl
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz._github_releases import (
    DEFAULT_TRANSPORT_ERRORS,
    DOWNLOAD_CHUNK_BYTES,
    ReleaseChecksumError,
    ReleaseTransportError,
    TransportErrors,
    _close_quietly,
    _header_get,
    is_allowed_download_host,
    open_https_request,
    parse_api_digest,
)

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})[ \t]+\*?(.+?)[ \t]*$")
_CACHE_SEG_BAD_RE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_asset_filename(
    name: str,
    *,
    error_cls: type[Exception] = ReleaseTransportError,
) -> str:
    cleaned = name.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        raise error_cls(f"unsafe release asset filename: {name!r}")
    if cleaned in {".", ".."} or Path(cleaned).name != cleaned:
        raise error_cls(f"unsafe release asset filename: {name!r}")
    return cleaned


def safe_cache_segment(raw: str) -> str:
    """Build a collision-free, cross-platform filesystem-safe directory segment for a tag."""
    text = str(raw or "").strip() or "untagged"
    prefix = _CACHE_SEG_BAD_RE.sub("_", text).strip("._")[:48] or "tag"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    return f"{prefix}-{digest}"


def parse_sha256sums(
    text: str,
    *,
    error_cls: type[Exception] = ReleaseChecksumError,
) -> dict[str, str]:
    """Parse a ``SHA256SUMS(.txt)`` manifest into ``{filename: lowercase_hex_digest}``.

    Strips optional UTF-8 BOM and rejects path-traversal or conflicting entries (fail-closed).
    """
    if not isinstance(text, str):
        raise error_cls("SHA256SUMS manifest must be text")
    cleaned_text = text.lstrip("\ufeff")
    mapping: dict[str, str] = {}
    for line_no, raw_line in enumerate(cleaned_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.fullmatch(line)
        if match is None:
            raise error_cls(f"malformed SHA256SUMS line {line_no}")
        digest = match.group(1).lower()
        raw_name = match.group(2).strip().removeprefix("./")
        try:
            filename = safe_asset_filename(raw_name)
        except ReleaseTransportError as exc:
            raise error_cls(f"unsafe filename on SHA256SUMS line {line_no}: {raw_name!r}") from exc
        existing = mapping.get(filename)
        if existing is not None and not hmac.compare_digest(existing, digest):
            raise error_cls(f"conflicting SHA-256 entries for {filename!r}")
        mapping[filename] = digest
    if not mapping:
        raise error_cls("SHA256SUMS manifest contains no checksum entries")
    return mapping


def resolve_expected_sha256(
    manifest_text: str,
    asset_name: str,
    *,
    api_digest: str = "",
    error_cls: type[Exception] = ReleaseChecksumError,
) -> str:
    """Resolve and cross-check the expected SHA-256 hex digest for ``asset_name``."""
    entries = parse_sha256sums(manifest_text, error_cls=error_cls)
    expected = entries.get(asset_name)
    if expected is None:
        raise error_cls(f"SHA256SUMS manifest does not contain an entry for {asset_name!r}")
    norm_api = parse_api_digest(api_digest)
    if norm_api:
        api_hex = norm_api.split(":", 1)[1].lower()
        if not hmac.compare_digest(expected, api_hex):
            raise error_cls(
                f"SHA256SUMS digest for {asset_name!r} disagrees with GitHub release asset digest"
            )
    return expected


def compute_file_sha256(path: Path | str) -> str:
    """Compute the lowercase SHA-256 hex digest of ``path``."""
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def verify_file_sha256(
    path: Path | str,
    expected_hex: str,
    *,
    error_cls: type[Exception] = ReleaseChecksumError,
) -> str:
    """Verify a regular (non-symlink) file against ``expected_hex`` (fail-closed)."""
    if not isinstance(expected_hex, str) or not _SHA256_HEX_RE.fullmatch(expected_hex.strip()):
        raise error_cls("invalid expected SHA-256 digest")
    expected = expected_hex.strip().lower()
    target = Path(path)
    if target.is_symlink():
        raise error_cls(f"refusing to verify symlinked update artifact: {target}")
    if not target.is_file():
        raise error_cls(f"file missing for SHA-256 verification: {target}")
    try:
        actual = compute_file_sha256(target)
    except OSError as exc:
        raise error_cls(f"failed reading {target.name} for SHA-256 verification: {exc}") from exc
    if not hmac.compare_digest(actual, expected):
        raise error_cls(
            f"SHA-256 mismatch for {target.name}: expected {expected[:16]}..., got {actual[:16]}..."
        )
    return actual


def ensure_private_dir(
    path: Path,
    *,
    error_cls: type[Exception] = ReleaseTransportError,
) -> None:
    if path.is_symlink():
        raise error_cls(f"refusing to use symlinked staging directory: {path}")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise error_cls(f"failed to create staging directory {path}: {exc}") from exc
    if path.is_symlink() or not path.is_dir():
        raise error_cls(f"invalid staging directory: {path}")
    if os.name != "nt":
        with contextlib.suppress(OSError):
            path.chmod(0o700)


def _resolve_content_length(
    response: object,
    *,
    asset_name: str,
    asset_size: int,
    max_bytes: int,
    error_cls: type[Exception],
) -> tuple[int, int | None]:
    total_bytes = max(0, int(asset_size))
    expected_len: int | None = None
    header_len = _header_get(getattr(response, "headers", None), "Content-Length")
    if header_len.isdigit():
        expected_len = int(header_len)
        total_bytes = expected_len
    if total_bytes > max_bytes:
        raise error_cls(
            f"Release asset {asset_name!r} exceeds maximum allowed size ({max_bytes} bytes)"
        )
    return total_bytes, expected_len


def _read_download_chunk(
    response: Any,  # noqa: ANN401
    *,
    network_error_cls: type[Exception],
) -> bytes:
    try:
        raw = response.read(DOWNLOAD_CHUNK_BYTES)
    except TimeoutError as exc:
        raise network_error_cls("Download timed out") from exc
    except ssl.SSLError as exc:
        raise network_error_cls(f"TLS error during download: {exc}") from exc
    except (http.client.HTTPException, OSError) as exc:
        raise network_error_cls(f"Network error during download: {exc}") from exc
    return bytes(raw) if raw else b""


def stream_response_to_handle(  # noqa: PLR0913
    response: Any,  # noqa: ANN401
    handle: Any,  # noqa: ANN401
    *,
    asset_name: str,
    asset_size: int,
    max_bytes: int,
    on_progress: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
    errors: TransportErrors = DEFAULT_TRANSPORT_ERRORS,
) -> tuple[int, int | None, str]:
    """Stream ``response`` into ``handle`` with bounded size, progress, cancel, and SHA-256."""
    total_bytes, expected_len = _resolve_content_length(
        response,
        asset_name=asset_name,
        asset_size=asset_size,
        max_bytes=max_bytes,
        error_cls=errors.base,
    )
    downloaded = 0
    hasher = hashlib.sha256()
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise errors.cancelled("Download cancelled by operator")
        chunk = _read_download_chunk(response, network_error_cls=errors.network)
        if not chunk:
            break
        downloaded += len(chunk)
        if downloaded > max_bytes:
            raise errors.base(f"Downloaded bytes exceeded maximum allowed size ({max_bytes} bytes)")
        try:
            handle.write(chunk)
        except OSError as exc:
            raise errors.base(f"Failed to write update file to disk: {exc}") from exc
        hasher.update(chunk)
        if on_progress is not None:
            on_progress(downloaded, total_bytes)
    try:
        handle.flush()
    except OSError as exc:
        raise errors.base(f"Failed to flush update file to disk: {exc}") from exc
    return downloaded, expected_len, hasher.hexdigest().lower()


def _prepare_target_file(final_path: Path, *, error_cls: type[Exception]) -> None:
    ensure_private_dir(final_path.parent, error_cls=error_cls)
    if final_path.is_symlink():
        try:
            final_path.unlink()
        except OSError as exc:
            raise error_cls(
                f"refusing to overwrite symlinked artifact {final_path}: {exc}"
            ) from exc
    elif final_path.is_dir():
        raise error_cls(f"cannot write update artifact because a directory exists at {final_path}")


def _try_reuse_verified_artifact(
    final_path: Path,
    *,
    expected_sha256: str,
    on_progress: Callable[[int, int], None] | None,
) -> tuple[int, str] | None:
    if not final_path.is_file() or final_path.is_symlink():
        return None
    try:
        actual = verify_file_sha256(final_path, expected_sha256)
        size = final_path.stat().st_size
        if size > 0:
            if on_progress is not None:
                on_progress(size, size)
            return size, actual
    except (ReleaseChecksumError, OSError):
        pass
    with contextlib.suppress(OSError):
        final_path.unlink()
    return None


def _stream_into_fd(  # noqa: PLR0913
    fd: int,
    url: str,
    *,
    filename: str,
    asset_size: int,
    max_bytes: int,
    timeout: float,
    user_agent: str,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None,
    urlopen_fn: Callable[..., Any] | None,
    on_progress: Callable[[int, int], None] | None,
    cancel_event: threading.Event | None,
    repo: str,
    errors: TransportErrors,
) -> tuple[int, int | None, str]:
    try:
        raw_handle = os.fdopen(fd, "wb")
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise errors.base(f"Failed to open temporary update file: {exc}") from exc

    response, not_modified, _etag = open_https_request(
        url,
        host_allowed=is_allowed_download_host,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/octet-stream",
        },
        timeout=timeout,
        opener_factory=opener_factory,
        urlopen_fn=urlopen_fn,
        cancel_event=cancel_event,
        repo=repo,
        label=filename,
        errors=errors,
    )
    if not_modified or response is None:
        raw_handle.close()
        raise errors.network(f"Unexpected empty HTTP 304 response downloading {filename}")
    try:
        with raw_handle as handle:
            return stream_response_to_handle(
                response,
                handle,
                asset_name=filename,
                asset_size=asset_size,
                max_bytes=max_bytes,
                on_progress=on_progress,
                cancel_event=cancel_event,
                errors=errors,
            )
    except OSError as exc:
        raise errors.base(f"Failed to finalize temporary update file: {exc}") from exc
    finally:
        _close_quietly(response)


def _verify_and_commit_part(  # noqa: PLR0913
    part_path: Path,
    final_path: Path,
    *,
    filename: str,
    download_meta: tuple[int, int | None, str],
    expected_sha256: str,
    errors: TransportErrors,
) -> tuple[int, str]:
    downloaded, expected_len, actual_sha256 = download_meta
    if downloaded == 0:
        raise errors.network(f"Downloaded 0 bytes for {filename}")
    if expected_len is not None and downloaded != expected_len:
        raise errors.network(
            f"Incomplete download for {filename}: received {downloaded} of {expected_len} bytes"
        )
    if not hmac.compare_digest(actual_sha256, expected_sha256.strip().lower()):
        raise errors.checksum(
            f"SHA-256 mismatch for {filename}: "
            f"expected {expected_sha256[:16]}..., got {actual_sha256[:16]}..."
        )
    try:
        part_path.replace(final_path)
    except OSError as exc:
        raise errors.base(f"Failed to place verified update file at {final_path}: {exc}") from exc
    return downloaded, actual_sha256


def download_verified_file(  # noqa: PLR0913
    url: str,
    final_path: Path,
    *,
    asset_name: str,
    asset_size: int,
    expected_sha256: str,
    max_bytes: int,
    timeout: float,
    user_agent: str,
    opener_factory: Callable[[Callable[[str], bool]], Any] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
    repo: str = "",
    errors: TransportErrors = DEFAULT_TRANSPORT_ERRORS,
) -> tuple[int, str]:
    """Download an HTTPS asset into ``final_path``, reusing a verified cache entry if intact."""
    if cancel_event is not None and cancel_event.is_set():
        raise errors.cancelled("Download cancelled by operator")
    filename = safe_asset_filename(asset_name, error_cls=errors.base)
    _prepare_target_file(final_path, error_cls=errors.base)

    reused = _try_reuse_verified_artifact(
        final_path,
        expected_sha256=expected_sha256,
        on_progress=on_progress,
    )
    if reused is not None:
        return reused

    try:
        fd, part_name = tempfile.mkstemp(
            prefix=f".{filename}.",
            suffix=".part",
            dir=final_path.parent,
        )
    except OSError as exc:
        raise errors.base(
            f"Failed to create temporary update file in {final_path.parent}: {exc}"
        ) from exc
    part_path = Path(part_name)
    try:
        download_meta = _stream_into_fd(
            fd,
            url,
            filename=filename,
            asset_size=asset_size,
            max_bytes=max_bytes,
            timeout=timeout,
            user_agent=user_agent,
            opener_factory=opener_factory,
            urlopen_fn=urlopen_fn,
            on_progress=on_progress,
            cancel_event=cancel_event,
            repo=repo,
            errors=errors,
        )
        result = _verify_and_commit_part(
            part_path,
            final_path,
            filename=filename,
            download_meta=download_meta,
            expected_sha256=expected_sha256,
            errors=errors,
        )
    except BaseException:
        with contextlib.suppress(OSError):
            if part_path.exists() or part_path.is_symlink():
                part_path.unlink()
        raise
    else:
        return result


__all__ = [
    "compute_file_sha256",
    "download_verified_file",
    "ensure_private_dir",
    "parse_sha256sums",
    "resolve_expected_sha256",
    "safe_asset_filename",
    "safe_cache_segment",
    "stream_response_to_handle",
    "verify_file_sha256",
]
