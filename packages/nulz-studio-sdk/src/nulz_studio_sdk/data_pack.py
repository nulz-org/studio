"""Extensible plugin data/pack.toml manifest loader and fail-closed [pack.assets] validator."""

from __future__ import annotations

import json
import stat
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

_MAX_MANIFEST_BYTES = 256 * 1024
_MAX_ASSET_READ_BYTES = 32 * 1024 * 1024
_PACK_TOML_REL = "data/pack.toml"
_EMPTY_ASSETS: Mapping[str, DataPackAsset] = MappingProxyType({})
_EMPTY_EXTRA: Mapping[str, Any] = MappingProxyType({})


def _is_ignored_zip_metadata(name: str) -> bool:
    norm = name.replace("\\", "/")
    parts = [seg for seg in norm.split("/") if seg]
    return bool(parts) and (parts[0] == "__MACOSX" or parts[-1].startswith("._"))


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    return stat.S_ISLNK(mode)


def _is_zip_dir(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    return info.is_dir() or stat.S_ISDIR(mode)


def _canonical_zip_member(raw_name: str) -> str:
    cleaned = raw_name.replace("\\", "/").strip("/")
    parts = [seg for seg in cleaned.split("/") if seg and seg != "."]
    return "/".join(parts)


def normalize_pack_rel_path(raw: str) -> str:
    """Validate and normalize a relative path declared inside ``data/pack.toml``."""
    if not isinstance(raw, str):
        raise ValueError(f"pack relative path must be a string, got {type(raw).__name__}")
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned:
        raise ValueError("pack relative path must be non-empty and contain no NUL bytes")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise ValueError(f"pack relative path must be relative, got {raw!r}")
    parts = [seg for seg in cleaned.split("/") if seg and seg != "."]
    if not parts or any(seg == ".." for seg in parts):
        raise ValueError(f"pack relative path escapes pack root: {raw!r}")
    return "/".join(parts)


def _read_bounded_file(path: Path, *, max_bytes: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"data-pack asset is not a regular file: {path}")
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"data-pack asset exceeds {max_bytes} byte limit: {path.name}")
    with path.open("rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"data-pack asset exceeds {max_bytes} byte limit: {path.name}")
    return data


def _read_bounded_zip_info(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_bytes: int,
) -> bytes:
    if _is_zip_symlink(info):
        raise ValueError(f"unsafe symlink entry in plugin zip: {info.filename!r}")
    if _is_zip_dir(info):
        raise ValueError(f"data-pack asset zip member is a directory: {info.filename!r}")
    chunks: list[bytes] = []
    total = 0
    with archive.open(info, "r") as fh:
        while True:
            chunk = fh.read(min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"data-pack zip asset exceeds {max_bytes} byte limit: {info.filename!r}"
                )
            chunks.append(chunk)
    return b"".join(chunks)


def _read_bounded_zip_member(
    archive: zipfile.ZipFile,
    member: str,
    *,
    max_bytes: int,
) -> bytes:
    try:
        info = archive.getinfo(member)
    except KeyError:
        want = _canonical_zip_member(member)
        matched = next(
            (item for item in archive.infolist() if _canonical_zip_member(item.filename) == want),
            None,
        )
        if matched is None:
            raise ValueError(f"data-pack zip member not found: {member!r}") from None
        info = matched
    return _read_bounded_zip_info(archive, info, max_bytes=max_bytes)


@dataclass(frozen=True)
class DataPackAsset:
    """One validated asset entry declared under ``[pack.assets]`` in ``data/pack.toml``."""

    key: str
    rel_path: str
    path: Path | None = None
    zip_archive: Path | None = None
    zip_member: str = ""
    is_dir: bool = False

    def read_bytes(self, *, max_bytes: int = _MAX_ASSET_READ_BYTES) -> bytes:
        """Read the asset's raw bytes with strict size bounds."""
        if self.is_dir:
            raise ValueError(f"data-pack asset {self.key!r} is a directory, not a file")
        if self.path is not None:
            return _read_bounded_file(self.path, max_bytes=max_bytes)
        if self.zip_archive is not None and self.zip_member:
            with zipfile.ZipFile(self.zip_archive, "r") as archive:
                return _read_bounded_zip_member(archive, self.zip_member, max_bytes=max_bytes)
        raise ValueError(f"data-pack asset {self.key!r} has no readable backing storage")

    def read_text(
        self,
        *,
        encoding: str = "utf-8",
        max_bytes: int = _MAX_ASSET_READ_BYTES,
    ) -> str:
        """Read and decode the asset as text."""
        return self.read_bytes(max_bytes=max_bytes).decode(encoding)

    def read_json(self, *, max_bytes: int = _MAX_ASSET_READ_BYTES) -> Any:  # noqa: ANN401
        """Read and parse the asset as JSON."""
        return json.loads(self.read_text(max_bytes=max_bytes))


@dataclass(frozen=True)
class DataPackManifest:
    """Parsed and validated representation of a plugin's ``data/pack.toml`` manifest."""

    pack_id: str
    name: str = ""
    version: str = ""
    schema_version: str = "1.0"
    rom_defs: str = ""
    rom_defs_name: str = ""
    rom_defs_path: Path | None = None
    rom_defs_zip_member: str = ""
    assets: Mapping[str, DataPackAsset] = field(default_factory=lambda: _EMPTY_ASSETS)
    extra: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_EXTRA)
    source_path: Path | None = None
    is_zip: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.assets, MappingProxyType):
            object.__setattr__(self, "assets", MappingProxyType(dict(self.assets)))
        if not isinstance(self.extra, MappingProxyType):
            object.__setattr__(self, "extra", MappingProxyType(dict(self.extra)))

    def asset(self, key: str) -> DataPackAsset | None:
        return self.assets.get(key.strip())

    def has_asset(self, key: str) -> bool:
        return key.strip() in self.assets

    def asset_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self.assets))

    def read_asset_bytes(
        self,
        key: str,
        *,
        max_bytes: int = _MAX_ASSET_READ_BYTES,
    ) -> bytes:
        entry = self.asset(key)
        if entry is None:
            raise KeyError(f"data-pack {self.pack_id!r} has no asset {key!r}")
        return entry.read_bytes(max_bytes=max_bytes)

    def read_asset_json(
        self,
        key: str,
        *,
        max_bytes: int = _MAX_ASSET_READ_BYTES,
    ) -> Any:  # noqa: ANN401
        entry = self.asset(key)
        if entry is None:
            raise KeyError(f"data-pack {self.pack_id!r} has no asset {key!r}")
        return entry.read_json(max_bytes=max_bytes)


