"""Unified telemetry channel catalog, alert evaluation, and graph coloring.

All canonical keys originate from the wire schema (fixed, rotating context,
and dynamic-page fields), stock CAN decoders, drive observers, dynamic-page
status metrics, and registered virtual (fx) parameters. Display labels, units,
short aliases, and dynamic-page ownership are resolved deterministically
without importing any GUI toolkit.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
import re
from typing import Any, Iterable, Mapping

from tools.can_dashboard import descriptions
from tools.can_dashboard import stock
from tools.can_dashboard import units as dashboard_units
from tools.logs import can_telemetry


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

RESERVED_FORMULA_IDENTIFIERS: frozenset[str] = frozenset({
    "abs",
    "min",
    "max",
    "avg",
    "clamp",
    "sqrt",
    "pow",
    "round",
    "if",
    "and",
    "or",
    "not",
})

SIGNIFICANT_UNITS: frozenset[str] = frozenset({
    "RPM",
    "rpm",
    "km/h",
    "%",
    "V",
    "ms",
    "degBTDC",
    "degCA",
    "degC",
    "g/s",
    "s",
    "AFR",
    "deg",
    "ratio",
})

# Fields whose values are formatted as strings by code in model.py even when
# their wire scale has no explicit enumeration/bits metadata.
_CODE_STRING_FIELDS: frozenset[str] = frozenset({
    "fuel_inhibit_mask",
    "knock_channel_mask_latched",
    "knock_surface_state",
    "watch_state",
    "cmd_status",
})

EXPLICIT_ALIASES: dict[str, str] = {
    "rpm": "rpm",
    "stock_rpm": "can_rpm",
    "vehicle_speed_kmh": "vss",
    "vehicle_speed_284_kmh": "vss284",
    "maf_b1": "mafb1",
    "maf_b2": "mafb2",
    "maf_total": "maf_total",
    "normalized_load": "eng_load",
    "final_timing": "ign",
    "apc_command": "apc",
    "injection_average_ms": "inj",
    "injection_0": "inj0",
    "injection_1": "inj1",
    "coolant": "ect",
    "coolant_551_c": "ect551",
    "app_180_pct": "app",
    "iat": "iat",
    "oil_temperature_did_source": "oil_t",
    "battery_voltage": "vbat",
    "bfs": "bfs",
    "measured_afr_b1": "afr1",
    "measured_afr_b2": "afr2",
    "af_state_factor": "af_state",
    "target_afr": "tgt_afr",
    "lambda_error_b1_pct": "lam_err1",
    "lambda_error_b2_pct": "lam_err2",
    "total_fuel_trim_b1_pct": "trim1",
    "total_fuel_trim_b2_pct": "trim2",
    "idc_b1_pct": "idc1",
    "idc_b2_pct": "idc2",
    "stft_b1": "stft1",
    "stft_b2": "stft2",
    "ltft_b1": "ltft1",
    "ltft_b2": "ltft2",
    "absolute_throttle": "tps",
    "intake_cvtc_actual_b1": "cvtc_in1",
    "intake_cvtc_actual_b2": "cvtc_in2",
    "intake_cvtc_target": "cvtc_in_tgt",
    "exhaust_cvtc_actual_b1": "cvtc_ex1",
    "exhaust_cvtc_actual_b2": "cvtc_ex2",
    "exhaust_cvtc_target": "cvtc_ex_tgt",
    "intake_cvtc_duty_b1": "cvtc_duty1",
    "intake_cvtc_duty_b2": "cvtc_duty2",
    "knock_timing_state": "knock_ret",
    "knock_count_latched": "knock_cnt",
    "tcm_gear": "gear",
    "gear": "selector",
    "selected_map": "map",
    "throttle_target_channel_0": "thr_tgt1",
    "lateral_g": "lat_g",
    "longitudinal_g": "lon_g",
    "yaw_rate_deg_s": "yaw",
    "steering_angle_deg": "steer",
    "rear_wheel_slip_pct": "slip",
    "wheel_speed_fl_kmh": "ws_fl",
    "wheel_speed_fr_kmh": "ws_fr",
    "wheel_speed_rl_kmh": "ws_rl",
    "wheel_speed_rr_kmh": "ws_rr",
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
    """Descriptor of one selectable dashboard channel."""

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
    dynamic_config_ids: tuple[int, ...] = ()
    dynamic_page_labels: tuple[str, ...] = ()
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


def sanitize_alias(name: str) -> str:
    """Convert any channel key or name into a deterministic identifier alias."""
    base = re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_")
    if not base or base[0].isdigit():
        base = f"ch_{base}" if base else "ch"
    if base in RESERVED_FORMULA_IDENTIFIERS:
        base = f"{base}_ch"
    return base[:28]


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


def parse_numeric(value: Any) -> float | None:
    """Convert a value to a finite float, rejecting booleans and blank text."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
        return result if math.isfinite(result) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            result = float(text)
        except ValueError:
            return None
        return result if math.isfinite(result) else None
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


