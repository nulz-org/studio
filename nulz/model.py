"""Universal toolkit-free telemetry data model, frame clock, statistics, and demo generator."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import time
from typing import Any, Callable, Mapping, Sequence

from nulz.acceleration import AccelerationTimer


DEFAULT_BITRATE = 500_000
FRAME_CLOCK_TOLERANCE_SECONDS = 1.0
RATE_WINDOW_SECONDS = 2.0
BASE_TICK_SECONDS = 0.01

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


def _finite(value: Any) -> bool:
    """Return True if ``value`` is a finite int or float (excluding bool)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    return False


def _trim_window(
    times: deque[float],
    now: float,
    window: float = RATE_WINDOW_SECONDS,
) -> None:
    """Drop timestamps older than ``now - window`` from the left of ``times``."""
    cutoff = float(now) - float(window)
    while times and times[0] < cutoff:
        times.popleft()


def _window_rate(
    times: deque[float],
    now: float,
    window: float = RATE_WINDOW_SECONDS,
) -> float:
    """Return the rolling event frequency in Hz over ``window`` seconds."""
    _trim_window(times, now, window)
    count = len(times)
    if count <= 0:
        return 0.0
    if count == 1:
        span = max(0.25, min(float(window), float(now) - times[0]))
        return 1.0 / span if span > 0.0 else 0.0
    span = float(now) - times[0]
    effective = max(span, min(float(window), 0.25))
    return (count - 1) / effective if effective > 0.0 else 0.0


@dataclass(frozen=True, slots=True)
class FrameRecord:
    """One captured or replayed CAN frame."""

    arbitration_id: int
    data: bytes
    timestamp: float | None = None
    received_monotonic: float | None = None
    is_extended_id: bool = False
    is_remote_frame: bool = False
    is_error_frame: bool = False
    dlc: int | None = None
    recording_started: float | None = None
    recording_elapsed: float | None = None


@dataclass(frozen=True, slots=True)
class SnapshotRecord:
    """One decoded telemetry snapshot row (from replay, demo, or protocol poll)."""

    timestamp: float
    values: Mapping[str, Any]
    received_monotonic: float | None = None
    logparam_values: Mapping[str, Any] | None = None
    decoded: bool = False


class FrameClock:
    """Monotonic recording clock that preserves driver timestamps when consistent."""

    def __init__(self, started: float) -> None:
        self.started = float(started)
        self._source_origin: float | None = None
        self._last_elapsed: float = 0.0

    def elapsed(
        self,
        frame: FrameRecord,
        received_monotonic: float | None = None,
    ) -> float | None:
        """Return non-decreasing elapsed seconds since ``started``, or None if prior."""
        recv = (
            float(received_monotonic)
            if received_monotonic is not None
            else (
                float(frame.received_monotonic)
                if frame.received_monotonic is not None
                else None
            )
        )
        if recv is not None:
            mono_elapsed = recv - self.started
            if mono_elapsed < 0.0:
                return None
        else:
            mono_elapsed = None

        src_ts = frame.timestamp
        chosen: float | None = None
        if src_ts is not None and _finite(src_ts):
            ts_val = float(src_ts)
            if self._source_origin is None:
                if mono_elapsed is not None:
                    self._source_origin = ts_val - mono_elapsed
                else:
                    self._source_origin = ts_val
            src_elapsed = ts_val - self._source_origin
            if mono_elapsed is None:
                chosen = max(0.0, src_elapsed)
            elif abs(src_elapsed - mono_elapsed) <= FRAME_CLOCK_TOLERANCE_SECONDS:
                chosen = max(0.0, src_elapsed)
            else:
                self._source_origin = ts_val - mono_elapsed
                chosen = max(0.0, mono_elapsed)
        elif mono_elapsed is not None:
            chosen = max(0.0, mono_elapsed)
        else:
            chosen = self._last_elapsed

        if chosen < self._last_elapsed:
            chosen = self._last_elapsed
        else:
            self._last_elapsed = chosen
        return chosen


@dataclass(frozen=True)
class LiveStats:
    """Rolling telemetry throughput and stream health counters."""

    snapshot_hz: float = 0.0
    telemetry_frame_hz: float = 0.0
    completed_groups: int = 0
    missed_snapshots: int = 0
    unexpected_tick_steps: int = 0
    producer_restarts: int = 0
    incomplete_groups: int = 0
    malformed_frames: int = 0
    schema_mismatches: int = 0
    error_frames: int = 0
    last_snapshot_age: float | None = None


