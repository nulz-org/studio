"""Toolkit-free event detection, manual markers, and sidecar persistence.

Events capture both user-triggered manual markers (``Manual``) and
deterministic transitions detected by plugin-registered ``EventRule`` detectors
(such as ``Alert``, ``Threshold``, or custom domain kinds). Manual markers
written during live capture are stored natively inside ``.mlg`` files as MLVLG
v2 type-1 marker blocks. A ``<stem>.events.json`` sidecar is created lazily
only for replay-time manual annotations and marker renames, keeping raw log
files immutable.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from nulz._events_timeseries import (
    DEFAULT_HISTORY_MAX_SAMPLES,
    DEFAULT_HISTORY_WINDOW_SECONDS,
    GAP_THRESHOLD_SECONDS,
    ChannelStats,
    SeriesWindow,
    SparklineData,
    TimeSeriesBuffer,
    _snap_bin_dt,
    compute_stats,
    decimate_minmax,
    decimate_minmax_anchored,
    decimate_minmax_by_bin,
    decimate_minmax_values,
    detect_gaps,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nulz.plugins.api import EventRule, EventRuleRegistry

SIDECAR_VERSION = 1
EVENT_KINDS: tuple[str, ...] = ("Manual", "Alert", "Threshold")

__all__ = [
    "DEFAULT_HISTORY_MAX_SAMPLES",
    "DEFAULT_HISTORY_WINDOW_SECONDS",
    "EVENT_KINDS",
    "GAP_THRESHOLD_SECONDS",
    "SIDECAR_VERSION",
    "ChannelStats",
    "EventDetector",
    "EventRecord",
    "SeriesWindow",
    "SparklineData",
    "TimeSeriesBuffer",
    "_snap_bin_dt",
    "compute_stats",
    "decimate_minmax",
    "decimate_minmax_anchored",
    "decimate_minmax_by_bin",
    "decimate_minmax_values",
    "detect_gaps",
    "load_sidecar",
    "marker_key",
    "merge_events",
    "save_sidecar",
    "sidecar_path",
]


@dataclass(frozen=True, slots=True)
class EventRecord:
    """One timestamped event or manual marker on a recording timeline."""

    time: float
    kind: str
    label: str
    source: str = "auto"
    original_label: str | None = None

    @property
    def is_manual(self) -> bool:
        return self.kind == "Manual"

    @property
    def rename_key(self) -> str:
        base = self.original_label if self.original_label is not None else self.label
        return marker_key(self.time, base)


def marker_key(time_s: float, label: str) -> str:
    """Deterministic key identifying an MLG or sidecar marker for renames."""
    return f"{round(float(time_s), 3):.3f}:{label}"


def sidecar_path(recording_path: Path) -> Path:
    """Return ``<stem>.events.json`` beside a recording path."""
    path = Path(recording_path)
    return path.with_suffix(".events.json")


def _finite_nonneg(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        return None
    return numeric


def _parse_sidecar_markers(raw_markers: object) -> list[EventRecord]:
    if not isinstance(raw_markers, list):
        return []
    markers: list[EventRecord] = []
    for entry in raw_markers:
        if not isinstance(entry, dict):
            continue
        timestamp = _finite_nonneg(entry.get("time"))
        label = entry.get("label")
        if timestamp is None or not isinstance(label, str) or not label.strip():
            continue
        clean_label = label.strip()
        markers.append(
            EventRecord(
                time=timestamp,
                kind="Manual",
                label=clean_label,
                source="sidecar",
                original_label=clean_label,
            )
        )
    markers.sort(key=lambda item: item.time)
    return markers


def _parse_sidecar_renames(raw_renames: object) -> dict[str, str]:
    if not isinstance(raw_renames, dict):
        return {}
    return {
        key: value.strip()
        for key, value in raw_renames.items()
        if isinstance(key, str) and isinstance(value, str) and value.strip()
    }


def load_sidecar(path: Path) -> tuple[tuple[EventRecord, ...], dict[str, str]]:
    """Read manual markers and marker renames from ``<stem>.events.json``.

    Missing or unreadable sidecars return empty structures so replay never
    fails because of optional metadata.
    """
    sidecar = sidecar_path(path) if Path(path).suffix.lower() != ".json" else Path(path)
    if not sidecar.is_file():
        return (), {}
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return (), {}
    if not isinstance(raw, dict):
        return (), {}
    markers = _parse_sidecar_markers(raw.get("markers", ()))
    renames = _parse_sidecar_renames(raw.get("renames", {}))
    return tuple(markers), renames


def save_sidecar(
    path: Path,
    markers: Sequence[EventRecord],
    renames: Mapping[str, str] | None = None,
) -> Path:
    """Atomically write ``<stem>.events.json`` beside ``path``."""
    sidecar = sidecar_path(path) if Path(path).suffix.lower() != ".json" else Path(path)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    manual_rows = [
        {"time": round(float(item.time), 6), "label": item.label}
        for item in sorted(markers, key=lambda record: record.time)
        if item.kind == "Manual"
    ]
    clean_renames = {
        str(k): str(v).strip() for k, v in (renames or {}).items() if str(k) and str(v).strip()
    }
    payload = {
        "version": SIDECAR_VERSION,
        "markers": manual_rows,
        "renames": clean_renames,
    }
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{sidecar.name}.",
        suffix=".tmp",
        dir=sidecar.parent,
    )
    temporary = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(sidecar)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return sidecar


def merge_events(
    *,
    mlg_markers: Sequence[EventRecord] = (),
    sidecar_markers: Sequence[EventRecord] = (),
    auto_events: Sequence[EventRecord] = (),
    renames: Mapping[str, str] | None = None,
) -> tuple[EventRecord, ...]:
    """Combine MLG markers, sidecar markers, and auto-events with renames applied.

    Duplicate manual markers (same rounded time within 10 ms and same label,
    e.g. when a recording wrote both an MLG marker and a paired sidecar) are
    deduplicated in favor of the native MLG marker.
    """
    rename_map = dict(renames or {})
    merged: list[EventRecord] = []
    seen_manual: list[tuple[float, str]] = []

    for item in mlg_markers:
        base = item.original_label if item.original_label is not None else item.label
        key = marker_key(item.time, base)
        label = rename_map.get(key, item.label)
        merged.append(
            EventRecord(
                time=item.time,
                kind="Manual",
                label=label,
                source="mlg",
                original_label=base,
            )
        )
        seen_manual.append((item.time, base))

    for item in sidecar_markers:
        base = item.original_label if item.original_label is not None else item.label
        duplicate = any(
            abs(existing_t - item.time) <= 0.015 and existing_label == base
            for existing_t, existing_label in seen_manual
        )
        if duplicate:
            continue
        key = marker_key(item.time, base)
        label = rename_map.get(key, item.label)
        merged.append(
            EventRecord(
                time=item.time,
                kind="Manual",
                label=label,
                source="sidecar",
                original_label=base,
            )
        )
        seen_manual.append((item.time, base))

    merged.extend(auto_events)
    merged.sort(key=lambda item: (item.time, 0 if item.is_manual else 1, item.kind, item.label))
    return tuple(merged)


class EventDetector:
    """Protocol-agnostic detector executing plugin-registered ``EventRule`` instances."""

    def __init__(
        self,
        *,
        rules: Sequence[EventRule] | None = None,
        rule_registry: EventRuleRegistry | None = None,
    ) -> None:
        if rules is not None:
            self._rules: tuple[EventRule, ...] = tuple(rules)
        elif rule_registry is not None:
            self._rules = tuple(rule_registry.create_rules())
        else:
            from nulz.plugins import default_plugin_host  # noqa: PLC0415

            self._rules = tuple(default_plugin_host().event_rules.create_rules())

    @property
    def rules(self) -> tuple[EventRule, ...]:
        return self._rules

    def reset(self) -> None:
        for rule in self._rules:
            rule.reset()

    def observe(self, time_s: float, model: object) -> tuple[EventRecord, ...]:
        """Inspect current decoded model state at ``time_s`` and return new events."""
        if not math.isfinite(time_s) or time_s < 0.0 or not hasattr(model, "value"):
            return ()
        produced: list[EventRecord] = []
        for rule in self._rules:
            events = rule.observe(time_s, model)
            if events:
                produced.extend(events)
        return tuple(produced)
