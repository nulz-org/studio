"""Alert rule evaluation, bank detection, and workspace channel color assignment."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from nulz_telemetry.codecs import parse_numeric

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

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
COLOR_TOKEN_SET: frozenset[str] = frozenset({"neutral", "white", *AUTO_TRACE_PALETTE, "red"})
COLOR_MODES: tuple[str, ...] = ("significant", "plots", "all")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

_SINGLE_NUMERIC_ALERT_OPS: frozenset[str] = frozenset({"<", "<=", ">", ">="})
RANGE_ALERT_OPS: frozenset[str] = frozenset({"between", "outside"})
ALERT_OPS: tuple[str, ...] = ("<", "<=", ">", ">=", "between", "outside", "==", "!=")
NUMERIC_ALERT_OPS: frozenset[str] = _SINGLE_NUMERIC_ALERT_OPS | RANGE_ALERT_OPS
ALERT_MODES: tuple[str, ...] = ("any", "all")
DEFAULT_ALERT_MODE: str = "any"
_RANGE_TEXT_RE = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*\.\.\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*$"
)

SIGNIFICANT_UNITS: frozenset[str] = frozenset(
    {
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
    }
)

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


class _ColorCatalog(Protocol):
    def keys(self) -> tuple[str, ...]: ...

    def label_for(self, key: str) -> str: ...

    def is_significant(self, key: str) -> bool: ...


@dataclass(frozen=True)
class AlertRule:
    """Threshold, numeric range, or text-match alert attached to a widget."""

    channel: str
    op: str
    value: str
    value_max: str = ""

    def to_dict(self) -> dict[str, str]:
        if self.op in RANGE_ALERT_OPS:
            pair = _extract_range_strings(self.value, self.value_max)
            lo_str, hi_str = pair if pair is not None else (self.value, self.value_max)
            return {"channel": self.channel, "op": self.op, "value": lo_str, "value_max": hi_str}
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


def is_valid_color_spec(spec: object) -> bool:
    """Return True if spec is a palette token or 6-digit hex color."""
    if not isinstance(spec, str):
        return False
    return spec in COLOR_TOKEN_SET or bool(HEX_COLOR_RE.fullmatch(spec))


def normalize_color_spec(spec: object) -> str | None:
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


def sanitize_alert_mode(raw: object) -> str:
    """Normalize a widget alert match mode to 'any' (OR) or 'all' (AND)."""
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in ALERT_MODES:
            return norm
    return DEFAULT_ALERT_MODE


def _extract_range_strings(raw_val: object, raw_max: object) -> tuple[str, str] | None:
    if raw_val is None:
        return None
    val_str = str(raw_val).strip()
    max_str = "" if raw_max is None else str(raw_max).strip()
    if not max_str:
        match = _RANGE_TEXT_RE.fullmatch(val_str)
        if match is None:
            return None
        return str(match.group(1)), str(match.group(2))
    if not val_str:
        return None
    return val_str, max_str


def _parse_range_bounds(rule: AlertRule) -> tuple[float, float] | None:
    pair = _extract_range_strings(rule.value, rule.value_max)
    if pair is None:
        return None
    lo = parse_numeric(pair[0])
    hi = parse_numeric(pair[1])
    if lo is None or hi is None or lo > hi:
        return None
    return lo, hi


def _extract_raw_alert_fields(item: object) -> tuple[str, str, object, object] | None:
    if isinstance(item, AlertRule):
        return item.channel.strip(), item.op, item.value, item.value_max
    if not isinstance(item, Mapping):
        return None
    raw_channel: object = item.get("channel")
    op: object = item.get("op")
    if not isinstance(raw_channel, str) or not isinstance(op, str):
        return None
    raw_value: object = item.get("value")
    if raw_value is None and op in RANGE_ALERT_OPS:
        raw_value = item.get("min")
    raw_max: object = item.get("value_max")
    if raw_max is None:
        raw_max = item.get("max")
    return raw_channel.strip(), op, raw_value, raw_max


def sanitize_alerts(raw_list: object) -> tuple[AlertRule, ...]:
    """Keep structurally valid alert rules from a decoded JSON list."""
    if not isinstance(raw_list, (list, tuple)):
        return ()
    result: list[AlertRule] = []
    for item in raw_list:
        fields = _extract_raw_alert_fields(item)
        if fields is None:
            continue
        channel, op, raw_value, raw_max = fields
        if not channel or op not in ALERT_OPS or raw_value is None:
            continue
        if op in RANGE_ALERT_OPS:
            pair = _extract_range_strings(raw_value, raw_max)
            if pair is None:
                continue
            lo = parse_numeric(pair[0])
            hi = parse_numeric(pair[1])
            if lo is None or hi is None or lo > hi:
                continue
            result.append(AlertRule(channel=channel, op=op, value=pair[0], value_max=pair[1]))
            continue
        value = str(raw_value).strip()
        if not value:
            continue
        if op in _SINGLE_NUMERIC_ALERT_OPS and parse_numeric(value) is None:
            continue
        result.append(AlertRule(channel=channel, op=op, value=value))
    return tuple(result)


def _compare_numeric_alert(op: str, num: float, target: float) -> bool:
    if op == "<":
        return num < target
    if op == "<=":
        return num <= target
    if op == ">":
        return num > target
    return num >= target


def _eval_range_alert(rule: AlertRule, num: float | None) -> bool:
    bounds = _parse_range_bounds(rule)
    if num is None or bounds is None:
        return False
    lo, hi = bounds
    return (lo <= num <= hi) if rule.op == "between" else (num < lo or num > hi)


def eval_alert_rule(rule: AlertRule, raw: object) -> bool:
    """Evaluate one alert rule against a live or replayed channel value."""
    if raw is None or raw == "":
        return False
    num = parse_numeric(raw)
    if rule.op in RANGE_ALERT_OPS:
        return _eval_range_alert(rule, num)
    target = parse_numeric(rule.value)
    if rule.op in _SINGLE_NUMERIC_ALERT_OPS:
        return (
            num is not None and target is not None and _compare_numeric_alert(rule.op, num, target)
        )
    if num is not None and target is not None:
        equal = abs(num - target) < 1e-9
        return equal if rule.op == "==" else not equal
    left = str(raw).strip().lower()
    right = rule.value.strip().lower()
    return (left == right) if rule.op == "==" else (left != right)


def alert_rules_for(rules: Iterable[AlertRule], channel_key: str) -> tuple[AlertRule, ...]:
    """Return rules targeting channel_key directly or via wildcard '*'."""
    return tuple(rule for rule in rules if rule.channel in ("*", channel_key))


def is_channel_alerted(
    rules: Iterable[AlertRule],
    channel_key: str,
    raw: object,
    *,
    mode: str = DEFAULT_ALERT_MODE,
) -> bool:
    """Return True if applicable alert rules trigger for raw under ANY (OR) or ALL (AND)."""
    applicable = alert_rules_for(rules, channel_key)
    if not applicable:
        return False
    if sanitize_alert_mode(mode) == "all":
        return all(eval_alert_rule(rule, raw) for rule in applicable)
    return any(eval_alert_rule(rule, raw) for rule in applicable)


def _lookup_metric(source: Mapping[str, object] | Callable[[str], object], key: str) -> object:
    if callable(source):
        return source(key)
    return source.get(key)


def evaluate_alert_rules(
    rules: Iterable[AlertRule],
    values: Mapping[str, object] | Callable[[str], object],
    *,
    widget_channels: Sequence[str] = (),
    mode: str = DEFAULT_ALERT_MODE,
) -> bool:
    """Evaluate a widget's alert rule set under ANY (OR) or ALL (AND) match mode."""
    rule_list = tuple(rules)
    if not rule_list:
        return False

    if sanitize_alert_mode(mode) == "all":
        explicit = [rule for rule in rule_list if rule.channel != "*"]
        wildcards = [rule for rule in rule_list if rule.channel == "*"]
        if any(
            not eval_alert_rule(rule, _lookup_metric(values, rule.channel)) for rule in explicit
        ):
            return False
        if not wildcards:
            return True
        return any(
            all(eval_alert_rule(rule, _lookup_metric(values, key)) for rule in wildcards)
            for key in widget_channels
        )

    for rule in rule_list:
        targets = widget_channels if rule.channel == "*" else (rule.channel,)
        if any(eval_alert_rule(rule, _lookup_metric(values, key)) for key in targets):
            return True
    return False


