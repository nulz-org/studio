"""Shared data structures, constants, and formatting helpers for DashboardController."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json
import math
from pathlib import Path
import time
from typing import Literal, Protocol

from tools.can_dashboard import PRODUCT_SLUG, __version__
from tools.can_dashboard.acceleration import DEFAULT_RANGES
from tools.can_dashboard.inbox import DEFAULT_DRAIN_LIMIT, Notice
from tools.can_dashboard.model import DashboardModel, DriveObserver, LiveStats
from tools.can_dashboard.settings import HeroChoice
from tools.logs.can_telemetry import WatchSession


class NeutralTelemetryModel:
    """Protocol-agnostic zero-schema telemetry model used when no VQ telemetry plugin is loaded."""

    def __init__(
        self,
        can_id: int = 0x6F0,
        tick_divisor: int = 1,
        *,
        timer_ranges=None,
    ) -> None:
        self.can_id = int(can_id)
        self.tick_divisor = int(tick_divisor)
        self.decoder = None
        self.clock = None
        self.schema_verified = True
        self.protocol_version: int | None = None
        self.schema_crc16: int | None = None
        self.selected_map: int | None = None
        self.telemetry_map: int | None = None
        self.stock_rpm: float | None = None
        self.vehicle_speed_kmh: float | None = None
        self.gear: str | None = None
        self.tcm_gear: str | None = None
        self.ascd_button: str | None = None
        self.dashboard_state: str | None = None
        self.gps_lat: float | None = None
        self.gps_lon: float | None = None
        self.gps_status: str | None = None
        self.watch_session = None
        self.watch_active_generation: int | None = None
        self.watch_active_groups: int = 0
        self.watch_active_divider: int = 1
        self.watch_unknown_frames: int = 0
        self.watch_echo_matched: bool | None = None
        self.telemetry_autostart_enabled: bool | None = None
        self.telemetry_autostart_saved: bool | None = None
        self.telemetry_status_flags: dict[str, bool] = {}
        self.cmd_last_error: int | None = None
        self.last_tick: int | None = None
        self.completed_groups: int = 0
        self.error_frames: int = 0
        self.drive = DriveObserver(
            can_id=self.can_id,
            timer_ranges=DEFAULT_RANGES if timer_ranges is None else timer_ranges,
        )
        self.values: dict[str, object] = {}
        self.protocol_values: dict[str, float] = {}
        self.protocol_updated_at: dict[str, float] = {}
        self.logparam_values: dict[str, float] = {}
        self.external_values: dict[str, float] = {}
        self.external_updated_at: dict[str, float] = {}

    def set_timer_ranges(self, ranges) -> None:
        self.drive = DriveObserver(can_id=self.can_id, timer_ranges=ranges)

    def set_watch_session(self, session) -> None:
        self.watch_session = session

    def reset(self) -> None:
        self.values.clear()
        self.protocol_values.clear()
        self.protocol_updated_at.clear()
        self.logparam_values.clear()
        self.external_values.clear()
        self.external_updated_at.clear()
        self.last_tick = None
        self.completed_groups = 0
        self.error_frames = 0

    def reset_live(self) -> None:
        self.reset()

    def clear_recorded_state(self) -> None:
        self.reset()

    def process_frame(self, frame, now=None):
        del now
        if getattr(frame, "is_error_frame", False):
            self.error_frames += 1
        return None

    def process_record(self, record, now=None):
        del record, now
        return None

    def process_record_columns(self, *args, **kwargs):
        del args, kwargs
        return None

    def update_external_values(
        self, values: Mapping[str, float], now: float | None = None
    ) -> bool:
        ts = time.monotonic() if now is None else float(now)
        changed = False
        for raw_key, raw_val in values.items():
            if isinstance(raw_val, bool):
                continue
            try:
                num = float(raw_val)
            except (TypeError, ValueError):
                continue
            key = str(raw_key).strip()
            if not key:
                continue
            if not key.startswith("ext:"):
                key = f"ext:{key}"
            if math.isnan(num):
                if key in self.external_values:
                    del self.external_values[key]
                    self.external_updated_at[key] = ts
                    changed = True
                continue
            if not math.isfinite(num):
                continue
            self.external_values[key] = num
            self.external_updated_at[key] = ts
            changed = True
        return changed

    def clear_external_values(self, keys: Iterable[str] | None = None) -> bool:
        changed = False
        if keys is None:
            if self.external_values or self.external_updated_at:
                self.external_values.clear()
                self.external_updated_at.clear()
                changed = True
        else:
            for key in keys:
                if key in self.external_values:
                    del self.external_values[key]
                    changed = True
                if key in self.external_updated_at:
                    del self.external_updated_at[key]
                    changed = True
        return changed

    def update_protocol_values(
        self,
        values: Mapping[str, float],
        *,
        logparam_values: Mapping[str, float] | None = None,
        now: float | None = None,
    ) -> bool:
        ts = time.monotonic() if now is None else float(now)
        changed = False
        for raw_key, raw_val in values.items():
            if isinstance(raw_val, bool):
                continue
            try:
                num = float(raw_val)
            except (TypeError, ValueError):
                continue
            key = str(raw_key).strip()
            if not key:
                continue
            if math.isnan(num):
                if key in self.protocol_values:
                    del self.protocol_values[key]
                    self.protocol_updated_at[key] = ts
                    changed = True
                continue
            if not math.isfinite(num):
                continue
            self.protocol_values[key] = num
            self.protocol_updated_at[key] = ts
            changed = True
        if logparam_values:
            for lp_key, lp_val in logparam_values.items():
                if isinstance(lp_val, bool):
                    continue
                try:
                    num = float(lp_val)
                except (TypeError, ValueError):
                    continue
                lp = str(lp_key).strip()
                if not lp:
                    continue
                if math.isnan(num):
                    if lp in self.logparam_values:
                        del self.logparam_values[lp]
                        changed = True
                    continue
                if math.isfinite(num):
                    self.logparam_values[lp] = num
                    changed = True
        return changed

    def clear_protocol_values(
        self,
        keys: Iterable[str] | None = None,
        *,
        logparams: Iterable[str] | None = None,
    ) -> bool:
        changed = False
        if keys is None:
            if self.protocol_values or self.protocol_updated_at or self.logparam_values:
                self.protocol_values.clear()
                self.protocol_updated_at.clear()
                self.logparam_values.clear()
                changed = True
        else:
            for key in keys:
                if key in self.protocol_values:
                    del self.protocol_values[key]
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

    def value(self, name: str, default=None):
        if name in self.external_values:
            return self.external_values[name]
        if name in self.protocol_values:
            return self.protocol_values[name]
        if name in self.logparam_values:
            return self.logparam_values[name]
        return self.values.get(name, default)

    def numeric_values(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for mapping in (
            self.values,
            self.logparam_values,
            self.protocol_values,
            self.external_values,
        ):
            for key, val in mapping.items():
                if (
                    isinstance(val, (int, float))
                    and not isinstance(val, bool)
                    and math.isfinite(val)
                ):
                    out[key] = float(val)
        return out

    def field_age(self, name: str, now=None):
        current = time.monotonic() if now is None else float(now)
        ts = self.external_updated_at.get(name)
        if ts is None:
            ts = self.protocol_updated_at.get(name)
        if ts is None:
            return None
        return max(0.0, current - ts)

    def stats(self, now=None) -> LiveStats:
        del now
        return LiveStats(
            snapshot_hz=0.0,
            telemetry_frame_hz=0.0,
            completed_groups=self.completed_groups,
            missed_snapshots=0,
            unexpected_tick_steps=0,
            producer_restarts=0,
            incomplete_groups=0,
            malformed_frames=0,
            schema_mismatches=0,
            error_frames=self.error_frames,
            last_snapshot_age=None,
        )

# Spacing between consecutive control frames: the ECU polls at most one control
# frame per 10.24 ms main-loop tick from a non-overwriting HCAN1 mailbox.
WATCH_FRAME_SPACING = 0.02
# How long after the commit/clear frame is sent before reporting echo timeout.
WATCH_ECHO_TIMEOUT = 1.0
CONTROL_QUEUE_SIZE = 64
WATCH_FINAL_COMMANDS = frozenset({"watch_commit", "watch_clear"})
HERO_HISTORY_LIMIT = 180
DEFAULT_REPLAY_BUDGET = 256
DEFAULT_PUMP_BUDGET_NS = 3_000_000

RUN_METRICS = {"zero_to_100_s": "0-100", "hundred_to_200_s": "100-200"}
WATCH_METRICS = frozenset({
    "watch_status",
    "watch_echo",
    "watch_slots",
    "watch_rate",
    "watch_unknown",
})
TELEMETRY_MAP_SOURCE = "the map index of the telemetry stream"

StatusRole = Literal["green", "amber", "red", "muted"]
RecordingPreflight = Literal["ready", "confirm_overwrite", "error"]
WatchPhase = Literal[
    "queued", "wait_echo", "confirmed", "not_echoed", "rejected", "failed", "cancelled"
]


class Clock(Protocol):
    def monotonic(self) -> float: ...
    def wall_time(self) -> float: ...
    def strftime(self, fmt: str) -> str: ...


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def wall_time(self) -> float:
        return time.time()

    def strftime(self, fmt: str) -> str:
        return time.strftime(fmt)


@dataclass(frozen=True, slots=True)
class PumpBudget:
    """Bounded per-pump work limits for inbox events, replay items, and wall time."""

    max_events: int = DEFAULT_DRAIN_LIMIT
    max_replay_items: int = DEFAULT_REPLAY_BUDGET
    max_ns: int = DEFAULT_PUMP_BUDGET_NS


@dataclass(frozen=True, slots=True)
class PumpResult:
    """Outcome of one bounded pump_step() turn."""

    new_snapshot: bool
    notices: tuple[Notice, ...]
    more_work: bool
    close_ready: bool
    consumed_events: int
    consumed_replay_items: int


@dataclass(frozen=True, slots=True)
class SeekToken:
    """Fence identifying one pending seek request within a source generation."""

    generation: int
    serial: int


@dataclass
class _PendingSeek:
    token: SeekToken
    timeline: object
    target: float
    anchor_host: float
    warmup_first: int
    warmup_last: int
    obs_index: int
    warmup_index: int
    candidate_model: DashboardModel
    phase: Literal["observe", "warmup"]


@dataclass(frozen=True)
class WatchTx:
    """Single active Dynamic Watch transaction tracked through send and echo."""

    request_id: int
    generation: int
    watch_generation: int
    watch_session: WatchSession | None
    admitted_at: float
    dispatch_by: float
    phase: WatchPhase = "queued"
    committed_sequence: int | None = None
    echo_by: float | None = None
    error_code: int | None = None

    @property
    def active(self) -> bool:
        return self.phase in {"queued", "wait_echo"}

    @property
    def committed(self) -> bool:
        return self.phase in {"wait_echo", "confirmed", "not_echoed", "rejected"}

    @property
    def echoed(self) -> bool:
        return self.phase == "confirmed"

    @property
    def deadline(self) -> float:
        return self.dispatch_by if self.echo_by is None else self.echo_by


@dataclass(frozen=True)
class StatusBadge:
    label: str
    role: StatusRole


@dataclass(frozen=True)
class HealthCounters:
    tick: object
    groups: int
    mismatch: int
    errors: int
    overrun: object
    tx_abort: object
    flags: str

    def items(self) -> tuple[tuple[str, object], ...]:
        return (
            ("tick", self.tick),
            ("groups", self.groups),
            ("mismatch", self.mismatch),
            ("errors", self.errors),
            ("overrun", self.overrun),
            ("tx_abort", self.tx_abort),
            ("flags", self.flags),
        )


@dataclass(frozen=True)
class RunSummary:
    name: str
    elapsed: float | None
    last: float | None
    best: float | None


@dataclass(frozen=True)
class ViewSnapshot:
    """Immutable view snapshot produced on each paint tick."""

    generated_at: float
    source_active: bool
    source_state: str
    source_detail: str
    status: StatusBadge
    schema_text: str
    rate_text: str
    loss_text: str
    raw_record_text: str | None
    autostart_face: tuple[str, bool]
    new_group: bool
    completed_groups: int
    health: HealthCounters
    runs: tuple[RunSummary, ...]
    hero_series: tuple[tuple[str, tuple[float, ...]], ...]

    def series_for(self, key: str) -> tuple[float, ...]:
        for name, values in self.hero_series:
            if name == key:
                return values
        return ()


def hero_catalog(layout):
    """Every metric a hero card can show, the dedicated hero metrics first,
    and the choices of the hero picker in that order."""
    metrics = {metric.key: metric for metric in layout.hero}
    choices = [
        HeroChoice(
            metric.key,
            metric.label.title(),
            "Summary",
            layout.describe(metric.key),
        )
        for metric in layout.hero
    ]
    for _tab, panels in layout.tabs:
        for title, panel_metrics in panels:
            for metric in panel_metrics:
                if metric.key in metrics:
                    continue
                metrics[metric.key] = metric
                choices.append(
                    HeroChoice(
                        metric.key,
                        metric.label,
                        title,
                        layout.describe(metric.key),
                    )
                )
    return metrics, tuple(choices)


def schema_status(model) -> str:
    """Show the verified telemetry schema identity or neutral status when no schema is active."""
    if getattr(model, "decoder", None) is None:
        return "Protocol: neutral"
    if not model.schema_verified:
        received = model.decoder.reported_identity
        expected = model.decoder.expected_identity
        if received is not None and received != expected:
            def describe(identity):
                version, crc = identity
                return f"v{version} / 0x{crc:04X}"

            return (
                f"Schema: MISMATCH, received {describe(received)}; "
                f"expected {describe(expected)}"
            )
        return "Schema: waiting"
    version = model.protocol_version
    crc = model.schema_crc16
    if version is not None and crc is not None:
        return f"Schema: VERIFIED, v{version} / 0x{crc:04X}"
    return "Schema: VERIFIED"


def format_replay_time(seconds: float) -> str:
    """Minutes and seconds to a tenth, as m:ss.s."""
    minutes, rest = divmod(round(max(0.0, seconds), 1), 60.0)
    return f"{int(minutes)}:{rest:04.1f}"


def format_metric(metric, value) -> str:
    if value is None:
        return "--"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not math.isfinite(value):
        return "--"
    if metric.hexadecimal:
        width = 4 if value > 0xFF else 2
        return f"0x{int(value):0{width}X}"
    if metric.digits == 0:
        return f"{value:.0f}"
    return f"{value:.{metric.digits}f}"


def default_recording_name(clock: Clock | None = None) -> str:
    active_clock = SystemClock() if clock is None else clock
    timestamp = active_clock.strftime("%Y-%m-%d_%H-%M-%S")
    return f"{timestamp}_{PRODUCT_SLUG}-v{__version__}"


def load_watch_catalog(path) -> dict | None:
    """Load the Dynamic Watch RAM parameter catalog JSON, or return None if unreadable."""
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(document, dict) or not isinstance(document.get("parameters"), list):
        return None
    return document
