"""Universal hero cards, panel layouts, and channel descriptions."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from nulz.descriptions import DESCRIPTIONS, describe

if TYPE_CHECKING:
    from collections.abc import Mapping


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    unit: str = ""
    digits: int = 1
    hexadecimal: bool = False


HERO: tuple[Metric, ...] = (
    Metric("engine_rpm", "ENGINE SPEED", "RPM", 0),
    Metric("vehicle_speed_kmh", "VEHICLE SPEED", "km/h", 1),
    Metric("throttle_pct", "THROTTLE", "%", 1),
    Metric("engine_load_pct", "ENGINE LOAD", "%", 1),
    Metric("ignition_timing_deg", "IGNITION TIMING", "deg", 1),
    Metric("afr", "AFR", "AFR", 2),
    Metric("coolant_temp_c", "COOLANT", "degC", 0),
    Metric("manifold_kpa", "MANIFOLD MAP", "kPa", 1),
    Metric("intake_air_temp_c", "INTAKE AIR", "degC", 0),
    Metric("battery_v", "BATTERY", "V", 2),
    Metric("oil_temp_c", "OIL TEMP", "degC", 0),
    Metric("zero_to_100_s", "0-100 KM/H", "s", 2),
    Metric("hundred_to_200_s", "100-200 KM/H", "s", 2),
)

OPTIONAL_HERO_KEYS = frozenset(
    {
        "manifold_kpa",
        "intake_air_temp_c",
        "battery_v",
        "oil_temp_c",
        "zero_to_100_s",
        "hundred_to_200_s",
    }
)

TABS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Overview",
        (
            "Engine & Load",
            "Fuel & Air",
            "Temperatures & Supply",
            "Performance",
        ),
    ),
)

PANEL_METRICS: dict[str, tuple[Metric, ...]] = {
    "Engine & Load": (
        Metric("engine_rpm", "Engine speed", "RPM", 0),
        Metric("vehicle_speed_kmh", "Vehicle speed", "km/h", 1),
        Metric("throttle_pct", "Throttle position", "%", 1),
        Metric("engine_load_pct", "Engine load", "%", 1),
        Metric("ignition_timing_deg", "Ignition timing", "deg", 1),
    ),
    "Fuel & Air": (
        Metric("afr", "Air-fuel ratio", "AFR", 2),
        Metric("stft_pct", "Short-term fuel trim", "%", 2),
        Metric("ltft_pct", "Long-term fuel trim", "%", 2),
        Metric("manifold_kpa", "Manifold pressure", "kPa", 1),
    ),
    "Temperatures & Supply": (
        Metric("coolant_temp_c", "Coolant temperature", "degC", 1),
        Metric("intake_air_temp_c", "Intake air temperature", "degC", 1),
        Metric("oil_temp_c", "Oil temperature", "degC", 1),
        Metric("battery_v", "Battery voltage", "V", 2),
    ),
    "Performance": (
        Metric("zero_to_100_s", "0-100 km/h", "s", 2),
        Metric("hundred_to_200_s", "100-200 km/h", "s", 2),
    ),
}


@dataclass(frozen=True)
class Presentation:
    tabs: tuple[tuple[str, tuple[tuple[str, tuple[Metric, ...]], ...]], ...]
    hero: tuple[Metric, ...]
    descriptions: dict[str, str]

    @property
    def default_hero(self) -> tuple[str, ...]:
        return tuple(metric.key for metric in self.hero if metric.key not in OPTIONAL_HERO_KEYS)

    def describe(self, key: str) -> str:
        return self.descriptions.get(key) or describe(key)


def build(
    extra_descriptions: Mapping[str, str] | None = None,
) -> Presentation:
    """Build the default universal telemetry presentation."""
    tabs = tuple(
        (
            tab_name,
            tuple(
                (panel_title, PANEL_METRICS.get(panel_title, ())) for panel_title in panel_titles
            ),
        )
        for tab_name, panel_titles in TABS
    )
    merged_descriptions = dict(DESCRIPTIONS)
    if extra_descriptions is not None:
        for k, v in extra_descriptions.items():
            if k and v:
                merged_descriptions[str(k)] = str(v)
    return Presentation(tabs=tabs, hero=HERO, descriptions=merged_descriptions)


@lru_cache(maxsize=1)
def default() -> Presentation:
    return build()


__all__ = [
    "HERO",
    "OPTIONAL_HERO_KEYS",
    "PANEL_METRICS",
    "TABS",
    "Metric",
    "Presentation",
    "build",
    "default",
]