class DriveObserver:
    """Universal drive-metrics observer wrapping ``AccelerationTimer``."""

    def __init__(
        self,
        ranges: Sequence[tuple[float, float]] | None = None,
    ) -> None:
        self.acceleration = AccelerationTimer(ranges)

    def clone(self) -> DriveObserver:
        copy_obj = DriveObserver.__new__(DriveObserver)
        copy_obj.acceleration = self.acceleration.clone()
        return copy_obj

    def reset(self) -> None:
        self.acceleration = AccelerationTimer(self.acceleration.ranges)

    def update_speed(self, time_s: float, speed_kmh: float) -> None:
        if _finite(time_s) and _finite(speed_kmh):
            self.acceleration.speed(float(time_s), float(speed_kmh))

    def derived_values(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for run in self.acceleration.runs:
            result = run.last
            if result is None:
                continue
            if run.name == "0-100":
                out["zero_to_100_s"] = result.seconds
            elif run.name == "100-200":
                out["hundred_to_200_s"] = result.seconds
        return out


class TelemetryModel:
    """Universal toolkit-free telemetry state model.

    Holds decoded channel values from plugin CAN frame decoders, diagnostic
    protocol sessions (OBD-II, UDS, or OEM plugins), external sensors, and
    log replay snapshots, alongside acceleration timing and rate statistics.
    """

    def __init__(
        self,
        *,
        can_decoders: Any = None,
        acceleration_ranges: Sequence[tuple[float, float]] | None = None,
    ) -> None:
        self.can_decoders = can_decoders
        self.values: dict[str, Any] = {}
        self.raw: dict[str, Any] = {}
        self.external_values: dict[str, float] = {}
        self.external_updated_at: dict[str, float] = {}
        self.protocol_values: dict[str, Any] = {}
        self.protocol_updated_at: dict[str, float] = {}
        self.logparam_values: dict[str, Any] = {}
        self.clock: FrameClock | None = None
        self.drive = DriveObserver(acceleration_ranges)

        self._snapshot_times: deque[float] = deque()
        self._frame_times: deque[float] = deque()
        self._last_snapshot_monotonic: float | None = None
        self._last_sample_timestamp: float | None = None
        self._completed_groups: int = 0
        self._missed_snapshots: int = 0
        self._unexpected_tick_steps: int = 0
        self._producer_restarts: int = 0
        self._incomplete_groups: int = 0
        self._malformed_frames: int = 0
        self._schema_mismatches: int = 0
        self._error_frames: int = 0

    @property
    def acceleration(self) -> AccelerationTimer:
        return self.drive.acceleration

    @property
    def last_snapshot_monotonic(self) -> float | None:
        return self._last_snapshot_monotonic

    @property
    def last_sample_timestamp(self) -> float | None:
        return self._last_sample_timestamp

    def reset(self) -> None:
        """Clear all channel values, counters, and drive timers."""
        self.values.clear()
        self.raw.clear()
        self.external_values.clear()
        self.external_updated_at.clear()
        self.protocol_values.clear()
        self.protocol_updated_at.clear()
        self.logparam_values.clear()
        self.drive.reset()
        self._snapshot_times.clear()
        self._frame_times.clear()
        self._last_snapshot_monotonic = None
        self._last_sample_timestamp = None
        self._completed_groups = 0
        self._missed_snapshots = 0
        self._unexpected_tick_steps = 0
        self._producer_restarts = 0
        self._incomplete_groups = 0
        self._malformed_frames = 0
        self._schema_mismatches = 0
        self._error_frames = 0
        reset_all = getattr(self.can_decoders, "reset_all", None)
        if callable(reset_all):
            try:
                reset_all()
            except Exception:
                pass

    def clone(self) -> TelemetryModel:
        """Return a fast copy suitable for replay checkpoints."""
        copy_obj = TelemetryModel.__new__(TelemetryModel)
        copy_obj.can_decoders = self.can_decoders
        copy_obj.values = dict(self.values)
        copy_obj.raw = dict(self.raw)
        copy_obj.external_values = dict(self.external_values)
        copy_obj.external_updated_at = dict(self.external_updated_at)
        copy_obj.protocol_values = dict(self.protocol_values)
        copy_obj.protocol_updated_at = dict(self.protocol_updated_at)
        copy_obj.logparam_values = dict(self.logparam_values)
        copy_obj.clock = self.clock
        copy_obj.drive = self.drive.clone()
        copy_obj._snapshot_times = deque(self._snapshot_times)
        copy_obj._frame_times = deque(self._frame_times)
        copy_obj._last_snapshot_monotonic = self._last_snapshot_monotonic
        copy_obj._last_sample_timestamp = self._last_sample_timestamp
        copy_obj._completed_groups = self._completed_groups
        copy_obj._missed_snapshots = self._missed_snapshots
        copy_obj._unexpected_tick_steps = self._unexpected_tick_steps
        copy_obj._producer_restarts = self._producer_restarts
        copy_obj._incomplete_groups = self._incomplete_groups
        copy_obj._malformed_frames = self._malformed_frames
        copy_obj._schema_mismatches = self._schema_mismatches
        copy_obj._error_frames = self._error_frames
        return copy_obj

    def _decode_can_frame(
        self,
        frame: FrameRecord,
        timestamp: float,
    ) -> Mapping[str, Any] | None:
        decoders = self.can_decoders
        if decoders is None:
            return None
        decode_fn = getattr(decoders, "decode_frame", None)
        if callable(decode_fn):
            return decode_fn(
                frame.arbitration_id,
                frame.data,
                is_extended_id=frame.is_extended_id,
                timestamp=timestamp,
            )
        if callable(decoders):
            return decoders(
                frame.arbitration_id,
                frame.data,
                is_extended_id=frame.is_extended_id,
                timestamp=timestamp,
            )
        return None

    def _update_drive_from_values(
        self,
        mapping: Mapping[str, Any],
        timestamp: float,
    ) -> None:
        speed = mapping.get("vehicle_speed_kmh")
        if speed is None:
            speed = mapping.get("speed_kmh")
        if speed is not None and _finite(speed):
            self.drive.update_speed(timestamp, float(speed))
            derived = self.drive.derived_values()
            if derived:
                self.values.update(derived)

    def _record_snapshot_arrival(
        self,
        mono: float,
        timestamp: float | None = None,
    ) -> None:
        self._completed_groups += 1
        self._last_snapshot_monotonic = mono
        if timestamp is not None and _finite(timestamp):
            self._last_sample_timestamp = float(timestamp)
        self._snapshot_times.append(mono)
        _trim_window(self._snapshot_times, mono)

    def ingest_frame(
        self,
        frame: FrameRecord,
        *,
        now: float | None = None,
    ) -> bool:
        """Ingest one raw CAN frame and dispatch it through registered decoders."""
        mono = (
            float(now)
            if now is not None
            else (
                float(frame.received_monotonic)
                if frame.received_monotonic is not None
                else time.monotonic()
            )
        )
        if frame.is_error_frame:
            self._error_frames += 1
            return False

        self._frame_times.append(mono)
        _trim_window(self._frame_times, mono)

        sample_ts = (
            float(frame.recording_elapsed)
            if frame.recording_elapsed is not None
            else (
                float(frame.timestamp)
                if frame.timestamp is not None and _finite(frame.timestamp)
                else mono
            )
        )
        decoded = self._decode_can_frame(frame, sample_ts)
        if not decoded:
            return False

        updated = False
        for key, val in decoded.items():
            if not key:
                continue
            self.values[str(key)] = val
            if _finite(val):
                self.raw[str(key)] = float(val)
            updated = True
        if updated:
            self._update_drive_from_values(decoded, sample_ts)
            self._record_snapshot_arrival(mono, sample_ts)
        return updated

    def ingest_protocol_sample(
        self,
        values: Mapping[str, Any],
        *,
        timestamp: float | None = None,
        received_monotonic: float | None = None,
        logparam_values: Mapping[str, Any] | None = None,
    ) -> bool:
        """Ingest decoded values from an active diagnostic protocol session."""
        if not values:
            return False
        mono = (
            float(received_monotonic)
            if received_monotonic is not None
            else time.monotonic()
        )
        sample_ts = (
            float(timestamp)
            if timestamp is not None and _finite(timestamp)
            else mono
        )
        updated = False
        for key, val in values.items():
            if not key:
                continue
            k = str(key)
            self.protocol_values[k] = val
            self.protocol_updated_at[k] = mono
            self.values[k] = val
            if _finite(val):
                self.raw[k] = float(val)
            updated = True
        if logparam_values:
            for lp_key, lp_val in logparam_values.items():
                if lp_key:
                    self.logparam_values[str(lp_key)] = lp_val
        if updated:
            self._update_drive_from_values(values, sample_ts)
            self._record_snapshot_arrival(mono, sample_ts)
        return updated

    def ingest_external_sample(
        self,
        values: Mapping[str, Any],
        *,
        source_id: str = "",
        timestamp: float | None = None,
        received_monotonic: float | None = None,
    ) -> bool:
        """Ingest numeric measurements from an auxiliary external sensor."""
        del source_id
        if not values:
            return False
        mono = (
            float(received_monotonic)
            if received_monotonic is not None
            else time.monotonic()
        )
        sample_ts = (
            float(timestamp)
            if timestamp is not None and _finite(timestamp)
            else mono
        )
        updated = False
        for key, val in values.items():
            if not key:
                continue
            k = str(key)
            if _finite(val):
                fval = float(val)
                self.external_values[k] = fval
                self.external_updated_at[k] = mono
                self.values[k] = fval
                self.raw[k] = fval
                updated = True
            else:
                self.values[k] = val
                self.external_updated_at[k] = mono
                updated = True
        if updated:
            self._update_drive_from_values(values, sample_ts)
            self._record_snapshot_arrival(mono, sample_ts)
        return updated

    def ingest_snapshot(
        self,
        snapshot: SnapshotRecord,
        *,
        now: float | None = None,
    ) -> bool:
        """Ingest one complete telemetry snapshot (replay or demo)."""
        mono = (
            float(now)
            if now is not None
            else (
                float(snapshot.received_monotonic)
                if snapshot.received_monotonic is not None
                else float(snapshot.timestamp)
            )
        )
        sample_ts = float(snapshot.timestamp)
        if not snapshot.values:
            return False
        for key, val in snapshot.values.items():
            if not key:
                continue
            k = str(key)
            self.values[k] = val
            if _finite(val):
                self.raw[k] = float(val)
        if snapshot.logparam_values:
            for lp_key, lp_val in snapshot.logparam_values.items():
                if lp_key:
                    self.logparam_values[str(lp_key)] = lp_val
        self._update_drive_from_values(snapshot.values, sample_ts)
        self._record_snapshot_arrival(mono, sample_ts)
        return True

    def clear_external_values(self, keys: Sequence[str] | set[str] | None = None) -> bool:
        """Clear all or selected external sensor values."""
        changed = False
        if keys is None:
            for k in list(self.external_values):
                self.values.pop(k, None)
                self.raw.pop(k, None)
            if self.external_values or self.external_updated_at:
                self.external_values.clear()
                self.external_updated_at.clear()
                changed = True
            return changed
        for key in keys:
            if key in self.external_values:
                del self.external_values[key]
                self.values.pop(key, None)
                self.raw.pop(key, None)
                changed = True
            if key in self.external_updated_at:
                del self.external_updated_at[key]
                changed = True
        return changed

    def clear_protocol_values(
        self,
        keys: Sequence[str] | set[str] | None = None,
        *,
        logparams: Sequence[str] | set[str] | None = None,
    ) -> bool:
        """Clear all or selected diagnostic protocol values."""
        changed = False
        if keys is None:
            for k in list(self.protocol_values):
                self.values.pop(k, None)
                self.raw.pop(k, None)
            if self.protocol_values or self.protocol_updated_at or self.logparam_values:
                self.protocol_values.clear()
                self.protocol_updated_at.clear()
                self.logparam_values.clear()
                changed = True
            return changed
        for key in keys:
            if key in self.protocol_values:
                del self.protocol_values[key]
                self.values.pop(key, None)
                self.raw.pop(key, None)
                changed = True
            if key in self.protocol_updated_at:
                del self.protocol_updated_at[key]
                changed = True
        if logparams is not None:
            for lp in logparams:
                if lp in self.logparam_values:
                    del self.logparam_values[lp]
                    changed = True
        return changed

    def field_age(self, key: str, now: float | None = None) -> float | None:
        """Return seconds since ``key`` was last updated, or None if unknown."""
        current = time.monotonic() if now is None else float(now)
        ts = self.external_updated_at.get(key)
        if ts is None:
            ts = self.protocol_updated_at.get(key)
        if ts is None:
            ts = self._last_snapshot_monotonic if key in self.values else None
        if ts is None:
            return None
        return max(0.0, current - ts)

    def value(self, key: str, default: Any = None) -> Any:
        """Look up the latest value for ``key`` across all model layers."""
        if not key:
            return default
        if key in self.values:
            return self.values[key]
        if key in self.protocol_values:
            return self.protocol_values[key]
        if key in self.external_values:
            return self.external_values[key]
        if key in self.raw:
            return self.raw[key]
        if key in self.logparam_values:
            return self.logparam_values[key]
        if key == "rpm" and "engine_rpm" in self.values:
            return self.values["engine_rpm"]
        if key == "engine_rpm" and "rpm" in self.values:
            return self.values["rpm"]
        if key == "coolant" and "coolant_temp_c" in self.values:
            return self.values["coolant_temp_c"]
        if key == "coolant_temp_c" and "coolant" in self.values:
            return self.values["coolant"]
        if key in ("zero_to_100_s", "hundred_to_200_s"):
            derived = self.drive.derived_values()
            if key in derived:
                return derived[key]
        return default

    def numeric_values(self) -> dict[str, float]:
        """Return a flat map of all current finite numeric channel values."""
        out: dict[str, float] = {}
        for mapping in (
            self.logparam_values,
            self.raw,
            self.external_values,
            self.protocol_values,
            self.values,
        ):
            for key, val in mapping.items():
                if _finite(val):
                    out[key] = float(val)
        for key, val in self.drive.derived_values().items():
            if _finite(val):
                out[key] = float(val)
        return out

    def stats(self, now: float | None = None) -> LiveStats:
        """Compute rolling stream throughput and health statistics at ``now``."""
        current = time.monotonic() if now is None else float(now)
        snap_hz = _window_rate(self._snapshot_times, current)
        frame_hz = _window_rate(self._frame_times, current)
        age = (
            max(0.0, current - self._last_snapshot_monotonic)
            if self._last_snapshot_monotonic is not None
            else None
        )
        return LiveStats(
            snapshot_hz=snap_hz,
            telemetry_frame_hz=frame_hz,
            completed_groups=self._completed_groups,
            missed_snapshots=self._missed_snapshots,
            unexpected_tick_steps=self._unexpected_tick_steps,
            producer_restarts=self._producer_restarts,
            incomplete_groups=self._incomplete_groups,
            malformed_frames=self._malformed_frames,
            schema_mismatches=self._schema_mismatches,
            error_frames=self._error_frames,
            last_snapshot_age=age,
        )


DashboardModel = TelemetryModel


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
            # Idle
            p = frac / 0.15
            throttle = 3.0 + 1.0 * math.sin(p * math.pi * 2.0)
            rpm = 780.0 + 35.0 * math.sin(t * 2.3)
            speed = 0.0
            load = 18.0 + 2.0 * math.sin(t * 1.7)
            afr = 14.7 + 0.12 * math.sin(t * 3.1)
            timing = 14.0 + 1.5 * math.sin(t * 1.9)
            manifold_kpa = 32.0 + 2.0 * math.sin(t * 2.0)
        elif frac < 0.55:
            # Progressive WOT acceleration pull across gears
            p = (frac - 0.15) / 0.40
            smooth = 0.5 - 0.5 * math.cos(p * math.pi)
            throttle = 18.0 + 82.0 * min(1.0, p * 4.0)
            rpm = 1400.0 + 5400.0 * smooth + 180.0 * math.sin(p * math.pi * 3.0)
            speed = 155.0 * (p ** 1.15)
            load = 45.0 + 52.0 * min(1.0, p * 2.2)
            afr = 14.2 - 1.7 * min(1.0, p * 2.5) + 0.08 * math.sin(t * 5.0)
            timing = 28.0 - 9.0 * smooth + 1.0 * math.cos(t * 4.0)
            manifold_kpa = 52.0 + 48.0 * min(1.0, p * 2.8)
        elif frac < 0.80:
            # Highway cruise
            p = (frac - 0.55) / 0.25
            throttle = 22.0 + 4.0 * math.sin(p * math.pi * 2.0)
            rpm = 2650.0 + 180.0 * math.sin(p * math.pi * 2.0)
            speed = 110.0 + 8.0 * math.sin(p * math.pi * 2.0)
            load = 34.0 + 5.0 * math.sin(p * math.pi * 2.0)
            afr = 14.7 + 0.15 * math.sin(t * 2.7)
            timing = 33.0 + 2.0 * math.sin(t * 1.4)
            manifold_kpa = 46.0 + 4.0 * math.sin(t * 1.6)
        else:
            # Coast / deceleration back to idle
            p = (frac - 0.80) / 0.20
            decay = 0.5 + 0.5 * math.cos(p * math.pi)
            throttle = 2.0 + 14.0 * decay
            rpm = 780.0 + 1900.0 * decay
            speed = 110.0 * (decay ** 1.2)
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


__all__ = [
    "BASE_TICK_SECONDS",
    "DEMO_CHANNEL_KEYS",
    "DEFAULT_BITRATE",
    "DashboardModel",
    "DemoGenerator",
    "DriveObserver",
    "FRAME_CLOCK_TOLERANCE_SECONDS",
    "FrameClock",
    "FrameRecord",
    "LiveStats",
    "RATE_WINDOW_SECONDS",
    "SnapshotRecord",
    "TelemetryModel",
    "_finite",
    "_trim_window",
    "_window_rate",
]
