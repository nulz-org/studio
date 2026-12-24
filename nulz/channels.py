"""Universal telemetry channel catalog, alert evaluation, and graph coloring.

All canonical keys originate from standard universal telemetry channels,
active diagnostic protocols (OBD-II, UDS, or OEM plugins), external sensors,
plugin CAN/DBC decoders, imported logs, and registered virtual (``fx:``)
parameters. Display labels, units, and short aliases are resolved
deterministically without importing any GUI toolkit.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from nulz_telemetry.codecs import (
    RESERVED_FORMULA_IDENTIFIERS,
    parse_numeric,
    sanitize_alias,
)

from nulz import descriptions
from nulz import units as dashboard_units
from nulz._channels_coloring import (
    ALERT_MODES,
    ALERT_OPS,
    AUTO_TRACE_PALETTE,
    COLOR_MODES,
    COLOR_PRESETS,
    COLOR_TOKEN_SET,
    DEFAULT_ALERT_MODE,
    HEX_COLOR_RE,
    NUMERIC_ALERT_OPS,
    RANGE_ALERT_OPS,
    SIGNIFICANT_UNITS,
    AlertRule,
    ColorAssignment,
    alert_rules_for,
    assign_workspace_colors,
    bank_part,
    eval_alert_rule,
    evaluate_alert_rules,
    format_alert_rule,
    is_channel_alerted,
    is_valid_color_spec,
    normalize_color_spec,
    numeric_alert_thresholds,
    sanitize_alert_mode,
    sanitize_alerts,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

UNIVERSAL_SEMANTIC_PRIORITY: int = 200

EXPLICIT_ALIASES: dict[str, str] = {
    "engine_rpm": "rpm",
    "vehicle_speed_kmh": "vss",
    "throttle_pct": "tps",
    "coolant_temp_c": "ect",
    "intake_air_temp_c": "iat",
    "engine_load_pct": "load",
    "ignition_timing_deg": "ign",
    "afr": "afr",
    "stft_pct": "stft",
    "ltft_pct": "ltft",
    "battery_v": "vbat",
    "manifold_kpa": "map",
    "oil_temp_c": "oil_t",
}


@dataclass(frozen=True)
class ChannelSpec:
    """Descriptor of one selectable telemetry channel."""

    key: str
    label: str
    group: str
    unit: str = ""
    digits: int = 1
    alias: str = ""
    numeric: bool = True
    hexadecimal: bool = False
    description: str = ""
    source: str = "telemetry"
    raw_name: str = ""
    semantics: tuple[str, ...] = ()
    semantic_priority: int = 100
    is_virtual: bool = False
    formula: str = ""
    depends_on: tuple[str, ...] = ()
    base_unit: str = ""
    logparam: str | None = None
    unit_choices: tuple[str, ...] = ()


def universal_channels(
    extra_descriptions: Mapping[str, str] | None = None,
) -> tuple[ChannelSpec, ...]:
    """Return the built-in universal engine/vehicle/performance telemetry channels."""
    core: tuple[tuple[str, str, str, str, int, bool, str, tuple[str, ...]], ...] = (
        ("engine_rpm", "Engine speed", "Engine", "RPM", 0, True, "telemetry", ("engine_speed",)),
        (
            "vehicle_speed_kmh",
            "Vehicle speed",
            "Vehicle",
            "km/h",
            1,
            True,
            "telemetry",
            ("vehicle_speed",),
        ),
        (
            "throttle_pct",
            "Throttle position",
            "Engine",
            "%",
            1,
            True,
            "telemetry",
            ("throttle_pos",),
        ),
        (
            "coolant_temp_c",
            "Coolant temperature",
            "Temperatures",
            "degC",
            1,
            True,
            "telemetry",
            ("coolant_temp",),
        ),
        (
            "intake_air_temp_c",
            "Intake air temperature",
            "Temperatures",
            "degC",
            1,
            True,
            "telemetry",
            ("intake_air_temp",),
        ),
        ("engine_load_pct", "Engine load", "Engine", "%", 1, True, "telemetry", ("engine_load",)),
        (
            "ignition_timing_deg",
            "Ignition timing",
            "Ignition",
            "deg",
            1,
            True,
            "telemetry",
            ("ignition_timing",),
        ),
        ("afr", "Air-fuel ratio", "Fuel & Air", "AFR", 2, True, "telemetry", ("afr_b1",)),
        (
            "stft_pct",
            "Short-term fuel trim",
            "Fuel & Air",
            "%",
            2,
            True,
            "telemetry",
            ("stft_b1",),
        ),
        (
            "ltft_pct",
            "Long-term fuel trim",
            "Fuel & Air",
            "%",
            2,
            True,
            "telemetry",
            ("ltft_b1",),
        ),
        (
            "battery_v",
            "Battery voltage",
            "Supply",
            "V",
            2,
            True,
            "telemetry",
            ("battery_voltage",),
        ),
        (
            "manifold_kpa",
            "Manifold pressure",
            "Fuel & Air",
            "kPa",
            1,
            True,
            "telemetry",
            ("manifold_pressure",),
        ),
        (
            "oil_temp_c",
            "Oil temperature",
            "Temperatures",
            "degC",
            1,
            True,
            "telemetry",
            ("oil_temp",),
        ),
        ("zero_to_100_s", "0-100 km/h", "Performance", "s", 2, True, "observer", ()),
        ("hundred_to_200_s", "100-200 km/h", "Performance", "s", 2, True, "observer", ()),
        ("gps_lat", "GPS latitude", "Context", "deg", 6, True, "gps", ()),
        ("gps_lon", "GPS longitude", "Context", "deg", 6, True, "gps", ()),
        ("gps_status", "GPS source", "Context", "", 0, False, "gps", ()),
    )
    return tuple(
        ChannelSpec(
            key=key,
            label=label,
            group=group,
            unit=unit,
            digits=digits,
            numeric=numeric,
            description=descriptions.describe(key, extra_descriptions),
            source=source,
            raw_name=key,
            semantics=semantics,
            semantic_priority=UNIVERSAL_SEMANTIC_PRIORITY if semantics else 100,
        )
        for key, label, group, unit, digits, numeric, source, semantics in core
    )


def _claim_unique_alias(preferred: str, used_aliases: set[str]) -> str:
    alias = sanitize_alias(preferred)
    if alias in used_aliases:
        n = 2
        while f"{alias}_{n}" in used_aliases:
            n += 1
        alias = f"{alias}_{n}"
    used_aliases.add(alias)
    return alias


def _merge_channel_spec(existing: ChannelSpec, incoming: ChannelSpec) -> ChannelSpec:
    merged_sem_list: list[str] = []
    seen_sem_low: set[str] = set()
    for raw_tag in (*existing.semantics, *incoming.semantics):
        tag = str(raw_tag).strip()
        low = tag.lower()
        if tag and low not in seen_sem_low:
            seen_sem_low.add(low)
            merged_sem_list.append(tag)
    merged_sem = tuple(merged_sem_list)
    if existing.semantics and incoming.semantics:
        merged_prio = min(existing.semantic_priority, incoming.semantic_priority)
    elif incoming.semantics:
        merged_prio = incoming.semantic_priority
    else:
        merged_prio = existing.semantic_priority
    has_new_desc = not existing.description and bool(incoming.description)
    has_new_lp = existing.logparam is None and incoming.logparam is not None
    if (
        merged_sem != existing.semantics
        or merged_prio != existing.semantic_priority
        or has_new_desc
        or has_new_lp
    ):
        return replace(
            existing,
            semantics=merged_sem,
            semantic_priority=merged_prio,
            description=existing.description or incoming.description,
            logparam=existing.logparam if existing.logparam is not None else incoming.logparam,
        )
    return existing


def _build_semantic_index(assigned: list[ChannelSpec]) -> dict[str, tuple[ChannelSpec, ...]]:
    by_semantic: dict[str, list[tuple[int, int, ChannelSpec]]] = {}
    for idx, spec in enumerate(assigned):
        for tag in spec.semantics:
            norm_tag = str(tag).strip().lower()
            if norm_tag:
                by_semantic.setdefault(norm_tag, []).append(
                    (int(spec.semantic_priority), idx, spec)
                )
    return {
        tag: tuple(item[2] for item in sorted(entries, key=lambda e: (e[0], e[1])))
        for tag, entries in by_semantic.items()
    }


class ChannelCatalog:
    """Immutable catalog of universal, protocol, external, plugin, and virtual channels."""

    def __init__(
        self,
        channels: Iterable[ChannelSpec],
        *,
        config_labels: Mapping[int, str] | None = None,
        extra_logparams: Mapping[str, str] | None = None,
        extra_aliases: Mapping[str, str] | None = None,
    ) -> None:
        self._config_labels: dict[int, str] = dict(config_labels or {})
        alias_overrides: dict[str, str] = dict(EXPLICIT_ALIASES)
        if extra_aliases is not None:
            for k, v in extra_aliases.items():
                if k and v:
                    alias_overrides[str(k)] = str(v)

        raw_list = list(channels)
        used_aliases: set[str] = set(RESERVED_FORMULA_IDENTIFIERS)
        assigned: list[ChannelSpec] = []
        by_key: dict[str, ChannelSpec] = {}
        by_alias: dict[str, str] = {}
        by_label: dict[str, str] = {}
        by_logparam: dict[str, str] = {}

        ordered_inputs = [
            *[ch for ch in raw_list if not ch.is_virtual],
            *[ch for ch in raw_list if ch.is_virtual],
        ]
        for item in ordered_inputs:
            if item.key in by_key:
                continue
            preferred = (
                (item.alias or item.key.removeprefix("fx:"))
                if item.is_virtual
                else (item.alias or alias_overrides.get(item.key) or item.key)
            )
            alias = _claim_unique_alias(preferred, used_aliases)
            eff_base = item.base_unit or item.unit
            eff_choices = item.unit_choices or (
                dashboard_units.unit_choices_for(eff_base) if eff_base else ()
            )
            spec = replace(item, alias=alias, base_unit=eff_base, unit_choices=eff_choices)
            by_key[spec.key] = spec
            by_alias[alias.lower()] = spec.key
            by_label.setdefault(spec.label.lower(), spec.key)
            if spec.logparam is not None and spec.logparam.strip():
                by_logparam.setdefault(spec.logparam.strip().lower(), spec.key)
            assigned.append(spec)

        self._ordered: tuple[ChannelSpec, ...] = tuple(assigned)
        self._by_key: dict[str, ChannelSpec] = by_key
        self._by_alias: dict[str, str] = by_alias
        self._by_label: dict[str, str] = by_label
        self._extra_logparams: dict[str, str] = {}
        if extra_logparams is not None:
            for lp, target_key in extra_logparams.items():
                lp_low = str(lp or "").strip().lower()
                tk = str(target_key or "").strip()
                if lp_low and tk in by_key:
                    self._extra_logparams[lp_low] = tk
                    by_logparam[lp_low] = tk
        self._by_logparam: dict[str, str] = by_logparam
        self._by_semantic: dict[str, tuple[ChannelSpec, ...]] = _build_semantic_index(assigned)

    @classmethod
    def default(
        cls,
        *,
        extra_descriptions: Mapping[str, str] | None = None,
        extra_aliases: Mapping[str, str] | None = None,
        extra_logparams: Mapping[str, str] | None = None,
    ) -> ChannelCatalog:
        """Build the default universal telemetry channel catalog."""
        return cls(
            universal_channels(extra_descriptions),
            extra_logparams=extra_logparams,
            extra_aliases=extra_aliases,
        )

    def with_channels(
        self,
        extra_channels: Iterable[ChannelSpec | object],
        *,
        replace_source: str | None = None,
    ) -> ChannelCatalog:
        """Return a new catalog adding (or replacing by source) extra ``ChannelSpec`` entries."""
        base = [
            spec
            for spec in self._ordered
            if not spec.is_virtual and (replace_source is None or spec.source != replace_source)
        ]
        virtuals = [spec for spec in self._ordered if spec.is_virtual]
        base_idx_by_key = {spec.key: i for i, spec in enumerate(base)}
        virtual_keys = {spec.key for spec in virtuals}
        seen = set(base_idx_by_key) | virtual_keys
        added: list[ChannelSpec] = []
        for spec in extra_channels:
            if not isinstance(spec, ChannelSpec):
                continue
            key = spec.key.strip()
            if not key or key in virtual_keys:
                continue
            if key in base_idx_by_key:
                idx = base_idx_by_key[key]
                base[idx] = _merge_channel_spec(base[idx], spec)
                continue
            if key not in seen:
                seen.add(key)
                added.append(spec)
        return ChannelCatalog(
            (*base, *added, *virtuals),
            config_labels=self._config_labels,
            extra_logparams=self._extra_logparams,
        )

    def with_external_channels(self, external_channels: Iterable[Any]) -> ChannelCatalog:
        """Return a new catalog replacing any external sensor channels."""
        base = [spec for spec in self._ordered if not spec.is_virtual and spec.source != "external"]
        virtuals = [spec for spec in self._ordered if spec.is_virtual]
        ext_specs: list[ChannelSpec] = []
        seen: set[str] = {spec.key for spec in base} | {spec.key for spec in virtuals}
        for ch in external_channels:
            key = str(getattr(ch, "key", "")).strip()
            if not key or key in seen:
                continue
            seen.add(key)
            ext_specs.append(
                ChannelSpec(
                    key=key,
                    label=str(getattr(ch, "label", key) or key),
                    group=str(getattr(ch, "group", "External Sensors") or "External Sensors"),
                    unit=str(getattr(ch, "unit", "") or ""),
                    digits=int(getattr(ch, "digits", 2)),
                    numeric=True,
                    description=str(getattr(ch, "description", "") or ""),
                    source="external",
                    raw_name=key,
                )
            )
        return ChannelCatalog(
            (*base, *ext_specs, *virtuals),
            config_labels=self._config_labels,
            extra_logparams=self._extra_logparams,
        )

    def with_protocol_channels(self, protocol_channels: Iterable[Any]) -> ChannelCatalog:
        """Return a new catalog replacing any diagnostic protocol channels."""
        base = [spec for spec in self._ordered if not spec.is_virtual and spec.source != "protocol"]
        virtuals = [spec for spec in self._ordered if spec.is_virtual]
        proto_specs: list[ChannelSpec] = []
        seen: set[str] = {spec.key for spec in base} | {spec.key for spec in virtuals}
        for ch in protocol_channels:
            key = str(getattr(ch, "key", "")).strip()
            if not key or key in seen:
                continue
            seen.add(key)
            base_u = str(getattr(ch, "unit", "") or "")
            extra_u = (
                ch.extra_units() if hasattr(ch, "extra_units") and callable(ch.extra_units) else ()
            )
            logparam = getattr(ch, "logparam", None)
            proto_specs.append(
                ChannelSpec(
                    key=key,
                    label=str(getattr(ch, "label", key) or key),
                    group=str(getattr(ch, "group", "Diagnostics") or "Diagnostics"),
                    unit=base_u,
                    base_unit=base_u,
                    digits=int(getattr(ch, "digits", 2)),
                    numeric=bool(getattr(ch, "numeric", True)),
                    description=str(getattr(ch, "description", "") or ""),
                    source="protocol",
                    raw_name=str(getattr(ch, "param_id", key) or key),
                    logparam=str(logparam).strip() if logparam else None,
                    unit_choices=dashboard_units.unit_choices_for(base_u, extra_u),
                )
            )
        return ChannelCatalog(
            (*base, *proto_specs, *virtuals),
            config_labels=self._config_labels,
            extra_logparams=self._extra_logparams,
        )

    @classmethod
    def from_protocol_parameters(
        cls,
        parameters: Iterable[Any],
        *,
        descriptions: Mapping[str, str] | None = None,
        aliases: Mapping[str, str] | None = None,
    ) -> ChannelCatalog:
        """Build a protocol-agnostic ``ChannelCatalog`` from active protocol parameters."""
        desc_map = dict(descriptions or {})
        alias_map = dict(aliases or {})
        base = cls(()).with_protocol_channels(parameters)
        if not desc_map and not alias_map:
            return base
        updated: list[ChannelSpec] = []
        used_aliases: set[str] = set()
        for spec in base:
            alias = alias_map.get(spec.key) or spec.alias
            if alias in used_aliases:
                alias = spec.alias
            used_aliases.add(alias)
            desc = desc_map.get(spec.key) or spec.description
            updated.append(replace(spec, alias=alias, description=desc))
        return cls(updated)

    def with_logparam_aliases(self, logparam_to_key: Mapping[str, str]) -> ChannelCatalog:
        """Return a new catalog exposing extra logger parameter aliases (e.g. P2 -> coolant)."""
        merged = dict(self._extra_logparams)
        for lp, key in (logparam_to_key or {}).items():
            lp_low = str(lp or "").strip().lower()
            tk = str(key or "").strip()
            if lp_low and tk in self._by_key:
                merged[lp_low] = tk
        return ChannelCatalog(
            self._ordered,
            config_labels=self._config_labels,
            extra_logparams=merged,
        )

    def with_unit_preferences(
        self,
        unit_system: str = dashboard_units.DEFAULT_UNIT_SYSTEM,
        channel_units: Mapping[str, str] | None = None,
    ) -> ChannelCatalog:
        """Return a new catalog with display units projected for Metric/Imperial & overrides."""
        norm_sys = dashboard_units.normalize_unit_system(unit_system)
        overrides = dict(channel_units or {})
        overrides_lower = {k.strip().lower(): v for k, v in overrides.items()}
        updated: list[ChannelSpec] = []
        for spec in self._ordered:
            base_u = spec.base_unit or spec.unit
            if not base_u or not spec.numeric:
                updated.append(spec)
                continue
            override = overrides.get(spec.key)
            if override is None and spec.logparam is not None and spec.logparam:
                override = overrides.get(spec.logparam)
                if override is None:
                    override = overrides_lower.get(spec.logparam.strip().lower())
            disp_u, conv = dashboard_units.resolve_display_unit(
                base_u,
                unit_system=norm_sys,
                override_unit=override,
            )
            new_digits = (
                conv.digits
                if (conv is not None and conv.digits is not None and disp_u != base_u)
                else spec.digits
            )
            updated.append(replace(spec, unit=disp_u, base_unit=base_u, digits=new_digits))
        return ChannelCatalog(
            updated,
            config_labels=self._config_labels,
            extra_logparams=self._extra_logparams,
        )

    def with_virtuals(self, virtual_specs: Iterable[ChannelSpec]) -> ChannelCatalog:
        """Return a new catalog replacing any existing virtual channels."""
        base = [spec for spec in self._ordered if not spec.is_virtual]
        virtuals = [replace(spec, is_virtual=True, group="Virtual (fx)") for spec in virtual_specs]
        return ChannelCatalog(
            (*base, *virtuals),
            config_labels=self._config_labels,
            extra_logparams=self._extra_logparams,
        )

    @property
    def config_labels(self) -> dict[int, str]:
        return dict(self._config_labels)

    def __len__(self) -> int:
        return len(self._ordered)

    def __contains__(self, key: object) -> bool:
        return key in self._by_key

    def __iter__(self) -> Iterator[ChannelSpec]:
        return iter(self._ordered)

    def keys(self) -> tuple[str, ...]:
        return tuple(spec.key for spec in self._ordered)

    def get(self, key: str) -> ChannelSpec | None:
        return self._by_key.get(key)

    def require(self, key: str) -> ChannelSpec:
        spec = self._by_key.get(key)
        if spec is None:
            raise KeyError(f"unknown channel {key!r}")
        return spec

    def alias_for(self, key: str) -> str:
        spec = self._by_key.get(key)
        if spec is not None:
            return spec.alias
        return sanitize_alias(key)

    def label_for(self, key: str) -> str:
        spec = self._by_key.get(key)
        return spec.label if spec is not None else key

    def unit_for(self, key: str) -> str:
        spec = self._by_key.get(key)
        return spec.unit if spec is not None else ""

    def base_unit_for(self, key: str) -> str:
        spec = self._by_key.get(key)
        if spec is None:
            resolved = self._by_logparam.get(str(key or "").strip().lower())
            if resolved is not None:
                spec = self._by_key.get(resolved)
        if spec is None:
            return ""
        return spec.base_unit or spec.unit

    def resolve_logparam(self, logparam: str) -> str | None:
        cleaned = str(logparam or "").strip().lower()
        if not cleaned:
            return None
        return self._by_logparam.get(cleaned)

    def _casefold_key(self, low: str) -> str | None:
        for key in self._by_key:
            if key.lower() == low:
                return key
        return None

    def resolve_key(self, token: str, *, prefer_exact: bool = False) -> str | None:
        """Resolve a canonical key, logparam ID, short alias, or display label to a channel key."""
        cleaned = token.strip()
        if not cleaned:
            return None
        if cleaned in self._by_key:
            return cleaned
        low = cleaned.lower()
        if low in self._by_logparam:
            return self._by_logparam[low]
        if prefer_exact:
            return self._casefold_key(low) or self._by_label.get(low) or self._by_alias.get(low)
        return self._by_alias.get(low) or self._casefold_key(low) or self._by_label.get(low)

    def by_semantic(self, tag: str) -> tuple[ChannelSpec, ...]:
        """Return all channels carrying semantic tag ``tag``."""
        return self._by_semantic.get(str(tag or "").strip().lower(), ())

    def find_by_semantic(self, tag: str) -> ChannelSpec | None:
        """Return the primary channel carrying semantic tag ``tag``, or ``None``."""
        matches = self.by_semantic(tag)
        return matches[0] if matches else None

    def is_significant(self, key: str) -> bool:
        """Return True if the channel gets automatic color in 'significant' mode."""
        spec = self._by_key.get(key)
        if spec is None:
            return False
        if spec.is_virtual:
            return True
        if not spec.numeric:
            return False
        if spec.unit in SIGNIFICANT_UNITS:
            return True
        return 0 < spec.digits <= 3


__all__ = [
    "ALERT_MODES",
    "ALERT_OPS",
    "AUTO_TRACE_PALETTE",
    "COLOR_MODES",
    "COLOR_PRESETS",
    "COLOR_TOKEN_SET",
    "DEFAULT_ALERT_MODE",
    "EXPLICIT_ALIASES",
    "HEX_COLOR_RE",
    "NUMERIC_ALERT_OPS",
    "RANGE_ALERT_OPS",
    "RESERVED_FORMULA_IDENTIFIERS",
    "SIGNIFICANT_UNITS",
    "UNIVERSAL_SEMANTIC_PRIORITY",
    "AlertRule",
    "ChannelCatalog",
    "ChannelSpec",
    "ColorAssignment",
    "alert_rules_for",
    "assign_workspace_colors",
    "bank_part",
    "eval_alert_rule",
    "evaluate_alert_rules",
    "format_alert_rule",
    "is_channel_alerted",
    "is_valid_color_spec",
    "normalize_color_spec",
    "numeric_alert_thresholds",
    "parse_numeric",
    "sanitize_alert_mode",
    "sanitize_alerts",
    "sanitize_alias",
    "universal_channels",
]
