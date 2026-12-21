"""Universal telemetry channel catalog, alert evaluation, and graph coloring.

All canonical keys originate from standard universal telemetry channels,
active diagnostic protocols (OBD-II, UDS, or OEM plugins), external sensors,
plugin CAN/DBC decoders, imported logs, and registered virtual (``fx:``)
parameters. Display labels, units, and short aliases are resolved
deterministically without importing any GUI toolkit.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import re
from typing import Any, Iterable, Mapping

from nulz import descriptions
from nulz import units as dashboard_units
from nulz_telemetry.codecs import (
    RESERVED_FORMULA_IDENTIFIERS,
    parse_numeric,
    sanitize_alias,
)


AUTO_TRACE_PALETTE: tuple[str, ...] = (
    "green",
    "yellow",
    "blue",
    "orange",
    "cyan",
    "violet",
)
COLOR_PRESETS: tuple[tuple[str, str], ...] = (
    ("neutral", "Neutral"),
    ("green", "Green"),
    ("yellow", "Yellow"),
    ("blue", "Blue"),
    ("orange", "Orange"),
    ("cyan", "Cyan"),
    ("violet", "Violet"),
    ("red", "Red"),
)
COLOR_TOKEN_SET: frozenset[str] = frozenset(
    {"neutral", "white", *AUTO_TRACE_PALETTE, "red"}
)
COLOR_MODES: tuple[str, ...] = ("significant", "plots", "all")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

ALERT_OPS: tuple[str, ...] = ("<", "<=", ">", ">=", "==", "!=")
NUMERIC_ALERT_OPS: frozenset[str] = frozenset({"<", "<=", ">", ">="})

SIGNIFICANT_UNITS: frozenset[str] = frozenset({
    "RPM",
    "rpm",
    "km/h",
    "mph",
    "%",
    "V",
    "ms",
    "deg",
    "degBTDC",
    "degCA",
    "degC",
    "degF",
    "kPa",
    "psi",
    "bar",
    "g/s",
    "s",
    "AFR",
    "lambda",
    "ratio",
})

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

_BANK_KEY_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"^(.+)_b([12])$"), 0),
    (re.compile(r"^(.+_channel)_([01])$"), 1),
    (re.compile(r"^(injection)_([01])$"), 1),
    (re.compile(r"^(app)([12])$"), 0),
)
_BANK_LABEL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(.+?)\s+bank\s+([12])$", re.IGNORECASE),
    re.compile(r"^(.+?)\s+B([12])$"),
)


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


@dataclass(frozen=True)
class AlertRule:
    """Threshold or text-match alert attached to a widget."""

    channel: str
    op: str
    value: str

    def to_dict(self) -> dict[str, str]:
        return {"channel": self.channel, "op": self.op, "value": self.value}


@dataclass(frozen=True)
class ColorAssignment:
    """Effective and automatic channel color specs for one workspace."""

    effective: dict[str, str]
    auto: dict[str, str]

    def color_for(self, key: str) -> str:
        return self.effective.get(key, "neutral")

    def auto_for(self, key: str) -> str:
        return self.auto.get(key, "neutral")


def is_valid_color_spec(spec: Any) -> bool:
    """Return True if spec is a palette token or 6-digit hex color."""
    if not isinstance(spec, str):
        return False
    return spec in COLOR_TOKEN_SET or bool(HEX_COLOR_RE.fullmatch(spec))


def normalize_color_spec(spec: Any) -> str | None:
    """Normalize a color spec ('white' -> 'neutral', lowercase hex), or None."""
    if not isinstance(spec, str):
        return None
    stripped = spec.strip()
    if stripped == "white":
        return "neutral"
    if stripped in COLOR_TOKEN_SET:
        return stripped
    if HEX_COLOR_RE.fullmatch(stripped):
        return stripped.lower()
    return None


def sanitize_alerts(raw_list: Any) -> tuple[AlertRule, ...]:
    """Keep structurally valid alert rules from a decoded JSON list."""
    if not isinstance(raw_list, (list, tuple)):
        return ()
    result: list[AlertRule] = []
    for item in raw_list:
        if isinstance(item, AlertRule):
            channel = item.channel.strip()
            op = item.op
            value = item.value.strip()
        elif isinstance(item, Mapping):
            raw_channel = item.get("channel")
            op = item.get("op")
            raw_value = item.get("value")
            if not isinstance(raw_channel, str) or raw_value is None:
                continue
            channel = raw_channel.strip()
            value = str(raw_value).strip()
        else:
            continue
        if not channel or op not in ALERT_OPS or not value:
            continue
        if op in NUMERIC_ALERT_OPS and parse_numeric(value) is None:
            continue
        result.append(AlertRule(channel=channel, op=op, value=value))
    return tuple(result)


def eval_alert_rule(rule: AlertRule, raw: Any) -> bool:
    """Evaluate one alert rule against a live or replayed channel value."""
    if raw is None or raw == "":
        return False
    num = parse_numeric(raw)
    target = parse_numeric(rule.value)
    if rule.op in NUMERIC_ALERT_OPS:
        if num is None or target is None:
            return False
        if rule.op == "<":
            return num < target
        if rule.op == "<=":
            return num <= target
        if rule.op == ">":
            return num > target
        return num >= target
    if num is not None and target is not None:
        equal = abs(num - target) < 1e-9
        return equal if rule.op == "==" else not equal
    left = str(raw).strip().lower()
    right = rule.value.strip().lower()
    return (left == right) if rule.op == "==" else (left != right)


def alert_rules_for(
    rules: Iterable[AlertRule], channel_key: str
) -> tuple[AlertRule, ...]:
    """Return rules targeting channel_key directly or via wildcard '*'."""
    return tuple(
        rule for rule in rules if rule.channel in ("*", channel_key)
    )


def is_channel_alerted(
    rules: Iterable[AlertRule], channel_key: str, raw: Any
) -> bool:
    """Return True if any applicable alert rule triggers for raw."""
    return any(
        eval_alert_rule(rule, raw)
        for rule in alert_rules_for(rules, channel_key)
    )


def numeric_alert_thresholds(
    rules: Iterable[AlertRule], channel_key: str
) -> tuple[tuple[AlertRule, float], ...]:
    """Return (rule, threshold) pairs for numeric comparison rules."""
    thresholds: list[tuple[AlertRule, float]] = []
    for rule in alert_rules_for(rules, channel_key):
        if rule.op not in NUMERIC_ALERT_OPS:
            continue
        num = parse_numeric(rule.value)
        if num is not None:
            thresholds.append((rule, num))
    return tuple(thresholds)


def bank_part(key: str, label: str | None = None) -> tuple[str, int] | None:
    """Return (base_name, bank_1_or_2) when a channel belongs to bank 1 or 2."""
    for pattern, offset in _BANK_KEY_PATTERNS:
        match = pattern.fullmatch(key)
        if match is not None:
            return match.group(1), int(match.group(2)) + offset
    if label:
        for pattern in _BANK_LABEL_PATTERNS:
            match = pattern.fullmatch(label.strip())
            if match is not None:
                return match.group(1).strip().lower(), int(match.group(2))
    return None


def universal_channels(
    extra_descriptions: Mapping[str, str] | None = None,
) -> tuple[ChannelSpec, ...]:
    """Return the built-in universal engine/vehicle/performance telemetry channels."""
    core: tuple[tuple[str, str, str, str, int, bool, str], ...] = (
        ("engine_rpm", "Engine speed", "Engine", "RPM", 0, True, "telemetry"),
        ("vehicle_speed_kmh", "Vehicle speed", "Vehicle", "km/h", 1, True, "telemetry"),
        ("throttle_pct", "Throttle position", "Engine", "%", 1, True, "telemetry"),
        ("coolant_temp_c", "Coolant temperature", "Temperatures", "degC", 1, True, "telemetry"),
        ("intake_air_temp_c", "Intake air temperature", "Temperatures", "degC", 1, True, "telemetry"),
        ("engine_load_pct", "Engine load", "Engine", "%", 1, True, "telemetry"),
        ("ignition_timing_deg", "Ignition timing", "Ignition", "deg", 1, True, "telemetry"),
        ("afr", "Air-fuel ratio", "Fuel & Air", "AFR", 2, True, "telemetry"),
        ("stft_pct", "Short-term fuel trim", "Fuel & Air", "%", 2, True, "telemetry"),
        ("ltft_pct", "Long-term fuel trim", "Fuel & Air", "%", 2, True, "telemetry"),
        ("battery_v", "Battery voltage", "Supply", "V", 2, True, "telemetry"),
        ("manifold_kpa", "Manifold pressure", "Fuel & Air", "kPa", 1, True, "telemetry"),
        ("oil_temp_c", "Oil temperature", "Temperatures", "degC", 1, True, "telemetry"),
        ("zero_to_100_s", "0-100 km/h", "Performance", "s", 2, True, "observer"),
        ("hundred_to_200_s", "100-200 km/h", "Performance", "s", 2, True, "observer"),
        ("gps_lat", "GPS latitude", "Context", "deg", 6, True, "gps"),
        ("gps_lon", "GPS longitude", "Context", "deg", 6, True, "gps"),
        ("gps_status", "GPS source", "Context", "", 0, False, "gps"),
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
        )
        for key, label, group, unit, digits, numeric, source in core
    )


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
        if extra_aliases:
            for k, v in extra_aliases.items():
                if k and v:
                    alias_overrides[str(k)] = str(v)

        raw_list = list(channels)
        used_aliases: set[str] = set(RESERVED_FORMULA_IDENTIFIERS)
        assigned: list[ChannelSpec] = []
        base_items = [ch for ch in raw_list if not ch.is_virtual]
        virtual_items = [ch for ch in raw_list if ch.is_virtual]
        by_key: dict[str, ChannelSpec] = {}
        by_alias: dict[str, str] = {}
        by_label: dict[str, str] = {}
        by_logparam: dict[str, str] = {}

        def _claim_alias(preferred: str) -> str:
            alias = sanitize_alias(preferred)
            if alias in used_aliases:
                n = 2
                while f"{alias}_{n}" in used_aliases:
                    n += 1
                alias = f"{alias}_{n}"
            used_aliases.add(alias)
            return alias

        for item in base_items:
            if item.key in by_key:
                continue
            preferred = item.alias or alias_overrides.get(item.key) or item.key
            alias = _claim_alias(preferred)
            eff_base = item.base_unit or item.unit
            eff_choices = item.unit_choices or (
                dashboard_units.unit_choices_for(eff_base) if eff_base else ()
            )
            spec = replace(
                item,
                alias=alias,
                base_unit=eff_base,
                unit_choices=eff_choices,
            )
            by_key[spec.key] = spec
            by_alias[alias.lower()] = spec.key
            by_label.setdefault(spec.label.lower(), spec.key)
            if spec.logparam:
                by_logparam.setdefault(spec.logparam.strip().lower(), spec.key)
            assigned.append(spec)

        for item in virtual_items:
            if item.key in by_key:
                continue
            preferred = item.alias or item.key.removeprefix("fx:")
            alias = _claim_alias(preferred)
            eff_base = item.base_unit or item.unit
            eff_choices = item.unit_choices or (
                dashboard_units.unit_choices_for(eff_base) if eff_base else ()
            )
            spec = replace(
                item,
                alias=alias,
                base_unit=eff_base,
                unit_choices=eff_choices,
            )
            by_key[spec.key] = spec
            by_alias[alias.lower()] = spec.key
            by_label.setdefault(spec.label.lower(), spec.key)
            if spec.logparam:
                by_logparam.setdefault(spec.logparam.strip().lower(), spec.key)
            assigned.append(spec)

        self._ordered: tuple[ChannelSpec, ...] = tuple(assigned)
        self._by_key: dict[str, ChannelSpec] = by_key
        self._by_alias: dict[str, str] = by_alias
        self._by_label: dict[str, str] = by_label
        self._extra_logparams: dict[str, str] = {}
        if extra_logparams:
            for lp, target_key in extra_logparams.items():
                lp_low = str(lp or "").strip().lower()
                tk = str(target_key or "").strip()
                if lp_low and tk in by_key:
                    self._extra_logparams[lp_low] = tk
                    by_logparam[lp_low] = tk
        self._by_logparam: dict[str, str] = by_logparam
        by_semantic: dict[str, list[tuple[int, int, ChannelSpec]]] = {}
        for idx, spec in enumerate(assigned):
            for tag in spec.semantics:
                norm_tag = str(tag).strip().lower()
                if norm_tag:
                    by_semantic.setdefault(norm_tag, []).append(
                        (int(spec.semantic_priority), idx, spec)
                    )
        self._by_semantic: dict[str, tuple[ChannelSpec, ...]] = {
            tag: tuple(item[2] for item in sorted(entries, key=lambda e: (e[0], e[1])))
            for tag, entries in by_semantic.items()
        }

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
        extra_channels: Iterable[ChannelSpec],
        *,
        replace_source: str | None = None,
    ) -> ChannelCatalog:
        """Return a new catalog adding (or replacing by source) extra ``ChannelSpec`` entries."""
        base = [
            spec
            for spec in self._ordered
            if not spec.is_virtual
            and (replace_source is None or spec.source != replace_source)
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
                existing = base[idx]
                merged_sem_list: list[str] = []
                seen_sem_low: set[str] = set()
                for raw_tag in (*existing.semantics, *spec.semantics):
                    tag = str(raw_tag).strip()
                    low = tag.lower()
                    if not tag or low in seen_sem_low:
                        continue
                    seen_sem_low.add(low)
                    merged_sem_list.append(tag)
                merged_sem = tuple(merged_sem_list)
                if existing.semantics and spec.semantics:
                    merged_prio = min(existing.semantic_priority, spec.semantic_priority)
                elif spec.semantics:
                    merged_prio = spec.semantic_priority
                else:
                    merged_prio = existing.semantic_priority
                if (
                    merged_sem != existing.semantics
                    or merged_prio != existing.semantic_priority
                    or (not existing.description and spec.description)
                    or (not existing.logparam and spec.logparam)
                ):
                    base[idx] = replace(
                        existing,
                        semantics=merged_sem,
                        semantic_priority=merged_prio,
                        description=existing.description or spec.description,
                        logparam=existing.logparam or spec.logparam,
                    )
                continue
            if key in seen:
                continue
            seen.add(key)
            added.append(spec)
        return ChannelCatalog(
            (*base, *added, *virtuals),
            config_labels=self._config_labels,
            extra_logparams=self._extra_logparams,
        )

    def with_external_channels(
        self, external_channels: Iterable[Any]
    ) -> ChannelCatalog:
        """Return a new catalog replacing any external sensor channels."""
        base = [
            spec
            for spec in self._ordered
            if not spec.is_virtual and spec.source != "external"
        ]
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

    def with_protocol_channels(
        self, protocol_channels: Iterable[Any]
    ) -> ChannelCatalog:
        """Return a new catalog replacing any diagnostic protocol channels."""
        base = [
            spec
            for spec in self._ordered
            if not spec.is_virtual and spec.source != "protocol"
        ]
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
                ch.extra_units()
                if hasattr(ch, "extra_units") and callable(ch.extra_units)
                else ()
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

    def with_logparam_aliases(
        self, logparam_to_key: Mapping[str, str]
    ) -> ChannelCatalog:
        """Return a new catalog exposing extra logger parameter aliases (e.g. P2 -> coolant_temp_c)."""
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
            if override is None and spec.logparam:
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
            updated.append(
                replace(
                    spec,
                    unit=disp_u,
                    base_unit=base_u,
                    digits=new_digits,
                )
            )
        return ChannelCatalog(
            updated,
            config_labels=self._config_labels,
            extra_logparams=self._extra_logparams,
        )

    def with_virtuals(self, virtual_specs: Iterable[ChannelSpec]) -> ChannelCatalog:
        """Return a new catalog replacing any existing virtual channels."""
        base = [spec for spec in self._ordered if not spec.is_virtual]
        virtuals = [
            replace(spec, is_virtual=True, group="Virtual (fx)")
            for spec in virtual_specs
        ]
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

    def __iter__(self):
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
            for key in self._by_key:
                if key.lower() == low:
                    return key
            if low in self._by_label:
                return self._by_label[low]
            return self._by_alias.get(low)
        if low in self._by_alias:
            return self._by_alias[low]
        for key in self._by_key:
            if key.lower() == low:
                return key
        return self._by_label.get(low)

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


def assign_workspace_colors(
    tabs: Iterable[Any],
    catalog: ChannelCatalog,
    *,
    color_mode: str = "significant",
    overrides: Mapping[str, str] | None = None,
) -> ColorAssignment:
    """Assign distinct trace colors minimizing collisions among neighboring signals."""
    mode = color_mode if color_mode in COLOR_MODES else "significant"
    neighbors: dict[str, set[str]] = {}
    visual_ids: set[str] = set()
    ordered_ids: list[str] = []
    seen: set[str] = set()

    def enqueue(key: str) -> None:
        if key and key not in seen:
            seen.add(key)
            ordered_ids.append(key)

    def adjacent(a: str, b: str) -> None:
        if not a or not b or a == b:
            return
        neighbors.setdefault(a, set()).add(b)
        neighbors.setdefault(b, set()).add(a)

    def sequence(ids: Iterable[str]) -> None:
        prev: str | None = None
        for item in ids:
            if prev is not None:
                adjacent(prev, item)
            prev = item

    def clique(ids: list[str] | tuple[str, ...]) -> None:
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                adjacent(ids[i], ids[j])

    def connect_banks(ids: Iterable[str]) -> None:
        by_base: dict[str, list[str]] = {}
        for key in ids:
            part = bank_part(key, catalog.label_for(key))
            if part is None:
                continue
            by_base.setdefault(part[0], []).append(key)
        for pair in by_base.values():
            clique(pair)

    tab_list = list(tabs)

    for tab in tab_list:
        for widget in tab.widgets:
            if widget.type in ("plot", "bars"):
                for key in widget.ids:
                    visual_ids.add(key)
                    enqueue(key)
                clique(list(widget.ids))

    for tab in tab_list:
        instruments = sorted(
            (w for w in tab.widgets if w.type in ("instrument", "scale") and w.ids),
            key=lambda item: (item.y, item.x),
        )
        first_ids = [w.ids[0] for w in instruments]
        for key in first_ids:
            visual_ids.add(key)
            enqueue(key)
        sequence(first_ids)

    for tab in tab_list:
        for widget in tab.widgets:
            if widget.type == "table":
                for key in widget.ids:
                    enqueue(key)
                sequence(widget.ids)
                connect_banks(widget.ids)
                if widget.options.get("paired"):
                    for bank_num in (1, 2):
                        bank_ids = [
                            key
                            for key in widget.ids
                            if (part := bank_part(key, catalog.label_for(key))) is not None
                            and part[1] == bank_num
                        ]
                        sequence(bank_ids)

    for key in catalog.keys():
        enqueue(key)
    connect_banks(ordered_ids)

    def should_auto_color(key: str) -> bool:
        if mode == "all":
            return True
        if mode == "plots":
            return key in visual_ids
        return key in visual_ids or catalog.is_significant(key)

    effective: dict[str, str] = {}
    auto: dict[str, str] = {}
    for key, spec in (overrides or {}).items():
        normalized = normalize_color_spec(spec)
        if normalized is not None:
            effective[key] = normalized

    next_slot = 0
    palette_len = len(AUTO_TRACE_PALETTE)
    for key in ordered_ids:
        auto_spec = "neutral"
        if should_auto_color(key):
            counts: dict[str, int] = {}
            for other in neighbors.get(key, ()):
                color = effective.get(other) or auto.get(other)
                if color and color != "neutral":
                    counts[color] = counts.get(color, 0) + 1
            best = next_slot
            best_used = counts.get(AUTO_TRACE_PALETTE[best], 0)
            for offset in range(palette_len):
                slot = (next_slot + offset) % palette_len
                used = counts.get(AUTO_TRACE_PALETTE[slot], 0)
                if used < best_used:
                    best = slot
                    best_used = used
                if used == 0:
                    break
            auto_spec = AUTO_TRACE_PALETTE[best]
            next_slot = (best + 1) % palette_len
        auto[key] = auto_spec
        if key not in effective:
            effective[key] = auto_spec

    return ColorAssignment(effective=effective, auto=auto)
