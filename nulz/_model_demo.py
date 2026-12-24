"""Universal synthetic multi-channel telemetry generator for demo and benchmarks."""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from nulz import units as dashboard_units
from nulz._model_core import SnapshotRecord

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.channels import ChannelCatalog

DEMO_CHANNEL_KEYS: tuple[str, ...] = (
    "engine_rpm",
    "vehicle_speed_kmh",
    "throttle_pct",
    "coolant_temp_c",
    "intake_air_temp_c",
    "engine_load_pct",
    "ignition_timing_deg",
    "afr",
    "stft_pct",
    "ltft_pct",
    "battery_v",
    "manifold_kpa",
    "oil_temp_c",
)

_DEMO_CHANNEL_UNITS: dict[str, str] = {
    "engine_rpm": "RPM",
    "vehicle_speed_kmh": "km/h",
    "throttle_pct": "%",
    "coolant_temp_c": "degC",
    "intake_air_temp_c": "degC",
    "engine_load_pct": "%",
    "ignition_timing_deg": "deg",
    "afr": "AFR",
    "stft_pct": "%",
    "ltft_pct": "%",
    "battery_v": "V",
    "manifold_kpa": "kPa",
    "oil_temp_c": "degC",
}

# Maps each universal demo channel to canonical STANDARD_SEMANTICS tags that
# receive projected values when a plugin or protocol catalog defines channels
# with those semantics. Primary tags precede secondary fallbacks so a direct
# semantic match always wins over a secondary mapping.
_DEMO_PRIMARY_SEMANTICS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("engine_rpm", ("engine_speed",)),
    ("vehicle_speed_kmh", ("vehicle_speed",)),
    ("throttle_pct", ("throttle_pos",)),
    ("coolant_temp_c", ("coolant_temp",)),
    ("intake_air_temp_c", ("intake_air_temp",)),
    ("engine_load_pct", ("engine_load",)),
    ("ignition_timing_deg", ("ignition_timing",)),
    ("afr", ("afr_b1", "afr_b2", "lambda_b1", "lambda_b2")),
    ("stft_pct", ("stft_b1", "stft_b2")),
    ("ltft_pct", ("ltft_b1", "ltft_b2")),
    ("battery_v", ("battery_voltage",)),
    ("manifold_kpa", ("manifold_pressure",)),
    ("oil_temp_c", ("oil_temp",)),
)

_DEMO_SECONDARY_SEMANTICS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("throttle_pct", ("accel_pedal_pos",)),
    ("afr", ("target_afr",)),
    ("stft_pct", ("total_fuel_trim_b1", "total_fuel_trim_b2")),
)

# Equivalence groups for units outside nulz.units affine conversion families.
_DIMENSIONLESS_EQUIV: dict[str, str] = {
    "rpm": "rpm",
    "1/min": "rpm",
    "rev/min": "rpm",
    "%": "pct",
    "pct": "pct",
    "percent": "pct",
    "v": "volt",
    "volt": "volt",
    "volts": "volt",
    "deg": "deg",
    "deg btdc": "deg",
    "deg crk": "deg",
    "\u00b0": "deg",
    "\u00b0btdc": "deg",
    "\u00b0 btdc": "deg",
}

# Tuple of (target_key, source_key, scale, offset, digits, sum_with_key)
_ProjectionStep = tuple[str, str, float, float, int, str | None]
_PROJECTION_CACHE: WeakKeyDictionary[ChannelCatalog, tuple[_ProjectionStep, ...]] = (
    WeakKeyDictionary()
)


def _unit_projection(src_unit: str, dst_unit: str) -> tuple[float, float] | None:
    """Return affine ``(scale, offset)`` mapping ``src_unit`` to ``dst_unit``, or None."""
    src_raw = " ".join(str(src_unit or "").strip().lower().split())
    dst_raw = " ".join(str(dst_unit or "").strip().lower().split())
    if not dst_raw or src_raw == dst_raw:
        return 1.0, 0.0
    conv = dashboard_units.conversion_between(src_unit, dst_unit)
    if conv is not None:
        return conv.scale, conv.offset
    src_eq = _DIMENSIONLESS_EQUIV.get(src_raw)
    dst_eq = _DIMENSIONLESS_EQUIV.get(dst_raw)
    if src_eq is not None and src_eq == dst_eq:
        return 1.0, 0.0
    return None


