"""Pluggable ROM definition format provider protocol and registry.

Allows the ROM editor and Definition Manager to load both project-native JSON
packs (``rom-defs.json`` / ``*.romdef.json``) and standard RomRaider ECU XML
definitions (``*.xml``), as well as directories and ``.zip`` archives containing
either or both formats.
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import cast

from nulz_studio_sdk.rom import (
    RomBuilderProvider,
    RomBuilderRegistry,
    RomDefinitionOverlayProvider,
    RomDefinitionOverlayRegistry,
    RomFormatProvider,
    RomFormatRegistry,
    RomImageResolver,
    RomImageResolverRegistry,
)

from nulz.rom.def_sharded import (
    is_sharded_index_file,
    is_sharded_index_zip_member,
    load_json_definition_pack,
)
from nulz.rom.models import (
    DEFAULT_INDEX_NAME,
    DEFAULT_PACK_NAME,
    SCHEMA_VERSION,
    RomDefinition,
    RomDefinitionPack,
    RomSupersession,
    merge_supersessions,
)
from nulz.rom.romraider_xml import RomRaiderXmlProvider


def _is_ignored_zip_path(norm: str) -> bool:
    return (
        norm.endswith("/")
        or norm.startswith("__MACOSX/")
        or "/__MACOSX/" in norm
        or Path(norm).name.startswith("._")
    )


def _zip_contains_json_pack(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path, "r") as archive:
            for name in archive.namelist():
                norm = name.replace("\\", "/")
                if _is_ignored_zip_path(norm):
                    continue
                if norm == DEFAULT_PACK_NAME or norm.endswith(
                    (f"/{DEFAULT_PACK_NAME}", ".romdef.json")
                ):
                    return True
                if (
                    norm == DEFAULT_INDEX_NAME or norm.endswith(f"/{DEFAULT_INDEX_NAME}")
                ) and is_sharded_index_zip_member(archive, name):
                    return True
    except (OSError, zipfile.BadZipFile):
        return False
    return False


class NativeJsonProvider:
    """Loads nulz JSON definition packs (``.json``, ``.zip``, directory)."""

    format_id: str = "nulz-json"
    display_name: str = "nulz JSON Definition Pack"
    extensions: tuple[str, ...] = (".json", ".zip")

    def can_load(self, path: Path) -> bool:
        if not path.exists():
            return False
        if path.is_dir():
            return (
                (path / DEFAULT_PACK_NAME).is_file()
                or is_sharded_index_file(path / DEFAULT_INDEX_NAME)
                or any(p.is_file() for p in path.glob("*.romdef.json"))
            )
        if not path.is_file():
            return False
        suffix = path.suffix.lower()
        if suffix == ".json":
            return True
        return suffix == ".zip" and _zip_contains_json_pack(path)

    def load(self, path: Path) -> RomDefinitionPack:
        return load_json_definition_pack(path)


class StudioRomFormatRegistry(RomFormatRegistry):
    """Studio ROM format registry extending ``RomFormatRegistry`` with mixed-pack loading."""

    def load(self, path: Path | str) -> RomDefinitionPack:
        return cast("RomDefinitionPack", super().load(path))

    def load_mixed(self, path: Path | str) -> RomDefinitionPack:
        """Load a directory or ZIP that may contain both JSON and XML definitions."""
        source = Path(path)
        if not source.exists():
            raise FileNotFoundError(f"definition pack not found: {source}")
        if source.is_file() and source.suffix.lower() != ".zip":
            return self.load(source)
        if source.is_dir() and (
            (source / DEFAULT_PACK_NAME).is_file()
            or is_sharded_index_file(source / DEFAULT_INDEX_NAME)
        ):
            return self.load(source)
        merged: list[RomDefinition] = []
        seen_ids: set[str] = set()
        merged_supersessions: dict[str, RomSupersession] = {}
        matched_any = False
        for provider in self._providers:
            if provider.can_load(source):
                matched_any = True
                sub = cast("RomDefinitionPack", provider.load(source))
                if sub.supersessions:
                    merged_supersessions = merge_supersessions(
                        merged_supersessions, sub.supersessions
                    )
                for rom in sub.roms:
                    key = rom.rom_id.xmlid.strip().upper()
                    if key not in seen_ids:
                        seen_ids.add(key)
                        merged.append(rom)
        if not matched_any:
            raise ValueError(f"no registered ROM definition provider can load {source.name!r}")
        return RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=source,
            roms=tuple(merged),
            supersessions=merged_supersessions,
        )


_DEFAULT_REGISTRY = StudioRomFormatRegistry((NativeJsonProvider(), RomRaiderXmlProvider()))


def default_format_registry() -> StudioRomFormatRegistry:
    """Return the singleton registry with native JSON and RomRaider XML providers."""
    return _DEFAULT_REGISTRY


__all__ = [
    "NativeJsonProvider",
    "RomBuilderProvider",
    "RomBuilderRegistry",
    "RomDefinitionOverlayProvider",
    "RomDefinitionOverlayRegistry",
    "RomFormatProvider",
    "RomFormatRegistry",
    "RomImageResolver",
    "RomImageResolverRegistry",
    "StudioRomFormatRegistry",
    "default_format_registry",
]
