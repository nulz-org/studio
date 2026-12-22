"""SHA-256 manifest parsing, file digest verification, and private staging directories."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import PRODUCT_NAME, PRODUCT_SLUG
from nulz._updater_types import (
    DOWNLOAD_CHUNK_BYTES,
    ChecksumError,
    ReleaseAsset,
    UpdateError,
    _safe_asset_filename,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})[ \t]+\*?(.+?)[ \t]*$")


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
        raw_name = match.group(2).strip().removeprefix("./")
        try:
            filename = _safe_asset_filename(raw_name)
        except UpdateError as exc:
            raise ChecksumError(
                f"unsafe filename on SHA256SUMS line {line_no}: {raw_name!r}"
            ) from exc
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
        raise ChecksumError(
            f"failed reading {target.name} for SHA-256 verification: {exc}"
        ) from exc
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
    home_val = env.get("HOME")
    home = Path(home_val) if home_val is not None and home_val != "" else Path.home()
    if plat == "darwin":
        return home / "Library" / "Caches" / product_name / "Updates"
    if plat.startswith("win"):
        base = env.get("LOCALAPPDATA") or env.get("TEMP")
        root = Path(base) if base is not None and base != "" else home / "AppData" / "Local"
        return root / product_name / "Updates"
    xdg_base = env.get("XDG_CACHE_HOME")
    root = Path(xdg_base) if xdg_base is not None and xdg_base != "" else home / ".cache"
    return root / product_slug / "updates"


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
        with contextlib.suppress(OSError):
            path.chmod(0o700)