def _compile_projection_plan(catalog: ChannelCatalog) -> tuple[_ProjectionStep, ...]:
    cached = _PROJECTION_CACHE.get(catalog)
    if cached is not None:
        return cached

    claimed_targets: set[str] = set(DEMO_CHANNEL_KEYS)
    plan: list[_ProjectionStep] = []

    def _add_targets(
        pairs: tuple[tuple[str, tuple[str, ...]], ...],
        *,
        is_total_trim: bool = False,
    ) -> None:
        for src_key, sem_tags in pairs:
            src_unit = _DEMO_CHANNEL_UNITS.get(src_key, "")
            for tag in sem_tags:
                sum_key = (
                    "ltft_pct" if is_total_trim and tag.startswith("total_fuel_trim_") else None
                )
                for spec in catalog.by_semantic(tag):
                    if spec.key in claimed_targets or spec.is_virtual or not spec.numeric:
                        continue
                    dst_unit = spec.base_unit or spec.unit
                    affine = _unit_projection(src_unit, dst_unit)
                    if affine is None:
                        continue
                    claimed_targets.add(spec.key)
                    plan.append(
                        (
                            spec.key,
                            src_key,
                            affine[0],
                            affine[1],
                            max(0, min(6, int(spec.digits))),
                            sum_key,
                        )
                    )

    _add_targets(_DEMO_PRIMARY_SEMANTICS)
    _add_targets(_DEMO_SECONDARY_SEMANTICS, is_total_trim=True)

    compiled = tuple(plan)
    _PROJECTION_CACHE[catalog] = compiled
    return compiled


def project_demo_sample(
    base_values: Mapping[str, float],
    catalog: ChannelCatalog | None,
) -> dict[str, float]:
    """Project universal demo values onto semantically matching channels in ``catalog``.

    Preserves all universal keys from ``base_values`` and fans them out to any
    plugin or protocol channels carrying matching ``STANDARD_SEMANTICS`` tags
    whose base units are compatible (converting affine units such as AFR <->
    lambda or degC <-> degF and skipping incompatible unit families such as
    ``%`` -> ``ms``).
    """
    out = dict(base_values)
    if catalog is None:
        return out
    for target_key, src_key, scale, offset, digits, sum_key in _compile_projection_plan(catalog):
        raw_val = base_values.get(src_key)
        if raw_val is None:
            continue
        val = float(raw_val)
        if sum_key is not None:
            extra = base_values.get(sum_key)
            if extra is not None:
                val += float(extra)
        projected = val * scale + offset
        if math.isfinite(projected):
            out[target_key] = round(projected, digits)
    return out


