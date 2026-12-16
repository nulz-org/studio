"""Decoupled data-pack loader for the Nissan/Infiniti VQ HR workbench plugin.

Keeps repository-generated VQ telemetry schemas, Dynamic Watch RAM catalogs,
and ROM definition packs behind an explicit data-pack contract so the plugin
can consume either bundled repository assets or an external data-pack folder.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import tomllib
from typing import Any, Mapping

VQ_DATA_PACK_SCHEMA_VERSION = "1.0"

_DEFAULT_SCHEMA_REL = Path("patches/can-telemetry-schema.json")
_DEFAULT_WATCH_CATALOG_REL = Path("patches/can-telemetry-watch-catalog.json")
_DEFAULT_ROM_DEFS_REL = Path("defs/vq-rom-defs.json")


@dataclass(frozen=True)
class VqDataPack:
    """Resolved file paths and metadata for one VQ HR telemetry/ROM data pack."""

    pack_id: str
    version: str
    schema_path: Path | None = None
    watch_catalog_path: Path | None = None
    rom_defs_path: Path | None = None
    source_dir: Path | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def has_telemetry_schema(self) -> bool:
        return self.schema_path is not None and self.schema_path.is_file()

    @property
    def has_watch_catalog(self) -> bool:
        return self.watch_catalog_path is not None and self.watch_catalog_path.is_file()

    @property
    def has_rom_defs(self) -> bool:
        return self.rom_defs_path is not None and self.rom_defs_path.is_file()


def _resolve_optional_path(base: Path, raw: Any, *, field_name: str) -> Path | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(
            f"data pack field {field_name!r} must be a string path (got {type(raw).__name__})"
        )
    text = raw.strip()
    if not text:
        return None
    cand = Path(text)
    if not cand.is_absolute():
        cand = (base / cand).resolve()
    return cand


def load_data_pack(path: Path | str) -> VqDataPack:
    """Load a ``VqDataPack`` from a directory or a ``pack.toml`` manifest file."""
    target = Path(path).resolve()
    manifest_file = target if target.is_file() else target / "pack.toml"
    base_dir = manifest_file.parent if target.is_file() else target

    if manifest_file.is_file():
        raw = tomllib.loads(manifest_file.read_text(encoding="utf-8"))
        pack_tbl = raw.get("pack", raw)
        if not isinstance(pack_tbl, dict):
            raise ValueError(f"invalid data pack manifest: {manifest_file}")
        pack_id = str(pack_tbl.get("id") or base_dir.name).strip()
        version = str(pack_tbl.get("version") or "0.0.0").strip()
        schema_path = _resolve_optional_path(
            base_dir, pack_tbl.get("telemetry_schema"), field_name="telemetry_schema"
        )
        watch_path = _resolve_optional_path(
            base_dir, pack_tbl.get("watch_catalog"), field_name="watch_catalog"
        )
        rom_defs_path = _resolve_optional_path(
            base_dir, pack_tbl.get("rom_defs"), field_name="rom_defs"
        )
        return VqDataPack(
            pack_id=pack_id,
            version=version,
            schema_path=schema_path,
            watch_catalog_path=watch_path,
            rom_defs_path=rom_defs_path,
            source_dir=base_dir,
            metadata=dict(pack_tbl),
        )

    if not base_dir.is_dir():
        raise FileNotFoundError(f"VQ data pack path does not exist: {target}")

    def _first_existing(*rels: str) -> Path | None:
        for rel in rels:
            cand = base_dir / rel
            if cand.is_file():
                return cand.resolve()
        return None

    return VqDataPack(
        pack_id=base_dir.name,
        version="local",
        schema_path=_first_existing("can-telemetry-schema.json", str(_DEFAULT_SCHEMA_REL)),
        watch_catalog_path=_first_existing(
            "can-telemetry-watch-catalog.json", str(_DEFAULT_WATCH_CATALOG_REL)
        ),
        rom_defs_path=_first_existing("vq-rom-defs.json", str(_DEFAULT_ROM_DEFS_REL)),
        source_dir=base_dir,
    )


def discover_default_data_pack(repo_root: Path | None = None) -> VqDataPack:
    """Locate bundled or repository-local VQ HR data-pack assets without failing if absent."""
    if repo_root is None:
        # tools/can_dashboard/plugins/vq_hr/data_pack.py -> repo root is parents[4]
        repo_root = Path(__file__).resolve().parents[4]
    root = Path(repo_root).resolve()
    schema = root / _DEFAULT_SCHEMA_REL
    watch = root / _DEFAULT_WATCH_CATALOG_REL
    rom_defs = root / _DEFAULT_ROM_DEFS_REL
    return VqDataPack(
        pack_id="vhrev-vq-hr",
        version=VQ_DATA_PACK_SCHEMA_VERSION,
        schema_path=schema if schema.is_file() else None,
        watch_catalog_path=watch if watch.is_file() else None,
        rom_defs_path=rom_defs if rom_defs.is_file() else None,
        source_dir=root,
    )


__all__ = [
    "VQ_DATA_PACK_SCHEMA_VERSION",
    "VqDataPack",
    "discover_default_data_pack",
    "load_data_pack",
]
