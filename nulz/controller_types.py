"""Shared data structures, constants, and formatting helpers for DashboardController."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import time
from typing import Literal, Protocol

from tools.can_dashboard import PRODUCT_SLUG, __version__
from tools.can_dashboard.inbox import DEFAULT_DRAIN_LIMIT, Notice
from tools.can_dashboard.model import DashboardModel
from tools.can_dashboard.settings import HeroChoice
from tools.logs.can_telemetry import WatchSession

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
    """Show the verified v3 schema identity or both sides of a mismatch."""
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
