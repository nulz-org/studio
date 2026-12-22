"""Universal synthetic multi-channel telemetry generator for demo and benchmarks."""

from __future__ import annotations

import math
import time

from nulz._model_core import SnapshotRecord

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

    def sample(self, elapsed_s: float) -> dict[str, float]:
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

        return {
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

    def next_snapshot(
        self,
        *,
        timestamp: float | None = None,
        received_monotonic: float | None = None,
    ) -> SnapshotRecord:
        ts = self._elapsed if timestamp is None else float(timestamp)
        mono = time.monotonic() if received_monotonic is None else float(received_monotonic)
        return SnapshotRecord(
            timestamp=ts,
            values=self.sample(ts),
            received_monotonic=mono,
            decoded=True,
        )

    def step(
        self,
        dt: float = 0.02,
        *,
        received_monotonic: float | None = None,
    ) -> SnapshotRecord:
        self._elapsed += max(0.0, float(dt))
        return self.next_snapshot(
            timestamp=self._elapsed,
            received_monotonic=received_monotonic,
        )
