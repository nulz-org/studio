"""Shared data structures, constants, and formatting helpers for DashboardController."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from nulz import PRODUCT_SLUG, __version__
from nulz.inbox import DEFAULT_DRAIN_LIMIT, Notice
from nulz.settings import HeroChoice

if TYPE_CHECKING:
    from nulz.model import TelemetryModel
    from nulz.presentation import Metric, Presentation
    from nulz.replay import Timeline

CONTROL_QUEUE_SIZE = 64
HERO_HISTORY_LIMIT = 180
DEFAULT_REPLAY_BUDGET = 256
DEFAULT_PUMP_BUDGET_NS = 3_000_000
PUMP_STARVATION_STREAK = 3
PUMP_YIELD_MS = 2
PUMP_HIGH_BACKLOG_YIELD_MS = 1


def pump_continuation_delay_ms(
    *,
    consecutive_more_work: int,
    consumed_items: int,
    replay_seeking: bool,
    pending_frames: int | None = None,
    frame_limit: int = 0,
) -> int:
    """Choose the next Qt pump continuation timer delay in milliseconds.

    Keeps ``_pending_seek`` and short bursts at ``0 ms`` while inserting a short
    non-zero yield after sustained consecutive ``more_work`` ticks (or repeated
    zero-progress ticks under lock contention) so Qt paint/input events and
    background transport threads are not starved.
    """
    if replay_seeking:
        return 0
    if consumed_items <= 0:
        return 0 if consecutive_more_work < 2 else PUMP_YIELD_MS
    if consecutive_more_work < PUMP_STARVATION_STREAK:
        return 0
    if pending_frames is not None and frame_limit > 0 and pending_frames >= frame_limit // 2:
        return PUMP_HIGH_BACKLOG_YIELD_MS
    return PUMP_YIELD_MS


RUN_METRICS = {"zero_to_100_s": "0-100", "hundred_to_200_s": "100-200"}

StatusRole = Literal["green", "amber", "red", "muted"]
RecordingPreflight = Literal["ready", "confirm_overwrite", "error"]


class Clock(Protocol):
    def monotonic(self) -> float: ...
    def wall_time(self) -> float: ...
    def strftime(self, fmt: str) -> str: ...


class SystemClock:
    is_system_clock: bool = True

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
    timeline: Timeline
    target: float
    anchor_host: float
    warmup_first: int
    warmup_last: int
    obs_index: int
    warmup_index: int
    candidate_model: TelemetryModel
    phase: Literal["observe", "warmup"]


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


def hero_catalog(layout: Presentation) -> tuple[dict[str, Metric], tuple[HeroChoice, ...]]:
    """Return every metric a hero card can show and the corresponding HeroChoice list."""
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


def schema_status(model: object) -> str:
    """Return concise active stream/decoder status for the status bar."""
    decoders = getattr(model, "can_decoders", None)
    providers = decoders.providers() if hasattr(decoders, "providers") else ()
    if providers:
        names = ", ".join(p.display_name for p in providers[:2])
        if len(providers) > 2:
            names = f"{names} (+{len(providers) - 2})"
        return f"Decoders: {names}"
    return "Protocol: universal"


def format_replay_time(seconds: float) -> str:
    """Minutes and seconds to a tenth, as ``m:ss.s``."""
    minutes, rest = divmod(round(max(0.0, seconds), 1), 60.0)
    return f"{int(minutes)}:{rest:04.1f}"


def format_metric(metric: Metric, value: float | str | None) -> str:
    if value is None:
        return "--"
    if isinstance(value, str):
        return value
    if not math.isfinite(value):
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