def numeric_alert_thresholds(
    rules: Iterable[AlertRule], channel_key: str
) -> tuple[tuple[AlertRule, float], ...]:
    """Return (rule, threshold) pairs for numeric comparison and range rules."""
    thresholds: list[tuple[AlertRule, float]] = []
    for rule in alert_rules_for(rules, channel_key):
        if rule.op in RANGE_ALERT_OPS:
            bounds = _parse_range_bounds(rule)
            if bounds is not None:
                lo, hi = bounds
                thresholds.append((rule, lo))
                if hi != lo:
                    thresholds.append((rule, hi))
            continue
        if rule.op not in _SINGLE_NUMERIC_ALERT_OPS:
            continue
        num = parse_numeric(rule.value)
        if num is not None:
            thresholds.append((rule, num))
    return tuple(thresholds)


def format_alert_rule(rule: AlertRule, channel_label: str | None = None) -> str:
    """Format an AlertRule for display (e.g. 'AFR between 15.5..30' or '> 100')."""
    if rule.op in RANGE_ALERT_OPS:
        pair = _extract_range_strings(rule.value, rule.value_max)
        cond = f"{rule.op} {pair[0]}..{pair[1]}" if pair is not None else f"{rule.op} {rule.value}"
    else:
        cond = f"{rule.op} {rule.value}"
    return f"{channel_label} {cond}" if channel_label is not None else cond


def bank_part(key: str, label: str | None = None) -> tuple[str, int] | None:
    """Return (base_name, bank_1_or_2) when a channel belongs to bank 1 or 2."""
    for pattern, offset in _BANK_KEY_PATTERNS:
        match = pattern.fullmatch(key)
        if match is not None:
            return str(match.group(1)), int(match.group(2)) + offset
    if label is not None and label:
        stripped = label.strip()
        for pattern in _BANK_LABEL_PATTERNS:
            match = pattern.fullmatch(stripped)
            if match is not None:
                return str(match.group(1)).strip().lower(), int(match.group(2))
    return None


