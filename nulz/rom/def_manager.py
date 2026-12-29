"""Toolkit-free Definition Manager for ordered multi-format ROM definition packs.

Manages an ordered priority list of ``.xml``, ``.json``, ``.zip``, and directory
definition sources, resolves cross-file RomRaider ``<rom base="...">`` bases
across configured XML files, and builds a merged ``RomDefinitionPack`` whose
auto-matching order follows the user's priority list.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.rom.def_metadata import (
    DefinitionSourceDisplayInfo,
    PluginRomDefSource,
    resolve_definition_source_display_info,
)

if TYPE_CHECKING:
    from nulz_studio_sdk.rom_overlays import RomImageResolution
from nulz.rom.def_sharded import is_sharded_index_file
from nulz.rom.models import (
    DEFAULT_INDEX_NAME,
    DEFAULT_PACK_NAME,
    SCHEMA_VERSION,
    RomDefinition,
    RomDefinitionPack,
    RomSupersession,
    _normalize_rom_id_token,
    merge_supersessions,
)
from nulz.rom.overlays import materialize_rom_overlay, resolve_rom_image
from nulz.rom.providers import (
    RomDefinitionOverlayRegistry,
    RomFormatRegistry,
    RomImageResolverRegistry,
    default_format_registry,
)
from nulz.rom.romraider_xml import (
    RomRaiderXmlProvider,
    _parse_source_xml_documents,
    _RawRom,
    _register_file_raw_roms,
)

_ParsedXmlDoc = tuple[Path, list[_RawRom], dict[str, dict[str, str]]]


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


def _check_supersession_entry_conflicts(
    sup_entry: RomSupersession,
    merged_supersessions: dict[str, RomSupersession],
    existing_by_src_tok: Mapping[str, tuple[str, RomSupersession]],
    existing_by_dst_tok: Mapping[str, list[str]],
    poisoned_sup_tokens: set[str],
) -> tuple[set[str], list[str]]:
    conflict_reasons: list[str] = []
    conflict_tokens: set[str] = set()
    src_tok = _normalize_rom_id_token(sup_entry.source)
    dst_tok = _normalize_rom_id_token(sup_entry.target)
    if src_tok in poisoned_sup_tokens:
        conflict_tokens.add(src_tok)
        conflict_reasons.append(
            f"conflicting supersession for previously disputed source {sup_entry.source!r}"
        )
    if src_tok in existing_by_src_tok:
        ex_k, ex_v = existing_by_src_tok[src_tok]
        if ex_v != sup_entry:
            conflict_tokens.add(src_tok)
            merged_supersessions.pop(ex_k, None)
            conflict_reasons.append(
                f"conflicting duplicate supersession for source {sup_entry.source!r}: "
                f"{ex_v.source}->{ex_v.target} vs {sup_entry.source}->{sup_entry.target}"
            )
    if dst_tok in existing_by_src_tok:
        ex_k, ex_v = existing_by_src_tok[dst_tok]
        conflict_tokens.update({src_tok, dst_tok})
        merged_supersessions.pop(ex_k, None)
        conflict_reasons.append(
            f"multi-hop supersession chain is not allowed: "
            f"{sup_entry.source} -> {sup_entry.target} -> {ex_v.target}"
        )
    if src_tok in existing_by_dst_tok:
        for ex_k in existing_by_dst_tok[src_tok]:
            ex_v = merged_supersessions.pop(ex_k, None)
            conflict_tokens.update({src_tok, _normalize_rom_id_token(ex_k)})
            if ex_v is not None:
                conflict_reasons.append(
                    f"multi-hop supersession chain is not allowed: "
                    f"{ex_v.source} -> {ex_v.target} -> {sup_entry.target}"
                )
    return conflict_tokens, conflict_reasons


def _merge_source_supersessions(
    merged_supersessions: dict[str, RomSupersession],
    source_supersessions: Mapping[str, RomSupersession],
    poisoned_sup_tokens: set[str],
) -> dict[str, RomSupersession]:
    if not source_supersessions:
        return merged_supersessions
    existing_by_src_tok: dict[str, tuple[str, RomSupersession]] = {
        _normalize_rom_id_token(k): (k, v) for k, v in merged_supersessions.items()
    }
    existing_by_dst_tok: dict[str, list[str]] = {}
    for k, v in merged_supersessions.items():
        existing_by_dst_tok.setdefault(_normalize_rom_id_token(v.target), []).append(k)

    conflict_reasons: list[str] = []
    conflict_tokens: set[str] = set()
    for sup_entry in source_supersessions.values():
        entry_tokens, entry_reasons = _check_supersession_entry_conflicts(
            sup_entry,
            merged_supersessions,
            existing_by_src_tok,
            existing_by_dst_tok,
            poisoned_sup_tokens,
        )
        conflict_tokens.update(entry_tokens)
        conflict_reasons.extend(entry_reasons)
    if conflict_tokens:
        poisoned_sup_tokens.update(conflict_tokens)
        raise ValueError("; ".join(conflict_reasons))
    return merge_supersessions(merged_supersessions, source_supersessions)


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

    def set_enabled(self, index: int, enabled: bool) -> bool:  # noqa: FBT001
        if not (0 <= index < len(self._entries)):
            return False
        cur = self._entries[index]
        self._entries[index] = DefinitionSourceEntry(path=cur.path, enabled=bool(enabled))
        return True

    def _collect_shared_xml_pool(
        self,
    ) -> tuple[
        dict[int, list[_ParsedXmlDoc]],
        dict[int, list[Exception]],
        dict[int, Exception],
    ]:
        """Parse enabled XML sources once for cross-file ROM and scaling resolution."""
        preparsed: dict[int, list[_ParsedXmlDoc]] = {}
        preparsed_errors: dict[int, list[Exception]] = {}
        parse_errors: dict[int, Exception] = {}

        xml_provider = self._registry.get("romraider-xml")
        if not isinstance(xml_provider, RomRaiderXmlProvider):
            return preparsed, preparsed_errors, parse_errors

        for idx, entry in enumerate(self._entries):
            if not entry.enabled:
                continue
            src = Path(entry.path).expanduser()
            if src.is_dir() and (
                (src / DEFAULT_PACK_NAME).is_file()
                or is_sharded_index_file(src / DEFAULT_INDEX_NAME)
            ):
                continue
            if not xml_provider.can_load(src):
                continue
            try:
                docs, errs = _parse_source_xml_documents(src)
                preparsed[idx] = docs
                preparsed_errors[idx] = errs
            except Exception as exc:  # noqa: BLE001
                parse_errors[idx] = exc
        return preparsed, preparsed_errors, parse_errors

    def _build_external_xml_pool(
        self,
        preparsed: Mapping[int, list[_ParsedXmlDoc]],
        *,
        exclude_idx: int,
    ) -> tuple[dict[str, _RawRom], dict[str, dict[str, str]]]:
        """Build cross-source ROM/scaling pools excluding ``exclude_idx``."""
        shared_roms: dict[str, _RawRom] = {}
        shared_scalings: dict[str, dict[str, str]] = {}
        for j in range(len(self._entries) - 1, -1, -1):
            if j == exclude_idx or j not in preparsed:
                continue
            docs = preparsed[j]
            src_j = Path(self._entries[j].path).expanduser()
            multi_src = src_j.is_dir() or src_j.suffix.lower() == ".zip"
            source_claimed_scalings: set[str] = set()
            source_claimed_roms: set[str] = set()
            deferred_refinements: list[_RawRom] = []
            for _sub_path, raw_roms, top_bases in docs:
                for sb_k, sb_v in top_bases.items():
                    if sb_k not in source_claimed_scalings:
                        shared_scalings[sb_k] = dict(sb_v)
                        source_claimed_scalings.add(sb_k)
                if multi_src:
                    base_batch: list[_RawRom] = []
                    for raw in raw_roms:
                        rk = raw.xmlid.strip().upper()
                        if raw.base is not None and raw.base.strip().upper() == rk:
                            deferred_refinements.append(raw)
                        else:
                            base_batch.append(raw)
                    _register_file_raw_roms(
                        base_batch,
                        shared_roms,
                        source_claimed_roms,
                        allow_local_override=False,
                    )
                else:
                    _register_file_raw_roms(
                        raw_roms,
                        shared_roms,
                        source_claimed_roms,
                        allow_local_override=True,
                    )
            if deferred_refinements:
                _register_file_raw_roms(
                    deferred_refinements,
                    shared_roms,
                    source_claimed_roms,
                    allow_local_override=False,
                )
        return shared_roms, shared_scalings

    def _load_one_source(
        self,
        idx: int,
        src: Path,
        preparsed_xml: Mapping[int, list[_ParsedXmlDoc]],
        preparsed_xml_errors: Mapping[int, list[Exception]],
        xml_parse_errors: Mapping[int, Exception],
    ) -> tuple[list[RomDefinition], dict[str, RomSupersession], str]:
        matching_providers = [p for p in self._registry.providers() if p.can_load(src)]
        if not matching_providers:
            raise ValueError(f"unsupported definition format: {src.name}")

        single_provider_only = (src.is_file() and src.suffix.lower() != ".zip") or (
            src.is_dir()
            and (
                (src / DEFAULT_PACK_NAME).is_file()
                or is_sharded_index_file(src / DEFAULT_INDEX_NAME)
            )
        )
        if single_provider_only:
            matching_providers = matching_providers[:1]

        source_roms: list[RomDefinition] = []
        source_supersessions: dict[str, RomSupersession] = {}
        fmt_ids: list[str] = []
        for provider in matching_providers:
            if isinstance(provider, RomRaiderXmlProvider):
                if idx in xml_parse_errors:
                    raise xml_parse_errors[idx]
                ext_roms, ext_scalings = self._build_external_xml_pool(
                    preparsed_xml, exclude_idx=idx
                )
                sub_pack = provider.load(
                    src,
                    extra_base_roms=ext_roms,
                    extra_scaling_bases=ext_scalings,
                    preparsed_docs=preparsed_xml.get(idx),
                    preparsed_errors=preparsed_xml_errors.get(idx),
                )
            else:
                sub_pack = provider.load(src)
            if sub_pack.supersessions:
                source_supersessions = merge_supersessions(
                    source_supersessions, sub_pack.supersessions
                )
            source_roms.extend(sub_pack.roms)
            fmt_ids.append(provider.format_id)
        fmt_label = fmt_ids[0] if len(fmt_ids) == 1 else "mixed"
        return source_roms, source_supersessions, fmt_label

    def load_all(
        self,
    ) -> tuple[RomDefinitionPack, tuple[DefinitionSourceStatus, ...]]:
        """Load all enabled sources in priority order and build the merged pack."""
        preparsed_xml, preparsed_xml_errors, xml_parse_errors = self._collect_shared_xml_pool()
        merged_roms: list[RomDefinition] = []
        seen_rom_keys: set[str] = set()
        merged_supersessions: dict[str, RomSupersession] = {}
        poisoned_sup_tokens: set[str] = set()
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
                source_roms, source_supersessions, fmt_label = self._load_one_source(
                    idx, src, preparsed_xml, preparsed_xml_errors, xml_parse_errors
                )
                merged_supersessions = _merge_source_supersessions(
                    merged_supersessions, source_supersessions, poisoned_sup_tokens
                )
                if first_loaded_path is None:
                    first_loaded_path = src
                for rom in source_roms:
                    rkey = rom.rom_id.xmlid.strip().upper()
                    if rkey not in seen_rom_keys:
                        seen_rom_keys.add(rkey)
                        merged_roms.append(rom)
                statuses.append(
                    DefinitionSourceStatus(
                        entry=entry,
                        loaded=True,
                        format_id=fmt_label,
                        rom_count=len(source_roms),
                        rom_ids=tuple(r.rom_id.xmlid for r in source_roms),
                    )
                )
            except Exception as exc:  # noqa: BLE001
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
            supersessions=merged_supersessions,
        )
        self._statuses = tuple(statuses)
        return self._pack, self._statuses

    def match_image(self, data: bytes | bytearray) -> RomDefinition | None:
        """Auto-match ``data`` against all loaded definitions in priority order."""
        return self._pack.match_image(data)

    def resolve_image(
        self,
        data: bytes | bytearray,
        *,
        resolver_registry: RomImageResolverRegistry | None = None,
        overlay_registry: RomDefinitionOverlayRegistry | None = None,
    ) -> tuple[RomDefinition | None, RomDefinition | None, RomImageResolution | None, list[str]]:
        """Resolve ``data`` via loaded pack and registered resolvers/overlays."""
        warnings: list[str] = []
        base_def, resolution = resolve_rom_image(
            bytes(data),
            self._pack,
            resolver_registry=resolver_registry,
            overlay_registry=overlay_registry,
            warnings=warnings,
        )
        effective_def = (
            materialize_rom_overlay(base_def, resolution) if base_def is not None else None
        )
        return base_def, effective_def, resolution, warnings

    def resolve_supersession(
        self,
        source_rom_id: str,
        target_rom_id: str,
        *,
        part_prefixes: Sequence[str] = (),
    ) -> RomSupersession | None:
        """Resolve a declared ``RomSupersession`` from the merged definition pack."""
        return self._pack.find_supersession(
            source_rom_id, target_rom_id, part_prefixes=part_prefixes
        )

    def to_settings_list(self) -> list[dict[str, Any]]:
        return [{"path": entry.path, "enabled": bool(entry.enabled)} for entry in self._entries]

    @classmethod
    def from_settings_list(
        cls,
        raw_items: Sequence[object],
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
                raw_path = item.get("path")
                if not isinstance(raw_path, str):
                    continue
                cleaned = raw_path.strip()
                if cleaned:
                    entries.append(
                        DefinitionSourceEntry(
                            path=cleaned, enabled=item.get("enabled") is not False
                        )
                    )
        return cls(entries, registry=registry)


__all__ = [
    "DefinitionManager",
    "DefinitionSourceDisplayInfo",
    "DefinitionSourceEntry",
    "DefinitionSourceStatus",
    "PluginRomDefSource",
    "resolve_definition_source_display_info",
]