def _is_field_numeric(field: Mapping[str, Any]) -> bool:
    if field["name"] in _CODE_STRING_FIELDS:
        return False
    if "conversion" in field:
        return True
    if any(tag in field for tag in ("values", "bits", "field")):
        return False
    return True


def _code_channels() -> tuple[ChannelSpec, ...]:
    """Canonical code, derived, stock, drive-observer, and Dynamic Watch status channels."""
    from tools.can_dashboard import model as dashboard_model

    core: tuple[tuple[str, str, str, str, int, bool, str], ...] = (
        ("rpm", "Engine speed", "Engine", "RPM", 0, True, "stock"),
        ("vehicle_speed_kmh", "Vehicle speed", "Vehicle", "km/h", 1, True, "stock"),
        ("coolant", "Coolant temperature", "Temperatures", "degC", 0, True, "stock"),
        ("stock_rpm", "Stock CAN RPM", "Stock CAN", "RPM", 0, True, "stock"),
        ("gear", "Selector", "Transmission", "", 0, False, "stock"),
        ("tcm_gear", "Gear", "Transmission", "", 0, True, "stock"),
        ("selected_map", "Selected map", "Context", "", 0, True, "observer"),
        ("ascd_button", "ASCD input", "Context", "", 0, False, "stock"),
        ("dashboard_state", "Dashboard state", "Context", "", 0, False, "stock"),
        ("zero_to_100_s", "0-100 km/h", "Performance", "s", 2, True, "observer"),
        ("hundred_to_200_s", "100-200 km/h", "Performance", "s", 2, True, "observer"),
        ("gps_lat", "GPS latitude", "Context", "deg", 6, True, "gps"),
        ("gps_lon", "GPS longitude", "Context", "deg", 6, True, "gps"),
        ("gps_status", "GPS source", "Context", "", 0, False, "gps"),
        ("watch_status", "Watch session", "Dynamic Watch", "", 0, False, "watch"),
        ("watch_echo", "Watch echo", "Dynamic Watch", "", 0, False, "watch"),
        ("watch_slots", "Active slots", "Dynamic Watch", "", 0, True, "watch"),
        ("watch_rate", "Watch divider", "Dynamic Watch", "", 0, False, "watch"),
        ("watch_unknown", "Unknown watch frames", "Dynamic Watch", "", 0, True, "watch"),
    )
    items: list[ChannelSpec] = [
        ChannelSpec(
            key=key,
            label=label,
            group=group,
            unit=unit,
            digits=digits,
            numeric=numeric,
            description=descriptions.describe(key),
            source=source,
        )
        for key, label, group, unit, digits, numeric, source in core
    ]
    for key, label, unit, digits, category in dashboard_model.DERIVED_SPECS:
        items.append(
            ChannelSpec(
                key=key,
                label=label,
                group=category,
                unit=unit,
                digits=digits,
                numeric=True,
                description=descriptions.describe(key),
                source="derived",
            )
        )
    for field in stock.FIELDS:
        items.append(
            ChannelSpec(
                key=field.key,
                label=field.label,
                group=field.category,
                unit=field.unit,
                digits=field.digits,
                numeric=True,
                description=descriptions.describe(field.key),
                source="stock",
            )
        )
    return tuple(items)


def _dynamic_membership(
    profile: Mapping[str, Any],
) -> tuple[dict[str, tuple[int, ...]], dict[int, str]]:
    """Map raw field names on the dynamic page to the config IDs that carry them."""
    labels = can_telemetry.configuration_labels(profile)
    dynamic = profile.get("dynamic")
    if dynamic is None:
        return {}, labels
    membership: dict[str, list[int]] = {}
    for field in profile["fields"]:
        if (
            field["page"] == dynamic["page"]
            and field["offset"] < dynamic["configuration_offset"]
        ):
            membership.setdefault(field["name"], []).append(0)
    for row in profile.get("configurations", ()):
        cfg_id = row["id"]
        seen_in_cfg: set[str] = set()
        for group in row["groups"]:
            for name in group:
                if name not in seen_in_cfg:
                    seen_in_cfg.add(name)
                    membership.setdefault(name, []).append(cfg_id)
    return (
        {name: tuple(ids) for name, ids in membership.items()},
        labels,
    )


