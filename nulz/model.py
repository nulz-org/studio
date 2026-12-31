"""Universal toolkit-free telemetry data model, frame clock, statistics, and demo generator."""

from __future__ import annotations

import contextlib
import copy
import time
from collections import deque
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from nulz import units as dashboard_units
from nulz._model_core import (
    BASE_TICK_SECONDS,
    DEFAULT_BITRATE,
    DEFAULT_CAN_SNAPSHOT_INTERVAL_S,
    FRAME_CLOCK_TOLERANCE_SECONDS,
    LEGACY_KLINE_BAUDRATES,
    MAX_CAN_BITRATE,
    MIN_CAN_BITRATE,
    RATE_WINDOW_SECONDS,
    CanSnapshotCoalescer,
    CanTimeDomain,
    DriveObserver,
    FrameClock,
    FrameRecord,
    LiveStats,
    PendingCanSnapshot,
    SnapshotRecord,
    _finite,
    _trim_window,
    _window_rate,
    format_bitrate_label,
    is_valid_live_can_bitrate,
)
from nulz._model_demo import DEMO_CHANNEL_KEYS, DemoGenerator, demo_channels

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.acceleration import AccelerationTimer


class TelemetryModel:
    """Universal toolkit-free telemetry state model.

    Holds decoded channel values from plugin CAN frame decoders, diagnostic
    protocol sessions (OBD-II, UDS, or OEM plugins), external sensors, and
    log replay snapshots, alongside acceleration timing and rate statistics.
    """

    def __init__(
        self,
        *,
        can_decoders: object = None,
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
        self._speed_candidates: tuple[tuple[str, float], ...] = ()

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
        self._mutation_rev: int = 0
        self._decoder_frame_counts: dict[str, int] = {}
        self._decoder_last_seen_monotonic: dict[str, float] = {}
        self._decoder_identity_snapshots: dict[str, tuple[bool, object]] = {}

    @property
    def mutation_rev(self) -> int:
        """Monotonic counter incremented whenever model channel values mutate."""
        return self._mutation_rev

    def mark_mutated(self) -> int:
        """Explicitly advance ``mutation_rev`` after out-of-band state mutations."""
        self._mutation_rev += 1
        return self._mutation_rev

    def set_value(self, key: str, value: Any) -> None:  # noqa: ANN401
        """Set one channel value and advance ``mutation_rev``."""
        k = str(key)
        self.values[k] = value
        if _finite(value):
            self.raw[k] = float(value)
        else:
            self.raw.pop(k, None)
        self._mutation_rev += 1

    def pop_value(self, key: str, default: object = None) -> Any:  # noqa: ANN401
        """Remove one channel value from ``values``/``raw`` and advance ``mutation_rev``."""
        k = str(key)
        existed = k in self.values or k in self.raw
        val = self.values.pop(k, default)
        self.raw.pop(k, None)
        if existed:
            self._mutation_rev += 1
        return val

    def set_protocol_value(self, key: str, value: Any) -> None:  # noqa: ANN401
        """Set one diagnostic protocol channel value and advance ``mutation_rev``."""
        k = str(key)
        self.protocol_values[k] = value
        self.values[k] = value
        if _finite(value):
            self.raw[k] = float(value)
        else:
            self.raw.pop(k, None)
        self._mutation_rev += 1

    def reset_acceleration(self, names: Iterable[str] | None = None) -> None:
        """Reset acceleration timer results and advance ``mutation_rev``."""
        self.drive.acceleration.reset_results(names)
        self._mutation_rev += 1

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
        self._mutation_rev += 1
        self._decoder_frame_counts.clear()
        self._decoder_last_seen_monotonic.clear()
        self._decoder_identity_snapshots.clear()
        reset_all = getattr(self.can_decoders, "reset_all", None)
        if callable(reset_all):
            with contextlib.suppress(RuntimeError, ValueError, TypeError, OSError):
                reset_all()

    def clone(self) -> TelemetryModel:
        """Return a fast copy suitable for replay checkpoints."""
        copy_obj = copy.copy(self)
        copy_obj.values = dict(self.values)
        copy_obj.raw = dict(self.raw)
        copy_obj.external_values = dict(self.external_values)
        copy_obj.external_updated_at = dict(self.external_updated_at)
        copy_obj.protocol_values = dict(self.protocol_values)
        copy_obj.protocol_updated_at = dict(self.protocol_updated_at)
        copy_obj.logparam_values = dict(self.logparam_values)
        copy_obj.drive = self.drive.clone()
        copy_vars = vars(copy_obj)
        copy_vars["_snapshot_times"] = deque(self._snapshot_times)
        copy_vars["_frame_times"] = deque(self._frame_times)
        copy_vars["_decoder_frame_counts"] = dict(self._decoder_frame_counts)
        copy_vars["_decoder_last_seen_monotonic"] = dict(self._decoder_last_seen_monotonic)
        copy_vars["_decoder_identity_snapshots"] = dict(self._decoder_identity_snapshots)
        return copy_obj

    def set_speed_candidates(self, candidates: Sequence[tuple[str, float]]) -> None:
        """Configure priority-ordered ``(key, kmh_factor)`` vehicle-speed candidates."""
        normalized: list[tuple[str, float]] = []
        seen: set[str] = set()
        for raw_key, raw_factor in candidates:
            cleaned = str(raw_key).strip()
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            normalized.append((cleaned, float(raw_factor)))
        self._speed_candidates = tuple(normalized)

    def set_speed_channel(self, key: str | None, *, base_unit: str = "km/h") -> None:
        """Configure a single semantic vehicle-speed channel key and km/h conversion factor."""
        cleaned = str(key).strip() if key is not None else ""
        if not cleaned:
            self._speed_candidates = ()
            return
        norm_unit = dashboard_units.normalize_unit_key(base_unit)
        self._speed_candidates = ((cleaned, 1.609344 if norm_unit == "mph" else 1.0),)

    def active_decoder_ids(self) -> tuple[str, ...]:
        """Return sorted lowercase decoder IDs that have decoded at least one frame."""
        return tuple(sorted(did for did, count in self._decoder_frame_counts.items() if count > 0))

    @staticmethod
    def _decoder_cache_key(provider: object) -> str:
        raw_id: object = getattr(provider, "decoder_id", None)
        did_raw = (
            raw_id.strip()
            if isinstance(raw_id, str) and raw_id.strip()
            else type(provider).__name__
        )
        return did_raw.lower()

    def clear_decoder_caches(
        self,
        *,
        reset_providers: bool = False,
        only_unregistered: bool = False,
    ) -> bool:
        """Clear cached CAN decoder hit counters, timestamps, and identity snapshots."""
        if only_unregistered:
            providers_fn = getattr(self.can_decoders, "providers", None)
            providers = tuple(providers_fn()) if callable(providers_fn) else ()
            keep_ids = {key for p in providers if (key := self._decoder_cache_key(p))}
            had_state = False
            for store in (
                self._decoder_frame_counts,
                self._decoder_last_seen_monotonic,
                self._decoder_identity_snapshots,
            ):
                stale_keys = [k for k in store if k not in keep_ids]
                for key in stale_keys:
                    del store[key]
                    had_state = True
        else:
            had_state = bool(
                self._decoder_frame_counts
                or self._decoder_last_seen_monotonic
                or self._decoder_identity_snapshots
            )
            self._decoder_frame_counts.clear()
            self._decoder_last_seen_monotonic.clear()
            self._decoder_identity_snapshots.clear()
        if reset_providers:
            reset_all = getattr(self.can_decoders, "reset_all", None)
            if callable(reset_all):
                with contextlib.suppress(RuntimeError, ValueError, TypeError, OSError):
                    reset_all()
        if had_state:
            self._mutation_rev += 1
        return had_state

    def decoder_frame_count(self, decoder_id: str) -> int:
        """Return the number of CAN frames decoded by ``decoder_id`` in this model."""
        key = str(decoder_id or "").strip().lower()
        return self._decoder_frame_counts.get(key, 0) if key else 0

    def decoder_last_seen_monotonic(self, decoder_id: str) -> float | None:
        """Return the last monotonic timestamp when ``decoder_id`` decoded a frame."""
        key = str(decoder_id or "").strip().lower()
        return self._decoder_last_seen_monotonic.get(key) if key else None

    def decoder_identity_snapshot(self, decoder_id: str) -> tuple[bool, object] | None:
        """Return ``(schema_verified, received_identity)`` captured on this model."""
        key = str(decoder_id or "").strip().lower()
        if not key:
            return None
        snap = self._decoder_identity_snapshots.get(key)
        if snap is None:
            return None
        verified, rec = snap
        return (verified, list(rec) if isinstance(rec, tuple) else rec)

    def _record_decoder_hit(self, provider: object, mono: float | None) -> None:
        did = self._decoder_cache_key(provider)
        if not did:
            return
        self._decoder_frame_counts[did] = self._decoder_frame_counts.get(did, 0) + 1
        if mono is not None:
            self._decoder_last_seen_monotonic[did] = mono
        verified = bool(getattr(provider, "schema_verified", False))
        rec_raw: object = getattr(provider, "reported_identity", None)
        if rec_raw is None:
            rec_raw = getattr(provider, "received_identity", None)
        rec_stored: object = tuple(rec_raw) if isinstance(rec_raw, (tuple, list)) else rec_raw
        self._decoder_identity_snapshots[did] = (verified, rec_stored)

    def _decode_providers_frame(
        self,
        providers: Iterable[object],
        frame: FrameRecord,
        timestamp: float,
        mono: float | None,
    ) -> Mapping[str, Any] | None:
        merged: dict[str, Any] = {}
        for provider in providers:
            can_handle = getattr(provider, "can_handle_frame", None)
            if callable(can_handle) and not can_handle(
                frame.arbitration_id,
                is_extended_id=frame.is_extended_id,
            ):
                continue
            decode_fn = getattr(provider, "decode_frame", None)
            if not callable(decode_fn):
                continue
            decoded = decode_fn(
                frame.arbitration_id,
                frame.data,
                is_extended_id=frame.is_extended_id,
                timestamp=timestamp,
            )
            if isinstance(decoded, Mapping) and decoded:
                merged.update(decoded)
                self._record_decoder_hit(provider, mono)
        return merged or None

    def _decode_can_frame(
        self,
        frame: FrameRecord,
        timestamp: float,
        *,
        mono: float | None = None,
    ) -> Mapping[str, Any] | None:
        decoders = self.can_decoders
        if decoders is None:
            return None
        providers_fn = getattr(decoders, "providers", None)
        if callable(providers_fn):
            raw_providers: object = providers_fn()
            return (
                self._decode_providers_frame(raw_providers, frame, timestamp, mono)
                if isinstance(raw_providers, Iterable)
                else None
            )
        decode_fn = getattr(decoders, "decode_frame", None)
        if callable(decode_fn):
            result = decode_fn(
                frame.arbitration_id,
                frame.data,
                is_extended_id=frame.is_extended_id,
                timestamp=timestamp,
            )
            if isinstance(result, Mapping) and result:
                self._record_decoder_hit(decoders, mono)
            return result if isinstance(result, Mapping) else None
        if callable(decoders):
            result = decoders(
                frame.arbitration_id,
                frame.data,
                is_extended_id=frame.is_extended_id,
                timestamp=timestamp,
            )
            return result if isinstance(result, Mapping) else None
        return None

    def _update_drive_from_values(
        self,
        mapping: Mapping[str, Any],
        timestamp: float,
    ) -> None:
        for key, factor in self._speed_candidates:
            if key in mapping:
                candidate = mapping[key]
                if candidate is not None and _finite(candidate):
                    self.drive.update_speed(timestamp, float(candidate) * factor)
                    return
        for fallback_key in ("vehicle_speed_kmh", "speed_kmh"):
            if fallback_key in mapping:
                candidate = mapping[fallback_key]
                if candidate is not None and _finite(candidate):
                    self.drive.update_speed(timestamp, float(candidate))
                    return

    def _touch_snapshot_timestamps(
        self,
        mono: float,
        timestamp: float | None = None,
    ) -> None:
        self._last_snapshot_monotonic = mono
        if timestamp is not None and _finite(timestamp):
            self._last_sample_timestamp = float(timestamp)

    def _record_snapshot_arrival(
        self,
        mono: float,
        timestamp: float | None = None,
    ) -> None:
        self._completed_groups += 1
        self._touch_snapshot_timestamps(mono, timestamp)
        self._snapshot_times.append(mono)
        _trim_window(self._snapshot_times, mono)

    def record_snapshot_arrival(
        self,
        mono: float,
        timestamp: float | None = None,
    ) -> None:
        """Record one completed telemetry snapshot for rate and group counters."""
        self._record_snapshot_arrival(mono, timestamp)

    def ingest_frame(
        self,
        frame: FrameRecord,
        *,
        now: float | None = None,
        record_snapshot: bool = True,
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
        if frame.is_tx or frame.is_remote_frame:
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
        decoded = self._decode_can_frame(frame, sample_ts, mono=mono)
        if decoded is None or not decoded:
            return False

        updated = False
        for key, val in decoded.items():
            if not key:
                continue
            k = key if type(key) is str else str(key)
            self.values[k] = val
            if _finite(val):
                self.raw[k] = float(val)
            updated = True
        if updated:
            self._mutation_rev += 1
            self._update_drive_from_values(decoded, sample_ts)
            if record_snapshot:
                self._record_snapshot_arrival(mono, sample_ts)
            else:
                self._touch_snapshot_timestamps(mono, sample_ts)
        return updated

    def ingest_protocol_sample(
        self,
        values: Mapping[str, Any],
        *,
        timestamp: float | None = None,
        received_monotonic: float | None = None,
        logparam_values: Mapping[str, Any] | None = None,
        record_snapshot: bool = True,
    ) -> bool:
        """Ingest decoded values from an active diagnostic protocol session."""
        if not values:
            return False
        mono = float(received_monotonic) if received_monotonic is not None else time.monotonic()
        sample_ts = float(timestamp) if timestamp is not None and _finite(timestamp) else mono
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
        if logparam_values is not None:
            for lp_key, lp_val in logparam_values.items():
                if lp_key:
                    self.logparam_values[str(lp_key)] = lp_val
        if updated:
            self._mutation_rev += 1
            self._update_drive_from_values(values, sample_ts)
            if record_snapshot:
                self._record_snapshot_arrival(mono, sample_ts)
            else:
                self._touch_snapshot_timestamps(mono, sample_ts)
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
        mono = float(received_monotonic) if received_monotonic is not None else time.monotonic()
        sample_ts = float(timestamp) if timestamp is not None and _finite(timestamp) else mono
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
            self._mutation_rev += 1
            self._update_drive_from_values(values, sample_ts)
            self._record_snapshot_arrival(mono, sample_ts)
        return updated

    def clear_watch_values(self) -> int:
        """Remove all ``watch:*`` values from live state and clear decoder watch caches."""
        removed: set[str] = set()
        for store in (
            self.values,
            self.raw,
            self.protocol_values,
            self.protocol_updated_at,
            self.logparam_values,
        ):
            for key in [k for k in store if k.startswith("watch:")]:
                del store[key]
                removed.add(key)
        decoders = self.can_decoders
        providers: tuple[object, ...] = ()
        if decoders is not None:
            providers_fn = getattr(decoders, "providers", None)
            providers = tuple(providers_fn()) if callable(providers_fn) else (decoders,)
        for prov in providers:
            for attr in ("clear_watch_cache", "reset_watch_cache"):
                fn = getattr(prov, attr, None)
                if callable(fn):
                    with contextlib.suppress(Exception):
                        fn()
                    break
        if removed:
            self._mutation_rev += 1
        return len(removed)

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
        if snapshot.logparam_values is not None:
            for lp_key, lp_val in snapshot.logparam_values.items():
                if lp_key:
                    self.logparam_values[str(lp_key)] = lp_val
        self._mutation_rev += 1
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
                self._mutation_rev += 1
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
        if changed:
            self._mutation_rev += 1
        return changed

    def clear_protocol_values(
        self,
        keys: Sequence[str] | set[str] | None = None,
        *,
        logparams: Sequence[str] | set[str] | None = None,
    ) -> bool:
        """Clear all or selected diagnostic protocol values."""
        if keys is None:
            for k in list(self.protocol_values):
                self.values.pop(k, None)
                self.raw.pop(k, None)
            if not (self.protocol_values or self.protocol_updated_at or self.logparam_values):
                return False
            self.protocol_values.clear()
            self.protocol_updated_at.clear()
            self.logparam_values.clear()
            self._mutation_rev += 1
            return True
        changed = False
        for key in keys:
            if key in self.protocol_values:
                del self.protocol_values[key]
                self.values.pop(key, None)
                self.raw.pop(key, None)
                changed = True
            if key in self.protocol_updated_at:
                del self.protocol_updated_at[key]
                changed = True
        for lp in logparams or ():
            if lp in self.logparam_values:
                del self.logparam_values[lp]
                changed = True
        if changed:
            self._mutation_rev += 1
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

    def value(self, key: str, default: object = None) -> Any:  # noqa: ANN401
        """Look up the latest value for ``key`` across all model layers."""
        if not key:
            return default
        for layer in (
            self.values,
            self.protocol_values,
            self.external_values,
            self.raw,
            self.logparam_values,
        ):
            if key in layer:
                return layer[key]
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


__all__ = [
    "BASE_TICK_SECONDS",
    "DEFAULT_BITRATE",
    "DEFAULT_CAN_SNAPSHOT_INTERVAL_S",
    "DEMO_CHANNEL_KEYS",
    "FRAME_CLOCK_TOLERANCE_SECONDS",
    "LEGACY_KLINE_BAUDRATES",
    "MAX_CAN_BITRATE",
    "MIN_CAN_BITRATE",
    "RATE_WINDOW_SECONDS",
    "CanSnapshotCoalescer",
    "CanTimeDomain",
    "DashboardModel",
    "DemoGenerator",
    "DriveObserver",
    "FrameClock",
    "FrameRecord",
    "LiveStats",
    "PendingCanSnapshot",
    "SnapshotRecord",
    "TelemetryModel",
    "_finite",
    "_trim_window",
    "_window_rate",
    "demo_channels",
    "format_bitrate_label",
    "is_valid_live_can_bitrate",
]