class _ColorGraph:
    """Adjacency and ordering builder for workspace trace coloring."""

    def __init__(self, catalog: _ColorCatalog) -> None:
        self.catalog = catalog
        self.neighbors: dict[str, set[str]] = {}
        self.visual_ids: set[str] = set()
        self.ordered_ids: list[str] = []
        self._seen: set[str] = set()

    def enqueue(self, key: str) -> None:
        if key and key not in self._seen:
            self._seen.add(key)
            self.ordered_ids.append(key)

    def adjacent(self, a: str, b: str) -> None:
        if not a or not b or a == b:
            return
        self.neighbors.setdefault(a, set()).add(b)
        self.neighbors.setdefault(b, set()).add(a)

    def sequence(self, ids: Iterable[str]) -> None:
        prev: str | None = None
        for item in ids:
            if prev is not None:
                self.adjacent(prev, item)
            prev = item

    def clique(self, ids: Sequence[str]) -> None:
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                self.adjacent(ids[i], ids[j])

    def connect_banks(self, ids: Iterable[str]) -> None:
        by_base: dict[str, list[str]] = {}
        for key in ids:
            part = bank_part(key, self.catalog.label_for(key))
            if part is not None:
                by_base.setdefault(part[0], []).append(key)
        for pair in by_base.values():
            self.clique(pair)

    def _add_plot_and_bar_widgets(self, tab_list: Sequence[Any]) -> None:
        for tab in tab_list:
            for widget in tab.widgets:
                if widget.type in ("plot", "bars"):
                    for key in widget.ids:
                        self.visual_ids.add(key)
                        self.enqueue(key)
                    self.clique(list(widget.ids))

    def _add_instrument_widgets(self, tab_list: Sequence[Any]) -> None:
        for tab in tab_list:
            instruments = sorted(
                (w for w in tab.widgets if w.type in ("instrument", "scale") and w.ids),
                key=lambda item: (item.y, item.x),
            )
            first_ids = [w.ids[0] for w in instruments]
            for key in first_ids:
                self.visual_ids.add(key)
                self.enqueue(key)
            self.sequence(first_ids)

    def add_tabs(self, tab_list: Sequence[Any]) -> None:
        self._add_plot_and_bar_widgets(tab_list)
        self._add_instrument_widgets(tab_list)
        for tab in tab_list:
            for widget in tab.widgets:
                if widget.type == "table":
                    self._add_table_widget(widget)
        catalog_keys = self.catalog.keys()
        for key in catalog_keys:
            self.enqueue(key)
        self.connect_banks(self.ordered_ids)

    def _add_table_widget(self, widget: Any) -> None:  # noqa: ANN401
        for key in widget.ids:
            self.enqueue(key)
        self.sequence(widget.ids)
        self.connect_banks(widget.ids)
        if widget.options.get("paired"):
            for bank_num in (1, 2):
                bank_ids = [
                    key
                    for key in widget.ids
                    if (part := bank_part(key, self.catalog.label_for(key))) is not None
                    and part[1] == bank_num
                ]
                self.sequence(bank_ids)


def _pick_palette_slot(
    neighbors: set[str],
    effective: Mapping[str, str],
    auto: Mapping[str, str],
    next_slot: int,
) -> int:
    counts: dict[str, int] = {}
    for other in neighbors:
        color = effective.get(other) or auto.get(other)
        if color is not None and color and color != "neutral":
            counts[color] = counts.get(color, 0) + 1
    palette_len = len(AUTO_TRACE_PALETTE)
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
    return best


def assign_workspace_colors(
    tabs: Iterable[Any],
    catalog: _ColorCatalog,
    *,
    color_mode: str = "significant",
    overrides: Mapping[str, str] | None = None,
) -> ColorAssignment:
    """Assign distinct trace colors minimizing collisions among neighboring signals."""
    mode = color_mode if color_mode in COLOR_MODES else "significant"
    graph = _ColorGraph(catalog)
    graph.add_tabs(list(tabs))

    effective: dict[str, str] = {}
    auto: dict[str, str] = {}
    for key, spec in (overrides or {}).items():
        normalized = normalize_color_spec(spec)
        if normalized is not None:
            effective[key] = normalized

    next_slot = 0
    palette_len = len(AUTO_TRACE_PALETTE)
    for key in graph.ordered_ids:
        should_color = (
            mode == "all"
            or (mode == "plots" and key in graph.visual_ids)
            or (mode == "significant" and (key in graph.visual_ids or catalog.is_significant(key)))
        )
        auto_spec = "neutral"
        if should_color:
            best = _pick_palette_slot(graph.neighbors.get(key, set()), effective, auto, next_slot)
            auto_spec = AUTO_TRACE_PALETTE[best]
            next_slot = (best + 1) % palette_len
        auto[key] = auto_spec
        if key not in effective:
            effective[key] = auto_spec

    return ColorAssignment(effective=effective, auto=auto)
