"""Widget alert rule contracts and workspace color spec validation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from nulz_telemetry.codecs import parse_numeric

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


__all__ = [
    "ALERT_MODES",
    "ALERT_OPS",
    "AUTO_TRACE_PALETTE",
    "COLOR_MODES",
    "COLOR_PRESETS",
    "COLOR_TOKEN_SET",
    "DEFAULT_ALERT_MODE",
    "HEX_COLOR_RE",
    "NUMERIC_ALERT_OPS",
    "RANGE_ALERT_OPS",
    "AlertRule",
    "_extract_range_strings",
    "is_valid_color_spec",
    "normalize_color_spec",
    "sanitize_alert_mode",
    "sanitize_alerts",
]
