"""Toolkit-free ROM image resolution, feature detection, and definition overlay contracts."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, Protocol, runtime_checkable

from nulz_studio_sdk.rom_supersession import (
    LiveTuningRomMeta,
    LiveTuningTableMeta,
    _freeze_meta,
)

_logger = logging.getLogger(__name__)

RomLiveTuningMeta = LiveTuningRomMeta

RomMatchKind = Literal["known_stock", "calibration_variant", "patched", "superseded"]
VALID_ROM_MATCH_KINDS: frozenset[str] = frozenset(
    {
        "known_stock",
        "calibration_variant",
        "patched",
        "superseded",
    }
)


def _require_non_empty_str(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _optional_str(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None, got {type(value).__name__}")
    cleaned = value.strip()
    return cleaned or None


def _freeze_overlay_value(value: object) -> Any:  # noqa: ANN401
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_overlay_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_overlay_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_overlay_value(item) for item in value)
    return value


@dataclass(frozen=True)
class RomFeatureInfo:
    """Metadata describing one detected patch or capability feature in a ROM image."""

    id: str
    label: str
    source: str = ""
    details: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", _require_non_empty_str(self.id, "RomFeatureInfo.id"))
        object.__setattr__(
            self, "label", _require_non_empty_str(self.label, "RomFeatureInfo.label")
        )
        if not isinstance(self.source, str):
            raise ValueError(
                f"RomFeatureInfo.source must be a string, got {type(self.source).__name__}"
            )
        object.__setattr__(self, "source", self.source.strip())
        if self.details is not None and not isinstance(self.details, Mapping):
            raise TypeError(
                f"RomFeatureInfo.details must be a Mapping, got {type(self.details).__name__}"
            )
        object.__setattr__(self, "details", _freeze_meta(self.details))


@dataclass(frozen=True)
class OverlayTableSpec:
    """Declarative vendor-agnostic table specification attached by a ``RomDefinitionOverlay``."""

    id: str
    definition: Mapping[str, Any]
    feature_id: str | None = None
    compare_base_table_id: str | None = None

    def __post_init__(self) -> None:
        norm_id = _require_non_empty_str(self.id, "OverlayTableSpec.id")
        if not isinstance(self.definition, Mapping):
            raise TypeError(
                "OverlayTableSpec.definition must be a Mapping, "
                f"got {type(self.definition).__name__}"
            )
        raw_def = dict(self.definition)
        embedded_id = raw_def.get("id")
        if embedded_id is not None:
            norm_emb = _require_non_empty_str(embedded_id, "OverlayTableSpec.definition['id']")
            if norm_emb != norm_id:
                raise ValueError(
                    f"OverlayTableSpec.id ({norm_id!r}) does not match "
                    f"definition['id'] ({norm_emb!r})"
                )
        raw_def["id"] = norm_id

        eff_feature = (
            _optional_str(self.feature_id, "OverlayTableSpec.feature_id")
            if self.feature_id is not None
            else _optional_str(raw_def.get("feature_id"), "OverlayTableSpec.feature_id")
        )
        eff_base = (
            _optional_str(self.compare_base_table_id, "OverlayTableSpec.compare_base_table_id")
            if self.compare_base_table_id is not None
            else _optional_str(
                raw_def.get("compare_base_table_id"),
                "OverlayTableSpec.compare_base_table_id",
            )
        )
        if eff_base is not None and eff_base == norm_id:
            raise ValueError(
                f"OverlayTableSpec {norm_id!r}: compare_base_table_id cannot equal table id"
            )
        if eff_feature is not None:
            raw_def["feature_id"] = eff_feature
        else:
            raw_def.pop("feature_id", None)
        if eff_base is not None:
            raw_def["compare_base_table_id"] = eff_base
        else:
            raw_def.pop("compare_base_table_id", None)

        object.__setattr__(self, "id", norm_id)
        object.__setattr__(self, "feature_id", eff_feature)
        object.__setattr__(self, "compare_base_table_id", eff_base)
        object.__setattr__(self, "definition", _freeze_overlay_value(raw_def))

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any],
        *,
        feature_id: str | None = None,
        compare_base_table_id: str | None = None,
    ) -> OverlayTableSpec:
        """Build an ``OverlayTableSpec`` from a canonical ``.romdef.json`` table mapping."""
        if not isinstance(raw, Mapping):
            raise TypeError(f"table spec must be a Mapping, got {type(raw).__name__}")
        tid = _require_non_empty_str(raw.get("id"), "table['id']")
        return cls(
            id=tid,
            definition=raw,
            feature_id=feature_id,
            compare_base_table_id=compare_base_table_id,
        )

    @property
    def name(self) -> str:
        return str(self.definition.get("name", ""))

    @property
    def category(self) -> str:
        return str(self.definition.get("category", "General"))

    @property
    def type(self) -> str:
        return str(self.definition.get("type", ""))

    @property
    def address(self) -> int | None:
        raw = self.definition.get("address")
        return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) else None


def _normalize_detected_features(raw: object) -> tuple[RomFeatureInfo, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise TypeError("RomDefinitionOverlay.detected_features must be a sequence")
    seen: set[str] = set()
    items: list[RomFeatureInfo] = []
    for item in raw:
        if not isinstance(item, RomFeatureInfo):
            raise TypeError(
                "RomDefinitionOverlay.detected_features entries must be RomFeatureInfo, "
                f"got {type(item).__name__}"
            )
        if item.id in seen:
            raise ValueError(f"duplicate feature id {item.id!r} in RomDefinitionOverlay")
        seen.add(item.id)
        items.append(item)
    return tuple(items)


def _normalize_table_renames(raw: object) -> Mapping[str, str]:
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"RomDefinitionOverlay.table_renames must be a Mapping, got {type(raw).__name__}"
        )
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        norm_k = _require_non_empty_str(k, "RomDefinitionOverlay.table_renames key")
        norm_v = _require_non_empty_str(v, f"RomDefinitionOverlay.table_renames[{norm_k!r}]")
        cleaned[norm_k] = norm_v
    return MappingProxyType(cleaned)


def _normalize_added_tables(raw: object) -> tuple[OverlayTableSpec, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise TypeError("RomDefinitionOverlay.added_tables must be a sequence")
    seen_ids: set[str] = set()
    items: list[OverlayTableSpec] = []
    for entry in raw:
        if isinstance(entry, OverlayTableSpec):
            normalized = entry
        elif isinstance(entry, Mapping):
            normalized = OverlayTableSpec.from_dict(entry)
        else:
            raise TypeError(
                "RomDefinitionOverlay.added_tables entries must be OverlayTableSpec "
                f"or Mapping, got {type(entry).__name__}"
            )
        if normalized.id in seen_ids:
            raise ValueError(f"duplicate added_table id {normalized.id!r} in RomDefinitionOverlay")
        seen_ids.add(normalized.id)
        items.append(normalized)
    return tuple(items)


def _normalize_table_live_tuning(raw: object) -> Mapping[str, LiveTuningTableMeta]:
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"RomDefinitionOverlay.table_live_tuning must be a Mapping, got {type(raw).__name__}"
        )
    cleaned: dict[str, LiveTuningTableMeta] = {}
    for k, v in raw.items():
        norm_k = _require_non_empty_str(k, "RomDefinitionOverlay.table_live_tuning key")
        if not isinstance(v, LiveTuningTableMeta):
            raise TypeError(
                f"RomDefinitionOverlay.table_live_tuning[{norm_k!r}] must be "
                f"LiveTuningTableMeta, got {type(v).__name__}"
            )
        cleaned[norm_k] = v
    return MappingProxyType(cleaned)


def _normalize_axis_live_tuning(raw: object) -> Mapping[tuple[str, str], LiveTuningTableMeta]:
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"RomDefinitionOverlay.axis_live_tuning must be a Mapping, got {type(raw).__name__}"
        )
    cleaned: dict[tuple[str, str], LiveTuningTableMeta] = {}
    for k, v in raw.items():
        if not (isinstance(k, tuple) and len(k) == 2):
            raise ValueError(
                f"RomDefinitionOverlay.axis_live_tuning key must be (table_id, 'x'|'y'), got {k!r}"
            )
        tid = _require_non_empty_str(k[0], "RomDefinitionOverlay.axis_live_tuning table_id")
        axis = str(k[1]).strip().lower()
        if axis not in ("x", "y"):
            raise ValueError(
                f"RomDefinitionOverlay.axis_live_tuning axis must be 'x' or 'y', got {k[1]!r}"
            )
        if not isinstance(v, LiveTuningTableMeta):
            raise TypeError(
                f"RomDefinitionOverlay.axis_live_tuning[{k!r}] must be "
                f"LiveTuningTableMeta, got {type(v).__name__}"
            )
        cleaned[(tid, axis)] = v
    return MappingProxyType(cleaned)


@dataclass(frozen=True)
class RomDefinitionOverlay:
    """Additive overlay applied onto a strictly stock canonical ``RomDefinition``."""

    detected_features: tuple[RomFeatureInfo, ...] = ()
    table_renames: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    added_tables: Sequence[OverlayTableSpec | Mapping[str, Any]] = ()
    live_tuning: LiveTuningRomMeta | None = None
    table_live_tuning: Mapping[str, LiveTuningTableMeta] = field(
        default_factory=lambda: MappingProxyType({})
    )
    axis_live_tuning: Mapping[tuple[str, str], LiveTuningTableMeta] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "detected_features", _normalize_detected_features(self.detected_features)
        )
        object.__setattr__(self, "table_renames", _normalize_table_renames(self.table_renames))
        object.__setattr__(self, "added_tables", _normalize_added_tables(self.added_tables))
        if self.live_tuning is not None and not isinstance(self.live_tuning, LiveTuningRomMeta):
            raise TypeError(
                "RomDefinitionOverlay.live_tuning must be LiveTuningRomMeta or None, "
                f"got {type(self.live_tuning).__name__}"
            )
        object.__setattr__(
            self, "table_live_tuning", _normalize_table_live_tuning(self.table_live_tuning)
        )
        object.__setattr__(
            self, "axis_live_tuning", _normalize_axis_live_tuning(self.axis_live_tuning)
        )

    @property
    def is_empty(self) -> bool:
        return (
            not self.detected_features
            and not self.table_renames
            and not self.added_tables
            and self.live_tuning is None
            and not self.table_live_tuning
            and not self.axis_live_tuning
        )

    def feature_by_id(self, feature_id: str) -> RomFeatureInfo | None:
        for feat in self.detected_features:
            if feat.id == feature_id:
                return feat
        return None


@dataclass(frozen=True)
class RomImageResolution:
    """Resolution outcome linking a binary ROM image to its stock definition and overlay."""

    match_kind: RomMatchKind = "known_stock"
    code_layout_id: str = ""
    checksum_layout_id: str = ""
    base_definition: Any = None
    base_xmlid: str = ""
    overlay: RomDefinitionOverlay | None = None
    warnings: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    resolver_id: str = ""
    overlay_provider_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.match_kind, str) or self.match_kind not in VALID_ROM_MATCH_KINDS:
            raise ValueError(
                f"RomImageResolution.match_kind must be one of "
                f"{sorted(VALID_ROM_MATCH_KINDS)}, got {self.match_kind!r}"
            )
        for attr in (
            "code_layout_id",
            "checksum_layout_id",
            "base_xmlid",
            "resolver_id",
            "overlay_provider_id",
        ):
            val = getattr(self, attr)
            if not isinstance(val, str):
                raise ValueError(
                    f"RomImageResolution.{attr} must be a string, got {type(val).__name__}"
                )
            object.__setattr__(self, attr, val.strip())

        if self.base_definition is not None and self.base_xmlid:
            rom_id = getattr(self.base_definition, "rom_id", None)
            def_xmlid = str(getattr(rom_id, "xmlid", "") or "").strip()
            if def_xmlid and def_xmlid.upper() != self.base_xmlid.upper():
                raise ValueError(
                    f"RomImageResolution base_xmlid ({self.base_xmlid!r}) conflicts with "
                    f"base_definition.rom_id.xmlid ({def_xmlid!r})"
                )

        if self.overlay is not None and not isinstance(self.overlay, RomDefinitionOverlay):
            raise TypeError(
                "RomImageResolution.overlay must be RomDefinitionOverlay or None, "
                f"got {type(self.overlay).__name__}"
            )
        if isinstance(self.warnings, (str, bytes)) or not isinstance(self.warnings, Sequence):
            raise TypeError("RomImageResolution.warnings must be a sequence of strings")
        object.__setattr__(
            self,
            "warnings",
            tuple(str(w).strip() for w in self.warnings if str(w).strip()),
        )
        if self.details is not None and not isinstance(self.details, Mapping):
            raise TypeError(
                f"RomImageResolution.details must be a Mapping, got {type(self.details).__name__}"
            )
        object.__setattr__(self, "details", _freeze_meta(self.details))

    @property
    def resolved_xmlid(self) -> str:
        if self.base_xmlid:
            return self.base_xmlid
        if self.base_definition is not None:
            rom_id = getattr(self.base_definition, "rom_id", None)
            return str(getattr(rom_id, "xmlid", "") or "").strip()
        return ""


@runtime_checkable
class RomImageResolver(Protocol):
    """Plugin contract that identifies a ROM image and produces a ``RomImageResolution``."""

    resolver_id: str
    display_name: str

    def resolve_image(
        self,
        image: bytes,
        /,
        *,
        base_definition: Any = None,  # noqa: ANN401
        pack: Any = None,  # noqa: ANN401
    ) -> RomImageResolution | None: ...


@runtime_checkable
class RomDefinitionOverlayProvider(Protocol):
    """Plugin contract that detects image-specific features and supplies a definition overlay."""

    provider_id: str
    display_name: str

    def resolve_overlay(
        self,
        image: bytes,
        base_definition: Any,  # noqa: ANN401
        /,
    ) -> RomImageResolution | RomDefinitionOverlay | None: ...


class RomImageResolverRegistry:
    """Priority-ordered registry of ``RomImageResolver`` plugins."""

    def __init__(self, resolvers: Sequence[RomImageResolver] = ()) -> None:
        self._resolvers: dict[str, RomImageResolver] = {}
        self._order: list[str] = []
        self._sorted_cache: tuple[RomImageResolver, ...] = ()
        for resolver in resolvers:
            self.register(resolver)

    @staticmethod
    def _build_sorted_cache(
        resolvers: dict[str, RomImageResolver],
        order: list[str],
    ) -> tuple[RomImageResolver, ...]:
        indexed = [
            (int(getattr(resolvers[rid], "priority", 100)), idx, resolvers[rid])
            for idx, rid in enumerate(order)
            if rid in resolvers
        ]
        indexed.sort(key=lambda item: (item[0], item[1]))
        return tuple(item[2] for item in indexed)

    def register(self, resolver: RomImageResolver, *, replace: bool = True) -> None:
        rid = str(getattr(resolver, "resolver_id", "") or "").strip().lower()
        if not rid:
            raise ValueError("RomImageResolver.resolver_id cannot be empty")
        if not callable(getattr(resolver, "resolve_image", None)):
            raise TypeError(f"RomImageResolver {rid!r} must define a callable resolve_image()")
        if rid in self._resolvers and not replace:
            raise ValueError(f"ROM image resolver {rid!r} already registered")
        next_map = dict(self._resolvers)
        next_order = list(self._order)
        if rid not in next_map:
            next_order.append(rid)
        next_map[rid] = resolver
        next_cache = self._build_sorted_cache(next_map, next_order)
        self._resolvers = next_map
        self._order = next_order
        self._sorted_cache = next_cache

    def unregister(self, resolver_id: str) -> None:
        key = str(resolver_id or "").strip().lower()
        if key not in self._resolvers and key not in self._order:
            return
        next_map = dict(self._resolvers)
        next_map.pop(key, None)
        next_order = [rid for rid in self._order if rid != key]
        next_cache = self._build_sorted_cache(next_map, next_order)
        self._resolvers = next_map
        self._order = next_order
        self._sorted_cache = next_cache

    def get(self, resolver_id: str) -> RomImageResolver | None:
        return self._resolvers.get(str(resolver_id or "").strip().lower())

    def providers(self) -> tuple[RomImageResolver, ...]:
        return self._sorted_cache

    def resolve(
        self,
        image: bytes,
        *,
        base_definition: Any = None,  # noqa: ANN401
        pack: Any = None,  # noqa: ANN401
    ) -> RomImageResolution | None:
        """Return the first non-None ``RomImageResolution`` from registered resolvers."""
        for resolver in self._sorted_cache:
            try:
                result = resolver.resolve_image(image, base_definition=base_definition, pack=pack)
            except Exception:
                _logger.debug(
                    "RomImageResolver %r.resolve_image() raised an exception",
                    getattr(resolver, "resolver_id", resolver),
                    exc_info=True,
                )
                continue
            if result is not None:
                if not isinstance(result, RomImageResolution):
                    raise TypeError(
                        f"RomImageResolver {resolver.resolver_id!r} must return "
                        f"RomImageResolution or None, got {type(result).__name__}"
                    )
                return result
        return None


class RomDefinitionOverlayRegistry:
    """Priority-ordered registry of ``RomDefinitionOverlayProvider`` plugins."""

    def __init__(self, providers: Sequence[RomDefinitionOverlayProvider] = ()) -> None:
        self._providers: dict[str, RomDefinitionOverlayProvider] = {}
        self._order: list[str] = []
        self._sorted_cache: tuple[RomDefinitionOverlayProvider, ...] = ()
        for provider in providers:
            self.register(provider)

    @staticmethod
    def _build_sorted_cache(
        providers: dict[str, RomDefinitionOverlayProvider],
        order: list[str],
    ) -> tuple[RomDefinitionOverlayProvider, ...]:
        indexed = [
            (int(getattr(providers[pid], "priority", 100)), idx, providers[pid])
            for idx, pid in enumerate(order)
            if pid in providers
        ]
        indexed.sort(key=lambda item: (item[0], item[1]))
        return tuple(item[2] for item in indexed)

    def register(self, provider: RomDefinitionOverlayProvider, *, replace: bool = True) -> None:
        pid = str(getattr(provider, "provider_id", "") or "").strip().lower()
        if not pid:
            raise ValueError("RomDefinitionOverlayProvider.provider_id cannot be empty")
        if not callable(getattr(provider, "resolve_overlay", None)):
            raise TypeError(
                f"RomDefinitionOverlayProvider {pid!r} must define a callable resolve_overlay()"
            )
        if pid in self._providers and not replace:
            raise ValueError(f"ROM overlay provider {pid!r} already registered")
        next_map = dict(self._providers)
        next_order = list(self._order)
        if pid not in next_map:
            next_order.append(pid)
        next_map[pid] = provider
        next_cache = self._build_sorted_cache(next_map, next_order)
        self._providers = next_map
        self._order = next_order
        self._sorted_cache = next_cache

    def unregister(self, provider_id: str) -> None:
        key = str(provider_id or "").strip().lower()
        if key not in self._providers and key not in self._order:
            return
        next_map = dict(self._providers)
        next_map.pop(key, None)
        next_order = [pid for pid in self._order if pid != key]
        next_cache = self._build_sorted_cache(next_map, next_order)
        self._providers = next_map
        self._order = next_order
        self._sorted_cache = next_cache

    def get(self, provider_id: str) -> RomDefinitionOverlayProvider | None:
        return self._providers.get(str(provider_id or "").strip().lower())

    def providers(self) -> tuple[RomDefinitionOverlayProvider, ...]:
        return self._sorted_cache

    def resolve(
        self,
        image: bytes,
        base_definition: Any,  # noqa: ANN401
    ) -> RomImageResolution | RomDefinitionOverlay | None:
        """Return the first non-None overlay or resolution from registered overlay providers."""
        for provider in self._sorted_cache:
            try:
                result = provider.resolve_overlay(image, base_definition)
            except Exception:
                _logger.debug(
                    "RomDefinitionOverlayProvider %r.resolve_overlay() raised an exception",
                    getattr(provider, "provider_id", provider),
                    exc_info=True,
                )
                continue
            if result is not None:
                if not isinstance(result, (RomImageResolution, RomDefinitionOverlay)):
                    raise TypeError(
                        f"RomDefinitionOverlayProvider {provider.provider_id!r} must return "
                        "RomImageResolution, RomDefinitionOverlay, or None, "
                        f"got {type(result).__name__}"
                    )
                return result
        return None


__all__ = [
    "VALID_ROM_MATCH_KINDS",
    "OverlayTableSpec",
    "RomDefinitionOverlay",
    "RomDefinitionOverlayProvider",
    "RomDefinitionOverlayRegistry",
    "RomFeatureInfo",
    "RomImageResolution",
    "RomImageResolver",
    "RomImageResolverRegistry",
    "RomLiveTuningMeta",
    "RomMatchKind",
]
