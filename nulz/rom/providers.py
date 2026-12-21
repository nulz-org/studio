"""Pluggable ROM definition format provider protocol and registry.

Allows the ROM editor and Definition Manager to load both project-native JSON
packs (``rom-defs.json`` / ``*.romdef.json``) and standard RomRaider ECU XML
definitions (``*.xml``), as well as directories and ``.zip`` archives containing
either or both formats.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable
import zipfile

from nulz.rom.defs import (
    DEFAULT_INDEX_NAME,
    DEFAULT_PACK_NAME,
    SCHEMA_VERSION,
    RomDefinition,
    RomDefinitionPack,
    RomSupersession,
    is_sharded_index_file,
    is_sharded_index_zip_member,
    load_json_definition_pack,
    merge_supersessions,
)


@runtime_checkable
class RomFormatProvider(Protocol):
    """Contract implemented by every ROM definition format loader."""

    format_id: str
    display_name: str
    extensions: tuple[str, ...]

    def can_load(self, path: Path) -> bool:
        """Return True if this provider can load ``path``."""
        ...

    def load(self, path: Path) -> RomDefinitionPack:
        """Parse ``path`` into a canonical ``RomDefinitionPack``."""
        ...


class NativeJsonProvider:
    """Loads nulz JSON definition packs (``.json``, ``.zip``, directory)."""

    format_id: str = "nulz-json"
    display_name: str = "nulz JSON Definition Pack"
    extensions: tuple[str, ...] = (".json", ".zip")

    def can_load(self, path: Path) -> bool:
        if not path.exists():
            return False
        if path.is_dir():
            if (path / DEFAULT_PACK_NAME).is_file():
                return True
            if is_sharded_index_file(path / DEFAULT_INDEX_NAME):
                return True
            return any(p.is_file() for p in path.glob("*.romdef.json"))
        if not path.is_file():
            return False
        suffix = path.suffix.lower()
        if suffix == ".json":
            return True
        if suffix == ".zip":
            try:
                with zipfile.ZipFile(path, "r") as archive:
                    for name in archive.namelist():
                        norm = name.replace("\\", "/")
                        if (
                            norm.endswith("/")
                            or norm.startswith("__MACOSX/")
                            or "/__MACOSX/" in norm
                            or Path(norm).name.startswith("._")
                        ):
                            continue
                        if (
                            norm == DEFAULT_PACK_NAME
                            or norm.endswith(f"/{DEFAULT_PACK_NAME}")
                            or norm.endswith(".romdef.json")
                        ):
                            return True
                        if (
                            norm == DEFAULT_INDEX_NAME
                            or norm.endswith(f"/{DEFAULT_INDEX_NAME}")
                        ) and is_sharded_index_zip_member(archive, name):
                            return True
            except (OSError, zipfile.BadZipFile):
                return False
        return False

    def load(self, path: Path) -> RomDefinitionPack:
        return load_json_definition_pack(path)


class RomFormatRegistry:
    """Ordered registry of ``RomFormatProvider`` implementations."""

    def __init__(self, providers: tuple[RomFormatProvider, ...] = ()) -> None:
        self._providers: list[RomFormatProvider] = list(providers)

    def register(
        self, provider: RomFormatProvider, *, replace: bool = True
    ) -> None:
        for idx, existing in enumerate(self._providers):
            if existing.format_id == provider.format_id:
                if not replace:
                    raise ValueError(
                        f"ROM format provider {provider.format_id!r} already registered"
                    )
                self._providers[idx] = provider
                return
        self._providers.append(provider)

    def unregister(self, format_id: str) -> None:
        self._providers = [p for p in self._providers if p.format_id != format_id]

    def providers(self) -> tuple[RomFormatProvider, ...]:
        return tuple(self._providers)

    def get(self, format_id: str) -> RomFormatProvider | None:
        for provider in self._providers:
            if provider.format_id == format_id:
                return provider
        return None

    def provider_for(self, path: Path) -> RomFormatProvider | None:
        for provider in self._providers:
            if provider.can_load(path):
                return provider
        return None

    def detect_format(self, path: Path) -> str:
        provider = self.provider_for(path)
        return provider.format_id if provider is not None else ""

    def load(self, path: Path | str) -> RomDefinitionPack:
        source = Path(path)
        if not source.exists():
            raise FileNotFoundError(f"definition pack not found: {source}")
        provider = self.provider_for(source)
        if provider is None:
            raise ValueError(
                f"no registered ROM definition provider can load {source.name!r}"
            )
        return provider.load(source)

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
                sub = provider.load(source)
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
            raise ValueError(
                f"no registered ROM definition provider can load {source.name!r}"
            )
        return RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=source,
            roms=tuple(merged),
            supersessions=merged_supersessions,
        )


_DEFAULT_REGISTRY: RomFormatRegistry | None = None


def default_format_registry() -> RomFormatRegistry:
    """Return the singleton registry with native JSON and RomRaider XML providers."""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        from nulz.rom.romraider_xml import RomRaiderXmlProvider

        _DEFAULT_REGISTRY = RomFormatRegistry(
            (NativeJsonProvider(), RomRaiderXmlProvider())
        )
    return _DEFAULT_REGISTRY
