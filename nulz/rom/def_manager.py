"""Toolkit-free Definition Manager for ordered multi-format ROM definition packs.

Manages an ordered priority list of ``.xml``, ``.json``, ``.zip``, and directory
definition sources, resolves cross-file RomRaider ``<rom base="...">`` bases
across configured XML files, and builds a merged ``RomDefinitionPack`` whose
auto-matching order follows the user's priority list.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from tools.can_dashboard.rom.defs import (
    DEFAULT_PACK_NAME,
    SCHEMA_VERSION,
    RomDefinition,
    RomDefinitionPack,
)
from tools.can_dashboard.rom.providers import (
    RomFormatRegistry,
    default_format_registry,
)
from tools.can_dashboard.rom.romraider_xml import (
    RomRaiderXmlProvider,
    _RawRom,
    _parse_source_xml_documents,
)


@dataclass(frozen=True)
class DefinitionSourceEntry:
    """One configured ROM definition source in the Definition Manager priority list."""

    path: str
    enabled: bool = True

    @property
    def path_obj(self) -> Path:
        return Path(self.path).expanduser()


@dataclass(frozen=True)
class DefinitionSourceStatus:
    """Load result and diagnostics for one ``DefinitionSourceEntry``."""

    entry: DefinitionSourceEntry
    loaded: bool
    format_id: str
    rom_count: int
    rom_ids: tuple[str, ...]
    error: str = ""


def _norm_path_key(path: Path | str) -> str:
    raw = str(path).strip()
    if not raw:
        return ""
    try:
        return os.path.normcase(str(Path(raw).expanduser().resolve()))
    except OSError:
        return os.path.normcase(raw)


class DefinitionManager:
    """Ordered priority list of XML/JSON/ZIP ROM definition sources with auto-matching."""

    def __init__(
        self,
        entries: Sequence[DefinitionSourceEntry] = (),
        *,
        registry: RomFormatRegistry | None = None,
    ) -> None:
        self._registry = registry or default_format_registry()
        self._entries: list[DefinitionSourceEntry] = []
        self._pack: RomDefinitionPack = RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=None,
            roms=(),
        )
        self._statuses: tuple[DefinitionSourceStatus, ...] = ()
        self.replace_entries(entries)

    def entries(self) -> tuple[DefinitionSourceEntry, ...]:
        return tuple(self._entries)

    @property
    def registry(self) -> RomFormatRegistry:
        return self._registry

    def statuses(self) -> tuple[DefinitionSourceStatus, ...]:
        return self._statuses

    def pack(self) -> RomDefinitionPack:
        return self._pack

    def replace_entries(self, entries: Sequence[DefinitionSourceEntry]) -> None:
        seen: set[str] = set()
        cleaned: list[DefinitionSourceEntry] = []
        for item in entries:
            raw_path = str(item.path).strip()
            if not raw_path:
                continue
            key = _norm_path_key(raw_path)
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(DefinitionSourceEntry(path=raw_path, enabled=bool(item.enabled)))
        self._entries = cleaned

    def add(
        self,
        path: Path | str,
        *,
        enabled: bool = True,
        index: int | None = None,
    ) -> bool:
        raw_path = str(path).strip()
        if not raw_path:
            return False
        key = _norm_path_key(raw_path)
        for existing in self._entries:
            if _norm_path_key(existing.path) == key:
                return False
        entry = DefinitionSourceEntry(path=raw_path, enabled=bool(enabled))
        if index is None or index >= len(self._entries):
            self._entries.append(entry)
        else:
            self._entries.insert(max(0, index), entry)
        return True

    def remove(self, index: int) -> bool:
        if not (0 <= index < len(self._entries)):
            return False
        self._entries.pop(index)
        return True

    def move(self, index: int, delta: int) -> bool:
        if not (0 <= index < len(self._entries)):
            return False
        target = index + delta
        if not (0 <= target < len(self._entries)) or target == index:
            return False
        item = self._entries.pop(index)
        self._entries.insert(target, item)
        return True

    def set_enabled(self, index: int, enabled: bool) -> bool:
        if not (0 <= index < len(self._entries)):
            return False
        cur = self._entries[index]
        self._entries[index] = DefinitionSourceEntry(path=cur.path, enabled=bool(enabled))
        return True

    def _collect_shared_xml_pool(
        self,
    ) -> tuple[
        dict[str, _RawRom],
        dict[str, dict[str, str]],
        dict[int, list[tuple[Path, list[_RawRom], dict[str, dict[str, str]]]]],
        dict[int, Exception],
    ]:
        """Parse enabled XML sources once to collect cross-file ROM and scaling bases."""
        shared_roms: dict[str, _RawRom] = {}
        shared_scalings: dict[str, dict[str, str]] = {}
        preparsed: dict[
            int, list[tuple[Path, list[_RawRom], dict[str, dict[str, str]]]]
        ] = {}
        parse_errors: dict[int, Exception] = {}

        xml_provider = self._registry.get("romraider-xml")
        if not isinstance(xml_provider, RomRaiderXmlProvider):
            return shared_roms, shared_scalings, preparsed, parse_errors

        # Parse in reverse priority so higher-priority entries win on xmlid/scalingbase collisions.
        for idx in range(len(self._entries) - 1, -1, -1):
            entry = self._entries[idx]
            if not entry.enabled:
                continue
            src = Path(entry.path).expanduser()
            if src.is_dir() and (src / DEFAULT_PACK_NAME).is_file():
                continue
            if not xml_provider.can_load(src):
                continue
            try:
                docs, _errs = _parse_source_xml_documents(src)
                preparsed[idx] = docs
                for _sub_path, raw_roms, top_bases in docs:
                    for sb_k, sb_v in top_bases.items():
                        shared_scalings[sb_k] = dict(sb_v)
                    for raw in raw_roms:
                        shared_roms[raw.xmlid.strip().upper()] = raw
            except Exception as exc:
                parse_errors[idx] = exc
        return shared_roms, shared_scalings, preparsed, parse_errors

    def load_all(
        self,
    ) -> tuple[RomDefinitionPack, tuple[DefinitionSourceStatus, ...]]:
        """Load all enabled sources in priority order and build the merged pack."""
        shared_xml_bases, shared_scaling_bases, preparsed_xml, xml_parse_errors = (
            self._collect_shared_xml_pool()
        )
        merged_roms: list[RomDefinition] = []
        seen_rom_keys: set[str] = set()
        statuses: list[DefinitionSourceStatus] = []
        first_loaded_path: Path | None = None

        for idx, entry in enumerate(self._entries):
            src = Path(entry.path).expanduser()
            if not entry.enabled:
                fmt = self._registry.detect_format(src) if src.exists() else ""
                statuses.append(
                    DefinitionSourceStatus(
                        entry=entry,
                        loaded=False,
                        format_id=fmt,
                        rom_count=0,
                        rom_ids=(),
                        error="disabled",
                    )
                )
                continue
            if not src.exists():
                statuses.append(
                    DefinitionSourceStatus(
                        entry=entry,
                        loaded=False,
                        format_id="",
                        rom_count=0,
                        rom_ids=(),
                        error="file not found",
                    )
                )
                continue

            try:
                matching_providers = [
                    p for p in self._registry.providers() if p.can_load(src)
                ]
                if not matching_providers:
                    raise ValueError(f"unsupported definition format: {src.name}")

                source_roms: list[RomDefinition] = []
                fmt_ids: list[str] = []
                if src.is_file() and src.suffix.lower() != ".zip":
                    matching_providers = matching_providers[:1]
                elif src.is_dir() and (src / DEFAULT_PACK_NAME).is_file():
                    matching_providers = matching_providers[:1]
                for provider in matching_providers:
                    if isinstance(provider, RomRaiderXmlProvider):
                        if idx in xml_parse_errors:
                            raise xml_parse_errors[idx]
                        sub_pack = provider.load(
                            src,
                            extra_base_roms=shared_xml_bases,
                            extra_scaling_bases=shared_scaling_bases,
                            preparsed_docs=preparsed_xml.get(idx),
                        )
                    else:
                        sub_pack = provider.load(src)
                    source_roms.extend(sub_pack.roms)
                    fmt_ids.append(provider.format_id)

                if first_loaded_path is None:
                    first_loaded_path = src
                for rom in source_roms:
                    rkey = rom.rom_id.xmlid.strip().upper()
                    if rkey not in seen_rom_keys:
                        seen_rom_keys.add(rkey)
                        merged_roms.append(rom)
                fmt_label = fmt_ids[0] if len(fmt_ids) == 1 else "mixed"
                statuses.append(
                    DefinitionSourceStatus(
                        entry=entry,
                        loaded=True,
                        format_id=fmt_label,
                        rom_count=len(source_roms),
                        rom_ids=tuple(r.rom_id.xmlid for r in source_roms),
                    )
                )
            except Exception as exc:
                statuses.append(
                    DefinitionSourceStatus(
                        entry=entry,
                        loaded=False,
                        format_id=self._registry.detect_format(src),
                        rom_count=0,
                        rom_ids=(),
                        error=str(exc),
                    )
                )

        self._pack = RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=first_loaded_path,
            roms=tuple(merged_roms),
        )
        self._statuses = tuple(statuses)
        return self._pack, self._statuses

    def match_image(self, data: bytes | bytearray) -> RomDefinition | None:
        """Auto-match ``data`` against all loaded definitions in priority order."""
        return self._pack.match_image(data)

    def to_settings_list(self) -> list[dict[str, Any]]:
        return [
            {"path": entry.path, "enabled": bool(entry.enabled)}
            for entry in self._entries
        ]

    @classmethod
    def from_settings_list(
        cls,
        raw_items: Sequence[Mapping[str, Any] | str],
        *,
        registry: RomFormatRegistry | None = None,
    ) -> DefinitionManager:
        entries: list[DefinitionSourceEntry] = []
        for item in raw_items:
            if isinstance(item, str):
                cleaned = item.strip()
                if cleaned:
                    entries.append(DefinitionSourceEntry(path=cleaned, enabled=True))
            elif isinstance(item, Mapping):
                cleaned = str(item.get("path", "")).strip()
                if cleaned:
                    entries.append(
                        DefinitionSourceEntry(
                            path=cleaned, enabled=item.get("enabled") is not False
                        )
                    )
        return cls(entries, registry=registry)
