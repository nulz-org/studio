"""SHA-256 manifest parsing, file digest verification, and private staging directories."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import PRODUCT_NAME, PRODUCT_SLUG
from nulz._github_releases import (
    compute_file_sha256 as _shared_compute_file_sha256,
)
from nulz._github_releases import (
    ensure_private_dir as _shared_ensure_private_dir,
)
from nulz._github_releases import (
    parse_sha256sums as _shared_parse_sha256sums,
)
from nulz._github_releases import (
    resolve_expected_sha256 as _shared_resolve_expected_sha256,
)
from nulz._github_releases import (
    verify_file_sha256 as _shared_verify_file_sha256,
)
from nulz._updater_types import (
    ChecksumError,
    ReleaseAsset,
    UpdateError,
)

if TYPE_CHECKING:
    from collections.abc import Mapping


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse a ``SHA256SUMS(.txt)`` manifest into ``{filename: lowercase_hex_digest}``."""
    return _shared_parse_sha256sums(text, error_cls=ChecksumError)


def resolve_expected_sha256(manifest_text: str, asset: ReleaseAsset) -> str:
    """Resolve and cross-check the expected SHA-256 hex digest for ``asset``."""
    return _shared_resolve_expected_sha256(
        manifest_text,
        asset.name,
        api_digest=asset.api_digest,
        error_cls=ChecksumError,
    )


def compute_file_sha256(path: Path) -> str:
    """Compute the lowercase SHA-256 hex digest of ``path``."""
    return _shared_compute_file_sha256(path)


def verify_file_sha256(path: Path, expected_hex: str) -> str:
    """Verify a regular (non-symlink) file against ``expected_hex`` (fail-closed)."""
    return _shared_verify_file_sha256(path, expected_hex, error_cls=ChecksumError)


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
    _shared_ensure_private_dir(path, error_cls=UpdateError)