class ChannelCatalog:
    """Immutable catalog of telemetry, stock, observer, and virtual channels."""

    def __init__(
        self,
        channels: Iterable[ChannelSpec],
        *,
        config_labels: Mapping[int, str] | None = None,
        extra_logparams: Mapping[str, str] | None = None,
    ) -> None:
        self._config_labels: dict[int, str] = dict(config_labels or {})
        raw_list = list(channels)
        # Assign deterministic, collision-free aliases: base channels first,
        # then virtual channels.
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
            preferred = item.alias or EXPLICIT_ALIASES.get(item.key) or item.key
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

    @classmethod
    def from_schema(
        cls,
        schema: Mapping[str, Any] | None = None,
        *,
        watch_session: can_telemetry.WatchSession | None = None,
    ) -> ChannelCatalog:
        """Build the catalog from a parsed v3 wire schema and optional Watch session."""
        if schema is None:
            schema = can_telemetry.load_schema(can_telemetry.DEFAULT_SCHEMA)
        specs: list[ChannelSpec] = list(_code_channels())
        seen_keys = {spec.key for spec in specs}
        for field in can_telemetry.schema_fields(schema):
            raw_name = field["name"]
            key = can_telemetry.engineering_key(raw_name)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            dashboard = field.get("dashboard") or {}
            label = dashboard.get("panel_label") or dashboard.get("label") or key
            group = dashboard.get("group") or "Telemetry"
            unit = can_telemetry.display_unit(field)
            digits = dashboard.get("digits", 0)
            hexadecimal = bool(dashboard.get("hexadecimal", False))
            description = dashboard.get("description") or descriptions.describe(key)
            specs.append(
                ChannelSpec(
                    key=key,
                    label=label,
                    group=group,
                    unit=unit,
                    digits=digits,
                    numeric=_is_field_numeric(field),
                    hexadecimal=hexadecimal,
                    description=description,
                    source="telemetry",
                    raw_name=raw_name,
                )
            )
        if watch_session is not None:
            for slot in watch_session.slots:
                wkey = f"watch:{slot.name}"
                if wkey in seen_keys:
                    continue
                seen_keys.add(wkey)
                specs.append(
                    ChannelSpec(
                        key=wkey,
                        label=slot.label or slot.name,
                        group="Dynamic Watch",
                        unit=slot.unit,
                        digits=slot.digits,
                        numeric=True,
                        description=slot.description or f"Dynamic Watch RAM 0x{slot.address:08X}",
                        source="watch",
                        raw_name=slot.name,
                    )
                )
        return cls(specs)

    @classmethod
    def from_profile(cls, profile: Mapping[str, Any] | None = None) -> ChannelCatalog:
        """Build the catalog from a v3 wire schema."""
        return cls.from_schema(profile)

    def with_watch_session(
        self, watch_session: can_telemetry.WatchSession | None
    ) -> ChannelCatalog:
        """Return a new catalog replacing any dynamic watch slot channels."""
        base = [
            spec
            for spec in self._ordered
            if not spec.is_virtual and not spec.key.startswith("watch:")
        ]
        virtuals = [spec for spec in self._ordered if spec.is_virtual]
        watch_specs: list[ChannelSpec] = []
        if watch_session is not None:
            for slot in watch_session.slots:
                watch_specs.append(
                    ChannelSpec(
                        key=f"watch:{slot.name}",
                        label=slot.label or slot.name,
                        group="Dynamic Watch",
                        unit=slot.unit,
                        digits=slot.digits,
                        numeric=True,
                        description=slot.description or f"Dynamic Watch RAM 0x{slot.address:08X}",
                        source="watch",
                        raw_name=slot.name,
                    )
                )
        return ChannelCatalog(
            (*base, *watch_specs, *virtuals),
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
        """Return a new catalog replacing any diagnostic protocol (OBD/UDS/SSM) channels."""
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
        """Build a protocol-agnostic ``ChannelCatalog`` solely from active protocol parameters."""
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
        """Return a new catalog exposing extra RomRaider logparam aliases (e.g. P2 -> coolant)."""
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

    def inactive_dynamic_page(
        self,
        key: str,
        active_config_id: int | None,
        *,
        _seen: set[str] | None = None,
    ) -> str | None:
        """All v3 core and active Dynamic Watch channels are live; no inactive fixed pages."""
        return None

    def dynamic_groups(self) -> dict[int, tuple[str, ...]]:
        """Group dynamic channel keys by configuration ID."""
        grouped: dict[int, list[str]] = {}
        for spec in self._ordered:
            for cfg_id in spec.dynamic_config_ids:
                grouped.setdefault(cfg_id, []).append(spec.key)
        return {cfg_id: tuple(keys) for cfg_id, keys in grouped.items()}


def assign_workspace_colors(
    tabs: Iterable[Any],
    catalog: ChannelCatalog,
    *,
    color_mode: str = "significant",
    overrides: Mapping[str, str] | None = None,
) -> ColorAssignment:
    """Assign distinct trace colors minimizing collisions among neighboring signals.

    ``tabs`` is any iterable of objects exposing ``.widgets`` where each widget
    exposes ``.type``, ``.ids``, ``.x``, ``.y``, and ``.options``.
    """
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

    # 1. Plots and combined bars form cliques and always participate visually.
    for tab in tab_list:
        for widget in tab.widgets:
            if widget.type in ("plot", "bars"):
                for key in widget.ids:
                    visual_ids.add(key)
                    enqueue(key)
                clique(list(widget.ids))

    # 2. Compact instruments and scale tiles form top-to-bottom, left-to-right sequences.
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

    # 3. Tables connect consecutive rows and bank pairs.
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

    # 4. Dynamic-page groups and full catalog tail.
    for keys in catalog.dynamic_groups().values():
        for key in keys:
            enqueue(key)
        sequence(keys)
        connect_banks(keys)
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