def _resolve_dir_target(root_resolved: Path, base_dir: Path, raw_rel: str) -> Path:
    norm = normalize_pack_rel_path(raw_rel)
    cur = base_dir
    for seg in norm.split("/"):
        cur = cur / seg
        if cur.is_symlink():
            raise ValueError(f"unsafe symlink in data-pack asset path: {raw_rel!r}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f"data-pack path escapes plugin root: {raw_rel!r}")
    if not resolved.exists():
        raise ValueError(f"data-pack target does not exist: {raw_rel!r}")
    return resolved


def _extract_assets_table(raw_doc: dict[str, Any], pack_tbl: dict[str, Any]) -> dict[str, str]:
    raw_assets = pack_tbl.get("assets")
    if raw_assets is None:
        return {}
    if not isinstance(raw_assets, dict):
        raise ValueError("[pack.assets] must be a TOML table mapping asset keys to relative paths")
    parsed: dict[str, str] = {}
    for raw_key, raw_val in raw_assets.items():
        key = str(raw_key).strip()
        if not key:
            raise ValueError("[pack.assets] keys must be non-empty strings")
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise ValueError(f"[pack.assets].{key} must be a non-empty relative path string")
        parsed[key] = normalize_pack_rel_path(raw_val)
    del raw_doc
    return parsed


def _parse_pack_table(raw_doc: dict[str, Any]) -> dict[str, Any]:
    pack_tbl = raw_doc.get("pack")
    if pack_tbl is None:
        return raw_doc
    if not isinstance(pack_tbl, dict):
        raise ValueError("data/pack.toml [pack] must be a TOML table")
    return pack_tbl


def _load_dir_pack(plugin_dir: Path, *, strict_assets: bool) -> DataPackManifest | None:
    if plugin_dir.is_symlink():
        raise ValueError(f"unsafe symlink plugin directory: {plugin_dir}")
    root_resolved = plugin_dir.resolve()
    data_dir = root_resolved / "data"
    pack_toml = data_dir / "pack.toml"
    if data_dir.is_symlink():
        raise ValueError("unsafe symlink data/ directory in plugin")
    if not pack_toml.exists():
        return None
    if pack_toml.is_symlink() or not pack_toml.is_file():
        raise ValueError("data/pack.toml must be a regular file without symlinks")

    raw_bytes = _read_bounded_file(pack_toml, max_bytes=_MAX_MANIFEST_BYTES)
    raw_doc = tomllib.loads(raw_bytes.decode("utf-8"))
    pack_tbl = _parse_pack_table(raw_doc)
    raw_assets = _extract_assets_table(raw_doc, pack_tbl)

    rom_defs_raw = str(pack_tbl.get("rom_defs") or "").strip()
    rom_defs_norm = normalize_pack_rel_path(rom_defs_raw) if rom_defs_raw else ""
    rom_defs_path: Path | None = None
    if rom_defs_norm:
        rom_defs_path = _resolve_dir_target(root_resolved, data_dir, rom_defs_norm)

    assets: dict[str, DataPackAsset] = {}
    for key, rel in raw_assets.items():
        try:
            target = _resolve_dir_target(root_resolved, data_dir, rel)
        except ValueError:
            if strict_assets:
                raise
            continue
        assets[key] = DataPackAsset(
            key=key,
            rel_path=rel,
            path=target,
            is_dir=target.is_dir(),
        )

    known_keys = {"id", "name", "version", "schema_version", "rom_defs", "rom_defs_name", "assets"}
    extra = {str(k): v for k, v in pack_tbl.items() if k not in known_keys}
    return DataPackManifest(
        pack_id=str(pack_tbl.get("id") or plugin_dir.name).strip(),
        name=str(pack_tbl.get("name") or "").strip(),
        version=str(pack_tbl.get("version") or "").strip(),
        schema_version=str(pack_tbl.get("schema_version") or "1.0").strip(),
        rom_defs=rom_defs_norm,
        rom_defs_name=str(pack_tbl.get("rom_defs_name") or "").strip(),
        rom_defs_path=rom_defs_path,
        assets=assets,
        extra=extra,
        source_path=root_resolved,
        is_zip=False,
    )


def _index_zip_entries(
    archive: zipfile.ZipFile,
) -> tuple[dict[str, zipfile.ZipInfo], dict[str, zipfile.ZipInfo]]:
    file_index: dict[str, zipfile.ZipInfo] = {}
    all_index: dict[str, zipfile.ZipInfo] = {}
    for info in archive.infolist():
        if _is_ignored_zip_metadata(info.filename):
            continue
        canon = _canonical_zip_member(info.filename)
        if not canon:
            continue
        all_index[canon] = info
        if not _is_zip_dir(info):
            file_index[canon] = info
    return file_index, all_index


def _find_zip_pack_member(
    file_index: Mapping[str, zipfile.ZipInfo],
) -> tuple[str, zipfile.ZipInfo] | None:
    """Return ``(canonical_data_prefix, pack_toml_info)`` when ``data/pack.toml`` exists."""
    if _PACK_TOML_REL in file_index:
        return "data/", file_index[_PACK_TOML_REL]
    matches = [
        (canon, info) for canon, info in file_index.items() if canon.endswith(f"/{_PACK_TOML_REL}")
    ]
    if len(matches) == 1:
        canon, info = matches[0]
        return canon[: -len("pack.toml")], info
    if len(matches) > 1:
        raise ValueError("plugin archive contains multiple data/pack.toml manifests")
    return None


@dataclass(frozen=True)
class _ZipPackContext:
    zip_path: Path
    data_prefix: str
    file_index: Mapping[str, zipfile.ZipInfo]
    all_index: Mapping[str, zipfile.ZipInfo]


def _resolve_zip_asset(ctx: _ZipPackContext, key: str, rel: str) -> DataPackAsset:
    canonical_member = f"{ctx.data_prefix}{rel}"
    info = ctx.file_index.get(canonical_member)
    if info is not None:
        if _is_zip_symlink(info):
            raise ValueError(f"unsafe symlink zip asset {key!r}: {info.filename!r}")
        return DataPackAsset(
            key=key,
            rel_path=rel,
            zip_archive=ctx.zip_path,
            zip_member=info.filename,
            is_dir=False,
        )
    dir_prefix = f"{canonical_member}/"
    dir_info = ctx.all_index.get(canonical_member)
    if (dir_info is not None and _is_zip_dir(dir_info)) or any(
        canon.startswith(dir_prefix) for canon in ctx.all_index
    ):
        raw_dir = dir_info.filename if dir_info is not None else dir_prefix
        return DataPackAsset(
            key=key,
            rel_path=rel,
            zip_archive=ctx.zip_path,
            zip_member=raw_dir,
            is_dir=True,
        )
    raise ValueError(f"data-pack zip asset {key!r} does not exist: {canonical_member!r}")


def _load_zip_pack(zip_path: Path, *, strict_assets: bool) -> DataPackManifest | None:
    from nulz_studio_sdk.host_loader import _validate_zip_members  # noqa: PLC0415

    resolved_zip = zip_path.resolve()
    with zipfile.ZipFile(resolved_zip, "r") as archive:
        _validate_zip_members(archive)
        file_index, all_index = _index_zip_entries(archive)
        located = _find_zip_pack_member(file_index)
        if located is None:
            return None
        data_prefix, pack_info = located
        raw_bytes = _read_bounded_zip_info(archive, pack_info, max_bytes=_MAX_MANIFEST_BYTES)
        raw_doc = tomllib.loads(raw_bytes.decode("utf-8"))
        pack_tbl = _parse_pack_table(raw_doc)
        raw_assets = _extract_assets_table(raw_doc, pack_tbl)

        zctx = _ZipPackContext(
            zip_path=resolved_zip,
            data_prefix=data_prefix,
            file_index=file_index,
            all_index=all_index,
        )

        rom_defs_raw = str(pack_tbl.get("rom_defs") or "").strip()
        rom_defs_norm = normalize_pack_rel_path(rom_defs_raw) if rom_defs_raw else ""
        rom_defs_zip_member = ""
        if rom_defs_norm:
            rom_defs_zip_member = _resolve_zip_asset(zctx, "rom_defs", rom_defs_norm).zip_member

        assets: dict[str, DataPackAsset] = {}
        for key, rel in raw_assets.items():
            try:
                assets[key] = _resolve_zip_asset(zctx, key, rel)
            except ValueError:
                if strict_assets:
                    raise

    known_keys = {"id", "name", "version", "schema_version", "rom_defs", "rom_defs_name", "assets"}
    extra = {str(k): v for k, v in pack_tbl.items() if k not in known_keys}
    return DataPackManifest(
        pack_id=str(pack_tbl.get("id") or resolved_zip.stem).strip(),
        name=str(pack_tbl.get("name") or "").strip(),
        version=str(pack_tbl.get("version") or "").strip(),
        schema_version=str(pack_tbl.get("schema_version") or "1.0").strip(),
        rom_defs=rom_defs_norm,
        rom_defs_name=str(pack_tbl.get("rom_defs_name") or "").strip(),
        rom_defs_zip_member=rom_defs_zip_member,
        assets=assets,
        extra=extra,
        source_path=resolved_zip,
        is_zip=True,
    )


def load_data_pack_manifest(
    source: Path | str,
    *,
    strict_assets: bool = True,
) -> DataPackManifest | None:
    """Load ``data/pack.toml`` from a plugin directory or ``.zip`` archive, or return ``None``."""
    raw = str(source or "").strip()
    if not raw or "\x00" in raw:
        return None
    path = Path(raw)
    if not path.exists():
        return None
    if path.is_dir():
        return _load_dir_pack(path, strict_assets=strict_assets)
    if path.is_file() and path.suffix.lower() == ".zip":
        return _load_zip_pack(path, strict_assets=strict_assets)
    return None


def validate_plugin_data_pack(source: Path | str) -> DataPackManifest | None:
    """Fail-closed validation of ``data/pack.toml`` and every declared ``[pack.assets]`` entry."""
    return load_data_pack_manifest(source, strict_assets=True)


__all__ = [
    "DataPackAsset",
    "DataPackManifest",
    "load_data_pack_manifest",
    "normalize_pack_rel_path",
    "validate_plugin_data_pack",
]