class DemoGenerator:
    """Universal synthetic multi-channel engine telemetry generator for demo & benchmarks.

    Produces smooth, physically coherent pull/cruise/idle cycles across standard
    universal telemetry channels without any OEM or ECU-specific dependency.
    """

    def __init__(self, *, period_seconds: float = 24.0) -> None:
        self.period_seconds = max(4.0, float(period_seconds))
        self._elapsed: float = 0.0

    def reset(self) -> None:
        self._elapsed = 0.0

    def sample(
        self,
        elapsed_s: float,
        *,
        catalog: ChannelCatalog | None = None,
    ) -> dict[str, float]:
        """Generate one deterministic channel dictionary at ``elapsed_s`` seconds."""
        t = max(0.0, float(elapsed_s))
        cycle = t % self.period_seconds
        frac = cycle / self.period_seconds

        # Smooth 4-phase driving cycle: idle -> acceleration pull -> cruise -> decel
        if frac < 0.15:
            p = frac / 0.15
            throttle = 3.0 + 1.0 * math.sin(p * math.pi * 2.0)
            rpm = 780.0 + 35.0 * math.sin(t * 2.3)
            speed = 0.0
            load = 18.0 + 2.0 * math.sin(t * 1.7)
            afr = 14.7 + 0.12 * math.sin(t * 3.1)
            timing = 14.0 + 1.5 * math.sin(t * 1.9)
            manifold_kpa = 32.0 + 2.0 * math.sin(t * 2.0)
        elif frac < 0.55:
            p = (frac - 0.15) / 0.40
            smooth = 0.5 - 0.5 * math.cos(p * math.pi)
            throttle = 18.0 + 82.0 * min(1.0, p * 4.0)
            rpm = 1400.0 + 5400.0 * smooth + 180.0 * math.sin(p * math.pi * 3.0)
            speed = 155.0 * (p**1.15)
            load = 45.0 + 52.0 * min(1.0, p * 2.2)
            afr = 14.2 - 1.7 * min(1.0, p * 2.5) + 0.08 * math.sin(t * 5.0)
            timing = 28.0 - 9.0 * smooth + 1.0 * math.cos(t * 4.0)
            manifold_kpa = 52.0 + 48.0 * min(1.0, p * 2.8)
        elif frac < 0.80:
            p = (frac - 0.55) / 0.25
            throttle = 22.0 + 4.0 * math.sin(p * math.pi * 2.0)
            rpm = 2650.0 + 180.0 * math.sin(p * math.pi * 2.0)
            speed = 110.0 + 8.0 * math.sin(p * math.pi * 2.0)
            load = 34.0 + 5.0 * math.sin(p * math.pi * 2.0)
            afr = 14.7 + 0.15 * math.sin(t * 2.7)
            timing = 33.0 + 2.0 * math.sin(t * 1.4)
            manifold_kpa = 46.0 + 4.0 * math.sin(t * 1.6)
        else:
            p = (frac - 0.80) / 0.20
            decay = 0.5 + 0.5 * math.cos(p * math.pi)
            throttle = 2.0 + 14.0 * decay
            rpm = 780.0 + 1900.0 * decay
            speed = 110.0 * (decay**1.2)
            load = 14.0 + 20.0 * decay
            afr = 15.6 - 0.9 * (1.0 - decay)
            timing = 16.0 + 14.0 * decay
            manifold_kpa = 24.0 + 20.0 * decay

        coolant = 84.0 + 4.5 * (1.0 - math.exp(-t / 45.0)) + 0.8 * math.sin(t * 0.25)
        iat = 28.0 + 4.0 * math.sin(t * 0.18) + (load / 100.0) * 3.5
        oil_temp = 88.0 + 8.0 * (1.0 - math.exp(-t / 60.0)) + 1.5 * (rpm / 7000.0)
        stft = 1.8 * math.sin(t * 0.9) - 0.6 * math.cos(t * 2.1)
        ltft = -0.8 + 0.3 * math.sin(t * 0.12)
        battery = 14.15 + 0.12 * math.sin(t * 0.7) - 0.08 * (1.0 if rpm < 900.0 else 0.0)

        base = {
            "engine_rpm": round(rpm, 1),
            "vehicle_speed_kmh": round(max(0.0, speed), 2),
            "throttle_pct": round(max(0.0, min(100.0, throttle)), 2),
            "coolant_temp_c": round(coolant, 2),
            "intake_air_temp_c": round(iat, 2),
            "engine_load_pct": round(max(0.0, min(100.0, load)), 2),
            "ignition_timing_deg": round(timing, 2),
            "afr": round(afr, 3),
            "stft_pct": round(stft, 2),
            "ltft_pct": round(ltft, 2),
            "battery_v": round(battery, 3),
            "manifold_kpa": round(manifold_kpa, 2),
            "oil_temp_c": round(oil_temp, 2),
        }
        return project_demo_sample(base, catalog) if catalog is not None else base

    def next_snapshot(
        self,
        *,
        timestamp: float | None = None,
        received_monotonic: float | None = None,
        catalog: ChannelCatalog | None = None,
    ) -> SnapshotRecord:
        ts = self._elapsed if timestamp is None else float(timestamp)
        mono = time.monotonic() if received_monotonic is None else float(received_monotonic)
        return SnapshotRecord(
            timestamp=ts,
            values=self.sample(ts, catalog=catalog),
            received_monotonic=mono,
            decoded=True,
        )

    def step(
        self,
        dt: float = 0.02,
        *,
        received_monotonic: float | None = None,
        catalog: ChannelCatalog | None = None,
    ) -> SnapshotRecord:
        self._elapsed += max(0.0, float(dt))
        return self.next_snapshot(
            timestamp=self._elapsed,
            received_monotonic=received_monotonic,
            catalog=catalog,
        )
