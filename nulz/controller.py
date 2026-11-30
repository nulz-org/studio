"""Toolkit-free controller for CAN dashboard transport, sessions, and view state."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import json
import math
from pathlib import Path
import queue
import threading
import time
from typing import Callable, Literal, Protocol

from tools.can_dashboard import PRODUCT_SLUG, __version__
from tools.can_dashboard import channels as dashboard_channels
from tools.can_dashboard import cli as dashboard_cli
from tools.can_dashboard import events as dashboard_events
from tools.can_dashboard import excerpt as replay_excerpt
from tools.can_dashboard import logfile as dashboard_log
from tools.can_dashboard import presentation as dashboard_presentation
from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard import virtuals as dashboard_virtuals
from tools.can_dashboard import workspace as dashboard_workspace
from tools.can_dashboard.acceleration import DEFAULT_RANGES
from tools.can_dashboard.events import (
    ChannelStats,
    EventDetector,
    EventRecord,
    SeriesWindow,
    TimeSeriesBuffer,
)
from tools.can_dashboard.inbox import (
    DEFAULT_DRAIN_LIMIT,
    Envelope,
    FeedProgress,
    Inbox,
    Notice,
    Origin,
    ProducerPort,
    WorkerExited,
    WriterFailed,
    WriterReady,
    WriterSaved,
)
from tools.can_dashboard import live_feed
from tools.can_dashboard.live_feed import LiveFeed, feed_channels
from tools.can_dashboard.model import (
    BASE_TICK_SECONDS,
    DEFAULT_BITRATE,
    DEFAULT_CAN_ID,
    DashboardModel,
    FrameClock,
    FrameRecord,
    SnapshotRecord,
)
from tools.can_dashboard.raw_log import BusRecording
from tools.can_dashboard.recording import (
    FieldBinding,
    TelemetryMlgRecorder,
    build_bindings,
    capture_row_values,
)
from tools.can_dashboard.replay import (
    AdvancePlan,
    MAX_ITEMS_PER_STEP,
    ReplayLoaded,
    ReplayPlayer,
    load_replay,
    next_speed,
)
from tools.can_dashboard.runtime import (
    AsyncFeedWorker,
    AsyncMlgWriter,
    AsyncSettingsWriter,
    FeedGate,
    FeedPacket,
    MlgMarker,
    MlgRow,
    run_source_with_exit,
    start_excerpt_worker,
)
from tools.can_dashboard.settings import HeroChoice
from tools.can_dashboard.sources import (
    CALIBRATION_REQUEST,
    CALIBRATION_REQUEST_ID,
    IDENTIFY_ECU,
    ControlMailbox,
    ControlRequest,
    ControlStatus,
    EcuIdentity,
    GateHolder,
    PcanConfiguration,
    SourceGate,
    SourceStatus,
    run_demo,
    run_pcan,
)
from tools.logs import can_telemetry
from tools.logs import can_telemetry_schema

# The spacing of the frames of one dynamic page configuration: the ECU
# consumes at most one control frame per 10.24 ms tick.
PAGE_FRAME_SPACING = 0.02
# How long after its last frame is due a configuration may take to appear in
# the configuration byte of the dynamic page.
PAGE_ECHO_TIMEOUT = 1.0
CONTROL_QUEUE_SIZE = 32
# The commands of the frame that completes a page configuration.
PAGE_FINAL_COMMANDS = frozenset({"page-commit", "page-default"})
HERO_HISTORY_LIMIT = 180
DEFAULT_REPLAY_BUDGET = 256
DEFAULT_PUMP_BUDGET_NS = 3_000_000

RUN_METRICS = {"zero_to_100_s": "0-100", "hundred_to_200_s": "100-200"}
# The code metrics of the configuration of the dynamic page.
PAGE_METRICS = frozenset({
    "page_configuration",
    "page_group",
    "page_request",
    "page_echo",
    "page_resend",
    "page_undecoded",
})
TELEMETRY_MAP_SOURCE = "the map index of the telemetry stream"

LOG = dashboard_log.logger()

StatusRole = Literal["green", "amber", "red", "muted"]
RecordingPreflight = Literal["ready", "confirm_overwrite", "error"]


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


PagePhase = Literal[
    "queued", "wait_echo", "confirmed", "not_echoed", "failed", "cancelled"
]


@dataclass(frozen=True)
class PageTx:
    """Single active dynamic-page transaction tracked through send and echo."""

    request_id: int
    generation: int
    producer_run: int | None
    lease_id: int | None
    configuration_id: int
    resent: bool
    admitted_at: float
    dispatch_by: float
    phase: PagePhase = "queued"
    committed_sequence: int | None = None
    echo_by: float | None = None

    @property
    def active(self) -> bool:
        return self.phase in {"queued", "wait_echo"}

    @property
    def committed(self) -> bool:
        return self.phase in {"wait_echo", "confirmed", "not_echoed"}

    @property
    def echoed(self) -> bool:
        return self.phase == "confirmed"

    @property
    def deadline(self) -> float:
        return self.dispatch_by if self.echo_by is None else self.echo_by


PageRequest = PageTx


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
    """Show the verified profile or both sides of a wire identity mismatch."""
    if not model.schema_verified:
        received = model.decoder.reported_identity
        expected = model.decoder.expected_identity
        if received is not None and received not in model.decoder.accepted_identities:
            def describe(identity):
                version, profile, crc = identity
                return f"v{version}/profile {profile}/CRC {crc:04X}"

            return (
                f"Schema: MISMATCH, received {describe(received)}; "
                f"expected {describe(expected)}"
            )
        return "Schema: waiting"
    if model.profile_id is None:
        return "Schema: VERIFIED"
    return f"Schema: VERIFIED, profile {model.profile_id}"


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


def load_configuration_frames(path):
    """The command frames of the dynamic page configurations, or None when
    the file cannot be read."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None


def offered_configurations(labels, frames):
    """The labels of the configurations that the page menu offers: the
    default and every configuration that the command frames install. A
    historical configuration of the schema has no frames."""
    if frames is None:
        return {}
    installed = {
        row["id"]
        for row in frames.get("configurations", ())
        if isinstance(row, dict) and type(row.get("id")) is int
    }
    return {
        configuration_id: label
        for configuration_id, label in labels.items()
        if configuration_id == 0 or configuration_id in installed
    }


def identified_rom(document, calibration_ids):
    """Match full ECU-reported calibration IDs to one exact frame document."""
    if not isinstance(document, dict):
        return None
    version = document.get("schema_version")
    if version == 2:
        targets = document.get("targets")
        if not isinstance(targets, dict):
            return None
        roms = targets.keys()
    else:
        roms = (document.get("rom"),)
    matches = []
    for rom in roms:
        target = can_telemetry_schema.configuration_target(document, rom)
        if target is None:
            continue
        known = target.get("calibration_ids", [rom] if version == 1 else [])
        if isinstance(known, list) and any(value in known for value in calibration_ids):
            matches.append(rom)
    return matches[0] if len(matches) == 1 else None


class DashboardController:
    """Headless owner of dashboard transport, control/PAGE, sessions, and view state."""

    def __init__(
        self,
        *,
        profile: str = "tuning",
        can_id: int = DEFAULT_CAN_ID,
        tick_divisor: int = 1,
        schema: Path | None = can_telemetry.DEFAULT_SCHEMA,
        configurations: Path | None = can_telemetry.DEFAULT_CONFIGURATION_FRAMES,
        configuration_frames=None,
        bitrate: int = DEFAULT_BITRATE,
        reset_channel: bool = False,
        replay_speed: float = 1.0,
        replay_loop: bool = False,
        publish_udp: tuple[str, int] | None = None,
        settings: dashboard_settings.Settings | None = None,
        settings_path: Path | None = None,
        inbox: Inbox | None = None,
        model: DashboardModel | None = None,
        clock: Clock | None = None,
        log=None,
        thread_factory=threading.Thread,
        feed_factory=None,
        socket_factory=None,
        recorder_factory=TelemetryMlgRecorder,
        on_source_status: Callable[[str, str], None] | None = None,
        on_control_status: Callable[[str], None] | None = None,
        on_stream_command: Callable[[str], None] | None = None,
        on_autostart_reset: Callable[[], None] | None = None,
        on_record_status: Callable[[str], None] | None = None,
        on_raw_record_status: Callable[[str], None] | None = None,
        on_record_state: Callable[[bool], None] | None = None,
        on_feed_status: Callable[[str], None] | None = None,
        on_replay_bar: Callable[[], None] | None = None,
        on_replay_controls: Callable[[], None] | None = None,
        on_replay_note: Callable[[str], None] | None = None,
        on_settings_error: Callable[[Path | None, str], None] | None = None,
    ) -> None:
        self.profile = profile
        self.tick_divisor = tick_divisor
        self.schema = schema
        self.bitrate = bitrate
        self.reset_channel = reset_channel
        self.replay_speed = replay_speed
        self.replay_loop = replay_loop
        self.feed_override = publish_udp
        self.clock: Clock = SystemClock() if clock is None else clock
        self.log = LOG if log is None else log
        self.thread_factory = thread_factory
        self.feed_factory = feed_factory
        self.socket_factory = socket_factory
        self.recorder_factory = recorder_factory
        self._on_source_status = on_source_status
        self._on_control_status = on_control_status
        self._on_stream_command = on_stream_command
        self._on_autostart_reset = on_autostart_reset
        self._on_record_status = on_record_status
        self._on_raw_record_status = on_raw_record_status
        self._on_record_state = on_record_state
        self._on_feed_status = on_feed_status
        self._on_replay_bar = on_replay_bar
        self._on_replay_controls = on_replay_controls
        self._on_replay_note = on_replay_note
        self._on_settings_error = on_settings_error
        self._snapshot_listeners: list[
            Callable[[dict[str, float], float, bool], None]
        ] = []

        self.inbox = Inbox(self.clock) if inbox is None else inbox
        self.generation = 0
        self._next_instance_id = 0
        self.active_source_port: ProducerPort | None = None
        self.source_drops = 0
        self.stale_discards = 0
        self._next_notice_id = 0
        self._notices: list[Notice] = []
        self._last_watermark: float | None = None
        self._pending_resources: set[Origin] = set()
        self.closing = False
        self.model = (
            DashboardModel(profile, can_id, tick_divisor, schema)
            if model is None
            else model
        )
        decoder = getattr(self.model, "decoder", None)
        decoder_profile = getattr(decoder, "profile", None)
        if decoder_profile is not None:
            self.presentation = dashboard_presentation.build(decoder_profile)
            self.hero_catalog, self.hero_choices = hero_catalog(self.presentation)
            self.feed_channels = feed_channels(decoder_profile)
            default_hero = self.presentation.default_hero
            self._mlg_bindings: tuple[FieldBinding, ...] = (
                build_bindings(profile, schema)
                if schema is not None
                else ()
            )
        else:
            self.presentation = None
            self.hero_catalog = {}
            self.hero_choices = ()
            self.feed_channels = ()
            default_hero = ()
            self._mlg_bindings = ()

        if configuration_frames is not None:
            self.configuration_frames = configuration_frames
        elif configurations is not None:
            self.configuration_frames = load_configuration_frames(configurations)
        else:
            self.configuration_frames = None

        self.settings_path = settings_path
        if settings is not None:
            self.settings = settings
        elif self.presentation is not None:
            self.settings = dashboard_settings.load(
                self.settings_path,
                catalog=self.hero_catalog,
                default_hero=default_hero,
            )
        else:
            self.settings = dashboard_settings.Settings()
        self._settings_writer: AsyncSettingsWriter | None = None

        self.feed_settings = self._launch_feed_settings()
        self._feed_id = 0
        self._verification_epoch = 0
        self._last_schema_verified = bool(getattr(self.model, "schema_verified", False))
        self._feed_gate = GateHolder(
            FeedGate(
                feed_id=0,
                generation=self.generation,
                verification_epoch=0,
                enabled=False,
            )
        )
        self.feed: AsyncFeedWorker | LiveFeed | None = None
        self.feed_status = "Feed: off"

        self.stop_event: threading.Event | None = None
        self.worker = None
        self.control_requests: ControlMailbox | queue.Queue | None = None
        self.control_active = False
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        self._next_request_id = 0
        self._next_lease_id = 0
        self.source_state = "stopped"
        self.source_detail = "not connected"
        self.control_status = "Control: idle"
        self.stream_command = "start"
        self.autostart_desired = False
        self.demo_source = False

        self.player: ReplayPlayer | None = None
        self.replay_note = ""
        self._next_seek_serial = 0
        self._pending_seek: _PendingSeek | None = None
        self.data_epoch = 0
        self.last_pump_result: PumpResult | None = None

        self._next_recording_id = 0
        self._active_recording_id: int | None = None
        self._active_recording_start_epoch: float = 0.0
        self._last_recording_elapsed: float = 0.0
        self._deferred_mlg_row: MlgRow | MlgMarker | None = None
        self.recorder: AsyncMlgWriter | TelemetryMlgRecorder | None = None
        self.recording_clock: FrameClock | None = None
        self.bus_recording = BusRecording()
        self.record_status = "MLG: idle"
        self.raw_record_status = "TRC: idle" if self.settings.record_trc else "TRC: off"

        self._timer_ranges: tuple[tuple[float, float], ...] = DEFAULT_RANGES
        self.catalog: dashboard_channels.ChannelCatalog | None = None
        self.virtual_engine: dashboard_virtuals.VirtualEngine | None = None
        self.history = TimeSeriesBuffer()
        self._live_time_origin: float | None = None
        self._live_event_detector = EventDetector()
        self.live_events: list[EventRecord] = []
        self._live_manual_markers: list[EventRecord] = []
        self._live_marker_renames: dict[str, str] = {}
        self._live_mlg_path: Path | None = None
        self._live_trc_path: Path | None = None
        self.sync_workspace_runtime()

        self.last_ui_group = 0
        self.hero_history: dict[str, deque[float]] = {
            key: deque(maxlen=HERO_HISTORY_LIMIT) for key in self.settings.hero
        }

        self.page_request: PageTx | None = None
        self.page_echo_reported: str | None = None
        self.page_memory: int | None = None
        self.page_memory_rom: str | None = None
        self.page_run: int | None = None
        self.page_echoed: int | None = None
        self.page_restart = False
        self.page_rom: str | None = None
        self.page_identity_pending = False
        self.page_identity_request_id: int | None = None
        self.page_identity_valid: threading.Event | None = None
        self.page_lease_id: int | None = None
        self.page_resend_pending = False

    def _launch_feed_settings(self) -> dashboard_settings.FeedSettings:
        """Stored feed settings with the command-line overrides of this run."""
        feed = self.settings.feed
        if self.feed_override is not None:
            host, port = self.feed_override
            feed = replace(feed, enabled=True, host=host, port=port)
        return feed

    def _ensure_settings_writer(self) -> AsyncSettingsWriter:
        if self._settings_writer is None:
            self._next_instance_id += 1
            origin = Origin("settings", self._next_instance_id)
            port = self.inbox.producer(origin)
            self._pending_resources.add(origin)
            self._settings_writer = AsyncSettingsWriter(
                port,
                clock=self.clock.monotonic,
            )
        return self._settings_writer

    def store_settings(self, **changes) -> OSError | None:
        """Adopt changed settings and persist asynchronously when a file is configured."""
        self.settings = replace(self.settings, **changes)
        if "workspace" in changes:
            self.sync_workspace_runtime()
        if self.settings_path is None:
            return None
        self._ensure_settings_writer().submit(self.settings_path, self.settings)
        return None

    def sync_workspace_runtime(self) -> None:
        """Rebuild channel catalog, virtual engine, and custom timer ranges from settings."""
        decoder = getattr(self.model, "decoder", None)
        decoder_profile = getattr(decoder, "profile", None)
        workspace = dashboard_settings.effective_workspace(self.settings)
        virtuals = workspace.virtuals if workspace is not None else ()
        if decoder_profile is not None:
            base_catalog = dashboard_channels.ChannelCatalog.from_profile(decoder_profile)
            self.virtual_engine = dashboard_virtuals.VirtualEngine(
                base_catalog,
                virtuals,
            )
            self.catalog = self.virtual_engine.catalog
        else:
            self.catalog = None
            self.virtual_engine = None
        ranges: list[tuple[float, float]] = list(DEFAULT_RANGES)
        if workspace is not None:
            for tab in workspace.tabs:
                for widget in tab.widgets:
                    if widget.type == "timers":
                        for tr in dashboard_workspace.sanitize_timer_ranges(
                            widget.options.get("ranges")
                        ):
                            pair = (float(tr.from_kph), float(tr.to_kph))
                            if pair not in ranges:
                                ranges.append(pair)
        self.ensure_timer_ranges(ranges)

    def ensure_timer_ranges(self, ranges) -> bool:
        """Ensure every ``(from_kph, to_kph)`` acceleration range is tracked."""
        current = list(self._timer_ranges)
        changed = False
        for start_kph, end_kph in ranges:
            pair = (float(start_kph), float(end_kph))
            if pair not in current:
                current.append(pair)
                changed = True
        if changed:
            self._timer_ranges = tuple(current)
        drive = getattr(self.model, "drive", None)
        accel = getattr(drive, "acceleration", None)
        model_added = (
            accel.ensure_ranges(self._timer_ranges)
            if accel is not None and hasattr(accel, "ensure_ranges")
            else False
        )
        replay_added = False
        if self.player is not None:
            replay_added = self.player.timeline.ensure_timer_ranges(self._timer_ranges)
        return changed or model_added or replay_added

    def set_source_status(self, state: str, detail: str) -> None:
        if (state, detail) != (self.source_state, self.source_detail):
            log_fn = self.log.error if state == "error" else self.log.info
            log_fn("source %s: %s", state, detail)
        self.source_state = state
        self.source_detail = detail
        if self._on_source_status is not None:
            self._on_source_status(state, detail)

    def set_control_status(self, text: str) -> None:
        self.control_status = text
        if self._on_control_status is not None:
            self._on_control_status(text)

    def set_stream_command(self, command: str) -> None:
        self.stream_command = command
        if self._on_stream_command is not None:
            self._on_stream_command(command)

    def _set_record_status(self, text: str) -> None:
        self.record_status = text
        if self._on_record_status is not None:
            self._on_record_status(text)

    def _set_raw_record_status(self, text: str) -> None:
        self.raw_record_status = text
        if self._on_raw_record_status is not None:
            self._on_raw_record_status(text)

    def _notify_record_state(self) -> None:
        if self._on_record_state is not None:
            self._on_record_state(self.recorder is not None)

    def _set_feed_status(self, text: str) -> None:
        self.feed_status = text
        if self._on_feed_status is not None:
            self._on_feed_status(text)

    def _set_replay_note(self, text: str) -> None:
        self.replay_note = text
        if self._on_replay_note is not None:
            self._on_replay_note(text)

    def _publish_feed_gate(self, *, enabled: bool | None = None) -> None:
        is_enabled = (
            self.feed is not None and not self.closing
            if enabled is None
            else enabled
        )
        self._feed_gate.update(
            FeedGate(
                feed_id=self._feed_id,
                generation=self.generation,
                verification_epoch=self._verification_epoch,
                enabled=is_enabled,
            )
        )

    def _stop_current_feed(self) -> None:
        current = self.feed
        if current is None:
            return
        self.feed = None
        self._publish_feed_gate(enabled=False)
        if isinstance(current, AsyncFeedWorker):
            current.request_stop()
        else:
            current.close()

    def restart_feed(self) -> str:
        self._stop_current_feed()
        feed = self.feed_settings
        if not feed.enabled:
            self._set_feed_status("Feed: off")
            return self.feed_status
        self._feed_id += 1
        if self.feed_factory is not None:
            try:
                self.feed = self.feed_factory(
                    feed.host,
                    feed.port,
                    channels=self.feed_channels,
                )
            except OSError as error:
                self._set_feed_status(f"Feed: {error}")
                return self.feed_status
            self._publish_feed_gate(enabled=True)
            self._set_feed_status(f"Feed: {self.feed.status()}")
            return self.feed_status
        origin = Origin("feed", self._feed_id)
        port = self.inbox.producer(origin)
        self._pending_resources.add(origin)
        self._publish_feed_gate(enabled=True)
        self.feed = AsyncFeedWorker(
            feed_id=self._feed_id,
            host=feed.host,
            port_number=feed.port,
            port=port,
            gate_holder=self._feed_gate,
            clock=self.clock.monotonic,
            socket_factory=self.socket_factory,
        )
        self._set_feed_status(f"Feed: udp {feed.host}:{feed.port}, 0 sent")
        return self.feed_status

    def apply_feed(self, feed: dashboard_settings.FeedSettings) -> OSError | None:
        """Run the feed as configured and persist the choice."""
        self.feed_settings = feed
        error = self.store_settings(feed=feed)
        self.restart_feed()
        return error

    def apply_hero_keys(self, keys) -> OSError | None:
        normalized = dashboard_settings.normalize_hero(keys, self.hero_catalog)
        error = self.store_settings(hero=normalized)
        self.hero_history = {
            key: self.hero_history.get(key, deque(maxlen=HERO_HISTORY_LIMIT))
            for key in normalized
        }
        return error

    def toggle_theme(self) -> tuple[str, OSError | None]:
        name = "day" if self.settings.theme == "dark" else "dark"
        error = self.store_settings(theme=name)
        return name, error

    def toggle_timer(self) -> OSError | None:
        return self.store_settings(timer=not self.settings.timer)

    def toggle_record_trc(self) -> tuple[bool, OSError | None]:
        enabled = not self.settings.record_trc
        error = self.store_settings(record_trc=enabled)
        writer = self.bus_recording.writer
        if writer is None or (writer.done.is_set() and writer.error is None):
            self._set_raw_record_status("TRC: idle" if enabled else "TRC: off")
        return enabled, error

    def new_model(self, can_id: int) -> None:
        self.model = DashboardModel(
            self.profile,
            can_id,
            self.tick_divisor,
            self.schema,
            timer_ranges=self._timer_ranges,
        )
        self.history.clear()
        self._live_time_origin = None
        self._live_event_detector.reset()
        self.data_epoch += 1
        self.last_ui_group = 0
        self.source_drops = 0
        self.page_request = None
        self.page_echo_reported = None
        self.page_memory = None
        self.page_memory_rom = None
        self.page_run = None
        self.page_echoed = None
        self.page_restart = False
        self._publish_source_gate()

    def _allocate_request_id(self) -> int:
        self._next_request_id += 1
        return self._next_request_id

    def _page_freshness_timeout(self) -> float:
        return max(1.0, 3 * self.model.tick_divisor * BASE_TICK_SECONDS)

    def _publish_source_gate(
        self,
        *,
        stop_requested: bool = False,
        page_tx_id: int | None = None,
    ) -> None:
        last = getattr(self.model, "last_snapshot_monotonic", None)
        expires = (
            None
            if self.page_lease_id is None or last is None
            else last + self._page_freshness_timeout()
        )
        active_tx = (
            page_tx_id
            if page_tx_id is not None
            else (
                self.page_request.request_id
                if self.page_request is not None and self.page_request.active
                else None
            )
        )
        self.source_gate.update(
            SourceGate(
                generation=self.generation,
                stop_requested=stop_requested,
                producer_run=self.page_run,
                lease_id=self.page_lease_id,
                lease_expires_at=expires,
                page_tx_id=active_tx,
            )
        )

    def allocate_source_port(self) -> ProducerPort:
        self._next_instance_id += 1
        port = self.inbox.producer(
            Origin("source", self._next_instance_id, self.generation)
        )
        self.active_source_port = port
        return port

    def drain_notices(self) -> tuple[Notice, ...]:
        if not self._notices:
            return ()
        notices = tuple(self._notices)
        self._notices.clear()
        return notices

    def _emit_notice(
        self,
        *,
        origin_sequence: int | None = None,
        origin: Origin | None = None,
        retired: bool = False,
        kind: str,
        severity: str,
        detail: str,
        retained: Path | None = None,
    ) -> Notice:
        self._next_notice_id += 1
        notice = Notice(
            id=self._next_notice_id,
            origin_sequence=origin_sequence,
            origin=origin,
            retired=retired,
            kind=kind,
            severity=severity,
            detail=detail,
            retained=retained,
        )
        self._notices.append(notice)
        return notice

    def _handle_retired_source_event(self, envelope: Envelope) -> None:
        event = envelope.event
        if isinstance(event, SourceStatus):
            severity = "error" if event.state == "error" else "info"
            if event.state == "error":
                self.log.error("retired source error: %s", event.detail)
            self._emit_notice(
                origin_sequence=envelope.sequence,
                origin=envelope.origin,
                retired=True,
                kind="source",
                severity=severity,
                detail=event.detail,
            )
        elif isinstance(event, ControlStatus):
            severity = "info" if event.state == "sent" else "error"
            self._emit_notice(
                origin_sequence=envelope.sequence,
                origin=envelope.origin,
                retired=True,
                kind="control",
                severity=severity,
                detail=event.detail,
            )
        elif isinstance(event, WorkerExited) and event.detail:
            self._emit_notice(
                origin_sequence=envelope.sequence,
                origin=envelope.origin,
                retired=True,
                kind="source",
                severity="info",
                detail=event.detail,
            )

    def source_capture(self) -> Callable[[FrameRecord], FrameRecord]:
        generation = self.generation

        def capture(frame: FrameRecord) -> FrameRecord:
            if generation != self.generation:
                return frame
            return self.bus_recording.capture(frame)

        return capture

    def source_is_active(self, *, has_player: bool | None = None) -> bool:
        player_active = self.player is not None if has_player is None else has_player
        return player_active or (
            self.worker is not None and self.worker.is_alive()
        )

    def _parse_can_id(self, value: str | int) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool):
            if 1 <= value <= 0x7FE:
                return value
            self.set_source_status("error", "data CAN ID must be in 0x001..0x7FE")
            return None
        try:
            return dashboard_cli.parse_standard_can_id(str(value))
        except ValueError as error:
            self.set_source_status("error", str(error))
            return None

    def stop_source(
        self,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
    ) -> None:
        if on_stop_recording is not None:
            on_stop_recording()
        else:
            self.stop_recording()
        self.player = None
        self._pending_seek = None
        if on_clear_player is not None:
            on_clear_player()
        elif self._on_replay_bar is not None:
            self._on_replay_bar()
        self.generation += 1
        self._verification_epoch += 1
        self._last_schema_verified = False
        self._publish_feed_gate()
        if self.active_source_port is not None:
            self.active_source_port.seal_frames()
            self.active_source_port = None
        self.clear_page_identity()
        self.page_request = None
        self._publish_source_gate(stop_requested=True)
        self.demo_source = False
        if self.stop_event is not None:
            self.stop_event.set()
        self.stop_event = None
        self.worker = None
        self.control_requests = None
        self.control_active = False
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        self.set_stream_command("start")
        self.autostart_desired = False
        if self._on_autostart_reset is not None:
            self._on_autostart_reset()
        if self.source_state not in {"stopped", "error"}:
            self.set_source_status("stopped", "source stopped")

    def _spawn_source_worker(self, *, target, args: tuple, port: ProducerPort, name: str):
        if isinstance(self.thread_factory, type) and issubclass(
            self.thread_factory, threading.Thread
        ):
            self._pending_resources.add(port.origin)
            return self.thread_factory(
                target=run_source_with_exit,
                args=(target, args, port, self.clock.monotonic),
                daemon=True,
                name=name,
            )
        return self.thread_factory(
            target=target,
            args=args,
            daemon=True,
            name=name,
        )

    def start_pcan(
        self,
        channel: str,
        can_id_value: str | int,
        *,
        listen_only: bool,
        capture=None,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[int], None] | None = None,
    ) -> bool:
        self.stop_source(
            on_stop_recording=on_stop_recording,
            on_clear_player=on_clear_player,
        )
        can_id = self._parse_can_id(can_id_value)
        if can_id is None:
            return False
        stripped = channel.strip()
        if not stripped:
            self.set_source_status("error", "PCAN channel is empty")
            return False
        if on_new_model is not None:
            on_new_model(can_id)
        else:
            self.new_model(can_id)
        config = PcanConfiguration(
            channel=stripped,
            bitrate=self.bitrate,
            can_id=can_id,
            listen_only=listen_only,
            reset_channel=self.reset_channel,
        )
        self.stop_event = threading.Event()
        self.control_requests = ControlMailbox(capacity=CONTROL_QUEUE_SIZE)
        self.control_active = not config.listen_only
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        port = self.allocate_source_port()
        self.worker = self._spawn_source_worker(
            target=run_pcan,
            args=(
                config,
                self.stop_event,
                port,
                self.control_requests,
                self.source_capture() if capture is None else capture,
                self.source_gate,
            ),
            port=port,
            name="pcan-reader",
        )
        self.set_source_status("connecting", f"opening {stripped}")
        self.worker.start()
        return True

    def start_demo(
        self,
        can_id_value: str | int,
        *,
        capture=None,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[int], None] | None = None,
    ) -> bool:
        self.stop_source(
            on_stop_recording=on_stop_recording,
            on_clear_player=on_clear_player,
        )
        can_id = self._parse_can_id(can_id_value)
        if can_id is None:
            return False
        if on_new_model is not None:
            on_new_model(can_id)
        else:
            self.new_model(can_id)
        self.demo_source = True
        self.stop_event = threading.Event()
        self.control_requests = ControlMailbox(capacity=CONTROL_QUEUE_SIZE)
        self.control_active = True
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        port = self.allocate_source_port()
        self.worker = self._spawn_source_worker(
            target=run_demo,
            args=(
                can_id,
                self.stop_event,
                port,
                self.profile,
                self.schema,
                self.source_capture() if capture is None else capture,
                self.control_requests,
            ),
            port=port,
            name="telemetry-demo",
        )
        self.worker.start()
        return True

    def start_replay(
        self,
        path: Path,
        can_id_value: str | int,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[int], None] | None = None,
    ) -> bool:
        self.stop_source(
            on_stop_recording=on_stop_recording,
            on_clear_player=on_clear_player,
        )
        can_id = self._parse_can_id(can_id_value)
        if can_id is None:
            return False
        if on_new_model is not None:
            on_new_model(can_id)
        else:
            self.new_model(can_id)
        replay_path = Path(path)
        self.stop_event = threading.Event()
        port = self.allocate_source_port()
        self.worker = self._spawn_source_worker(
            target=load_replay,
            args=(
                replay_path,
                can_id,
                self.profile,
                self.schema,
                port,
            ),
            port=port,
            name="replay-loader",
        )
        self.set_source_status("connecting", f"loading {replay_path.name}")
        self.worker.start()
        return True

    def open_replay(self, timeline) -> None:
        self._pending_seek = None
        timeline.ensure_timer_ranges(self._timer_ranges)
        self.history.clear()
        self.player = ReplayPlayer(
            timeline,
            self.replay_speed,
            loop=self.replay_loop,
        )
        self._set_replay_note("")
        self.replay_seek(0.0, keep_recording=True)
        self.player.play(self.clock.monotonic())
        tail = timeline.incomplete_tail
        self.set_source_status(
            "connected",
            f"replay {timeline.path.name}, {timeline.kind}, "
            f"{format_replay_time(timeline.duration)}"
            + (
                ""
                if tail is None
                else f", incomplete last row {tail.line_number} excluded"
            ),
        )
        if self._on_replay_bar is not None:
            self._on_replay_bar()

    @property
    def replay_seeking(self) -> bool:
        return self._pending_seek is not None

    @property
    def replay_seek_target(self) -> float | None:
        return None if self._pending_seek is None else self._pending_seek.target

    @property
    def replay_phase(self) -> Literal["playing", "paused", "seeking"] | None:
        if self.player is None:
            return None
        if self._pending_seek is not None:
            return "seeking"
        return "playing" if self.player.playing else "paused"

    @staticmethod
    def _process_model_item(target_model: DashboardModel, item, now: float):
        if isinstance(item, SnapshotRecord):
            return target_model.process_record(item, now)
        return target_model.process_frame(item, now)

    def process_item(self, item, now: float):
        return self._process_model_item(self.model, item, now)

    def start_seek(
        self,
        target: float,
        *,
        keep_recording: bool = False,
        now: float | None = None,
    ) -> SeekToken | None:
        """Start a budgeted, token-fenced seek without mutating the live model.

        A recording holds one continuous time line, so a seek ends it unless
        the replay has just opened. Calling start_seek() supersedes any earlier
        pending seek immediately.
        """
        player = self.player
        if player is None:
            return None
        if not keep_recording:
            self.stop_recording()
        host = self.clock.monotonic() if now is None else now
        timeline = player.timeline
        clamped, warmup_first, warmup_last = player.seek_bounds(target)
        self._next_seek_serial += 1
        token = SeekToken(generation=self.generation, serial=self._next_seek_serial)
        candidate = DashboardModel(
            self.profile,
            timeline.can_id,
            self.tick_divisor,
            self.schema,
            timer_ranges=timeline._timer_ranges,
        )
        obs_index, candidate.drive = timeline.checkpoint_before(warmup_first)
        phase: Literal["observe", "warmup"] = (
            "observe" if obs_index < warmup_first else "warmup"
        )
        self._pending_seek = _PendingSeek(
            token=token,
            timeline=timeline,
            target=clamped,
            anchor_host=host,
            warmup_first=warmup_first,
            warmup_last=warmup_last,
            obs_index=obs_index,
            warmup_index=warmup_first,
            candidate_model=candidate,
            phase=phase,
        )
        return token

    @staticmethod
    def _budget_exhausted(start_ns: int, max_ns: int) -> bool:
        return max_ns > 0 and (time.perf_counter_ns() - start_ns) >= max_ns

    def _step_pending_seek(
        self,
        *,
        max_items: int,
        start_ns: int,
        max_ns: int,
        host_now: float,
    ) -> tuple[int, bool, bool]:
        pending = self._pending_seek
        if pending is None:
            return 0, False, False
        player = self.player
        if (
            pending.token.generation != self.generation
            or player is None
            or player.timeline is not pending.timeline
        ):
            self._pending_seek = None
            return 0, False, False

        timeline = pending.timeline
        consumed = 0
        limit = max(1, max_items)
        while consumed < limit:
            if consumed > 0 and self._budget_exhausted(start_ns, max_ns):
                break
            if pending.phase == "observe":
                if pending.obs_index < pending.warmup_first:
                    timeline.observe(pending.candidate_model.drive, pending.obs_index)
                    pending.obs_index += 1
                    consumed += 1
                else:
                    pending.phase = "warmup"
            else:
                if pending.warmup_index < pending.warmup_last:
                    idx = pending.warmup_index
                    item_now = min(
                        pending.anchor_host,
                        pending.anchor_host
                        + (timeline.times[idx] - pending.target) / player.speed,
                    )
                    self._process_model_item(
                        pending.candidate_model,
                        timeline.item(idx, item_now),
                        item_now,
                    )
                    pending.warmup_index += 1
                    consumed += 1
                else:
                    break

        if pending.phase == "observe" and pending.obs_index >= pending.warmup_first:
            pending.phase = "warmup"

        if pending.phase == "warmup" and pending.warmup_index >= pending.warmup_last:
            if (
                self._pending_seek is not pending
                or pending.token.generation != self.generation
                or self.player is not player
                or player.timeline is not pending.timeline
            ):
                return consumed, False, False
            self.model = pending.candidate_model
            self.data_epoch += 1
            self.last_ui_group = 0
            self.source_drops = 0
            self._last_schema_verified = bool(
                getattr(self.model, "schema_verified", False)
            )
            self._verification_epoch += 1
            self._publish_feed_gate()
            player.apply_seek(pending.target, host_now)
            for history in self.hero_history.values():
                history.clear()
            self._pending_seek = None
            if self._snapshot_listeners:
                self._notify_snapshot_listeners(
                    self._current_numeric_values(), pending.target, is_seek=True
                )
            if self._on_replay_controls is not None:
                self._on_replay_controls()
            return consumed, False, True

        return consumed, True, False

    def replay_seek(self, target: float, *, keep_recording: bool = False) -> None:
        """Start a seek and run one bounded slice; long seeks finish via pump_step()."""
        host = self.clock.monotonic()
        token = self.start_seek(target, keep_recording=keep_recording, now=host)
        if token is None:
            return
        self._step_pending_seek(
            max_items=DEFAULT_REPLAY_BUDGET,
            start_ns=0,
            max_ns=0,
            host_now=host,
        )

    def _advance_replay_budgeted(
        self,
        now: float,
        *,
        max_items: int,
        start_ns: int,
        max_ns: int,
    ) -> tuple[bool, int, bool]:
        player = self.player
        if player is None or self._pending_seek is not None:
            return False, 0, self._pending_seek is not None
        timeline = player.timeline
        plan: AdvancePlan = player.plan_advance(now)
        if not player.playing or plan.first == plan.due_end and not plan.at_stop:
            return False, 0, False

        limit = max(1, min(max_items, MAX_ITEMS_PER_STEP))
        consumed_end = plan.first
        consumed = 0
        new_snapshot = False
        for index in range(plan.first, plan.due_end):
            if consumed >= limit:
                break
            if consumed > 0 and self._budget_exhausted(start_ns, max_ns):
                break
            item_now = player.host_time(timeline.times[index], now)
            item = timeline.item(index, item_now)
            if isinstance(item, FrameRecord):
                item = self.bus_recording.capture(item)
            if self.process_item(item, item_now) is not None:
                new_snapshot = True
                self.record_snapshot(item, item_now)
                if self._snapshot_listeners:
                    self._notify_snapshot_listeners(
                        self._current_numeric_values(),
                        timeline.times[index],
                        is_seek=False,
                    )
            consumed += 1
            consumed_end = index + 1
            if self._deferred_mlg_row is not None:
                break

        ended = player.commit_advance(plan, consumed_end, now)
        more_work = (
            self._deferred_mlg_row is not None
            or (
                consumed_end < plan.due_end
                and (
                    consumed_end == plan.first
                    or timeline.times[consumed_end] <= timeline.times[consumed_end - 1]
                )
            )
        )
        if ended:
            if player.loop:
                self.start_seek(player.region()[0], now=now)
                remaining = limit - consumed
                if remaining > 0 and not self._budget_exhausted(start_ns, max_ns):
                    stepped, seek_more, _committed = self._step_pending_seek(
                        max_items=remaining,
                        start_ns=start_ns,
                        max_ns=max_ns,
                        host_now=now,
                    )
                    consumed += stepped
                    more_work = seek_more
                else:
                    more_work = True
            else:
                player.pause()
                if self._on_replay_controls is not None:
                    self._on_replay_controls()
        return new_snapshot, consumed, more_work

    def advance_replay(self, now: float) -> bool:
        if self._pending_seek is not None:
            self._step_pending_seek(
                max_items=DEFAULT_REPLAY_BUDGET,
                start_ns=0,
                max_ns=0,
                host_now=now,
            )
            return False
        new_snapshot, _consumed, _more = self._advance_replay_budgeted(
            now,
            max_items=MAX_ITEMS_PER_STEP,
            start_ns=0,
            max_ns=0,
        )
        return new_snapshot

    def toggle_play(self) -> None:
        player = self.player
        if player is None:
            return
        if self._pending_seek is not None:
            player.playing = not player.playing
        elif player.playing:
            player.pause()
        else:
            if player.at_stop():
                self.replay_seek(player.region()[0])
            player.play(self.clock.monotonic())
        if self._on_replay_controls is not None:
            self._on_replay_controls()

    def toggle_loop(self) -> None:
        player = self.player
        if player is None:
            return
        player.loop = not player.loop
        if player.loop and self._pending_seek is None and player.past_region():
            # A loop turned on after the region plays the region, instead of
            # running to the end of the replay first.
            self.replay_seek(player.region()[0])
        if self._on_replay_controls is not None:
            self._on_replay_controls()

    def toggle_loop_in(self) -> bool:
        player = self.player
        if player is None or self._pending_seek is not None:
            return False
        if player.loop_in is None:
            player.set_loop_in()
        else:
            player.loop_in = None
        if self._on_replay_controls is not None:
            self._on_replay_controls()
        return True

    def toggle_loop_out(self) -> bool:
        player = self.player
        if player is None or self._pending_seek is not None:
            return False
        if player.loop_out is None:
            player.set_loop_out()
        else:
            player.loop_out = None
        if self._on_replay_controls is not None:
            self._on_replay_controls()
        return True

    def cycle_speed(self) -> None:
        player = self.player
        if player is None:
            return
        if self._pending_seek is not None:
            player.speed = next_speed(player.speed)
        else:
            player.set_speed(next_speed(player.speed), self.clock.monotonic())
        if self._on_replay_controls is not None:
            self._on_replay_controls()

    def replay_step(self, seconds: float) -> None:
        if self.player is not None:
            base = (
                self._pending_seek.target
                if self._pending_seek is not None
                else self.player.position
            )
            self.replay_seek(base + seconds)

    def save_loop(
        self,
        output: Path,
        *,
        force: bool = False,
        virtuals=None,
    ) -> bool:
        """Write the loop region of the replay to a file asynchronously."""
        player = self.player
        if player is None or self._pending_seek is not None:
            return False
        timeline = player.timeline
        start, stop = player.region()
        target = Path(output)
        if virtuals is None:
            workspace = dashboard_settings.effective_workspace(self.settings)
            active_virtuals = workspace.virtuals if workspace is not None else ()
        else:
            active_virtuals = tuple(virtuals)
        self._next_instance_id += 1
        origin = Origin("excerpt", self._next_instance_id, self.generation)
        port = self.inbox.producer(origin)
        self._pending_resources.add(origin)
        self._set_replay_note(f"saving {target.name}...")
        start_excerpt_worker(
            timeline=timeline,
            start=start,
            stop=stop,
            output=target,
            force=force,
            port=port,
            virtuals=active_virtuals,
            profile=self.profile,
            schema_path=self.schema,
        )
        return True

    def reset_acceleration(self, names=None) -> None:
        self.model.drive.acceleration.reset_results(names)

    def preflight_recording(
        self,
        output: Path,
        *,
        interactive: bool,
    ) -> RecordingPreflight:
        """Check destination conflicts before opening a recording.

        Raw TRC collisions are rejected before offering MLG overwrite.
        """
        target = Path(output)
        record_trc = self.settings.record_trc
        raw_output = target.with_suffix(".trc")
        if record_trc and (raw_output == target or raw_output.exists()):
            self._set_record_status(
                f"Recording error: raw destination unavailable: {raw_output}"
            )
            return "error"
        if target.exists():
            if not interactive:
                self._set_record_status(f"MLG error: {target.name} already exists")
                return "error"
            return "confirm_overwrite"
        return "ready"

    def start_recording(self, output: Path, *, force: bool = False) -> bool:
        if self.recorder is not None:
            return False
        target = Path(output)
        record_trc = self.settings.record_trc
        raw_output = target.with_suffix(".trc")
        if record_trc and (raw_output == target or raw_output.exists()):
            self._set_record_status(
                f"Recording error: raw destination unavailable: {raw_output}"
            )
            return False
        self._next_recording_id += 1
        recording_id = self._next_recording_id
        start_epoch = self.clock.wall_time()
        started_mono = self.clock.monotonic()
        bindings = self._mlg_bindings or build_bindings(self.profile, self.schema)
        self._mlg_bindings = bindings

        mlg_origin = Origin("mlg", recording_id, self.generation)
        mlg_port = self.inbox.producer(mlg_origin)
        self._pending_resources.add(mlg_origin)
        self.recorder = AsyncMlgWriter(
            recording_id=recording_id,
            output=target,
            profile=self.profile,
            start_epoch=start_epoch,
            force=force,
            schema_path=self.schema,
            bindings=bindings,
            port=mlg_port,
            recorder_factory=self.recorder_factory,
        )
        self._active_recording_id = recording_id
        self._active_recording_start_epoch = start_epoch
        self._last_recording_elapsed = 0.0
        self._deferred_mlg_row = None
        self._live_mlg_path = target
        self._live_trc_path = raw_output if record_trc else None
        self._live_event_detector.reset()
        self.live_events = []
        self._live_manual_markers = []
        self._live_marker_renames = {}

        if record_trc:
            trc_origin = Origin("trc", recording_id, self.generation)
            trc_port = self.inbox.producer(trc_origin)
            self._pending_resources.add(trc_origin)

            def _on_trc_complete(writer):
                if writer.error is not None:
                    trc_port.post(
                        WriterFailed(
                            stage="append",
                            detail=str(writer.error),
                            output=writer.output,
                            retained=writer.output,
                            terminal=True,
                        ),
                        recording_id=recording_id,
                    )
                else:
                    trc_port.post(
                        WriterSaved(
                            output=writer.output,
                            records=writer.frames,
                            empty=writer.frames == 0,
                        ),
                        recording_id=recording_id,
                    )

            self.recording_clock = self.bus_recording.start(
                raw_output,
                start_epoch,
                started_mono,
                on_complete=_on_trc_complete,
            )
            self._set_raw_record_status(self.bus_recording.status())
        else:
            self.recording_clock = FrameClock(started_mono)
            self._set_raw_record_status("TRC: off")
        self._notify_record_state()
        self._set_record_status(f"MLG: recording {target.name}")
        self.log.info("recording to %s", target)
        return True

    def stop_recording(self) -> None:
        self.bus_recording.stop()
        if self.recorder is None:
            return
        recorder = self.recorder
        self.recorder = None
        self.recording_clock = None
        self._active_recording_id = None
        self._deferred_mlg_row = None
        self._notify_record_state()
        if isinstance(recorder, AsyncMlgWriter):
            recorder.request_finish()
            return
        try:
            summary = recorder.close()
        except (OSError, ValueError) as error:
            self.recording_failed(recorder, error)
            return
        if summary.event_records:
            self._set_record_status(
                f"MLG: saved {summary.output.name}, "
                f"{summary.event_records} snapshots"
            )
            self.log.info(
                "recording saved: %s, %d snapshots",
                summary.output,
                summary.event_records,
            )
        else:
            detail = (
                "existing file unchanged"
                if summary.output_existed
                else "file not created"
            )
            self._set_record_status(f"MLG: no complete snapshots, {detail}")

    def recording_failed(self, recorder, error: Exception) -> None:
        retained = recorder.abort()
        if retained is None:
            self._set_record_status(f"MLG error: {error}")
            self.log.error("recording failed without retained data: %s", error)
        else:
            self._set_record_status(f"MLG incomplete: {retained}")
            self.log.error("incomplete recording retained at %s: %s", retained, error)
        if recorder.close_error is not None:
            self.log.error("recording stream close failed: %s", recorder.close_error)

    def _submit_mlg_row(self, row: MlgRow | MlgMarker) -> bool:
        recorder = self.recorder
        if not isinstance(recorder, AsyncMlgWriter):
            return True
        if recorder.recording_id != row.recording_id:
            return True
        outcome = recorder.try_put(row)
        if outcome == "accepted":
            return True
        if outcome == "busy":
            self._deferred_mlg_row = row
            return False
        if outcome == "full":
            recorder.request_abort("MLG backlog exhausted; capture is incomplete")
        self.recorder = None
        self.recording_clock = None
        self._active_recording_id = None
        self._deferred_mlg_row = None
        self.bus_recording.stop()
        self._notify_record_state()
        return True

    def record_snapshot(self, item, now: float) -> None:
        if self.recorder is None:
            return
        if (
            isinstance(item, FrameRecord)
            and item.recording_started == self.recording_clock.started
        ):
            elapsed = item.recording_elapsed
        else:
            elapsed = self.recording_clock.elapsed(item, now)
        if elapsed is None:
            return
        elapsed = max(self._last_recording_elapsed, float(elapsed))
        self._last_recording_elapsed = elapsed
        detected = self._live_event_detector.observe(elapsed, self.model)
        if detected:
            self.live_events.extend(detected)
        if isinstance(self.recorder, AsyncMlgWriter):
            values = capture_row_values(
                self.recorder.bindings,
                self._active_recording_start_epoch,
                self.model,
                elapsed,
            )
            row = MlgRow(
                recording_id=self.recorder.recording_id,
                elapsed=elapsed,
                values=values,
            )
            self._submit_mlg_row(row)
            return
        try:
            self.recorder.append(self.model, elapsed)
        except (OSError, ValueError) as error:
            recorder = self.recorder
            self.recorder = None
            self.recording_clock = None
            self.bus_recording.stop()
            self._notify_record_state()
            self.recording_failed(recorder, error)

    def mark_now(self, label: str | None = None, *, now: float | None = None) -> EventRecord | None:
        """Insert a manual recording marker into the active MLG stream and TRC sidecar."""
        if self.recorder is None or self.player is not None:
            return None
        current = self.clock.monotonic() if now is None else now
        if self.recording_clock is not None:
            elapsed = max(
                self._last_recording_elapsed,
                max(0.0, current - self.recording_clock.started),
            )
        else:
            elapsed = self._last_recording_elapsed
        self._last_recording_elapsed = elapsed
        manual_index = 1 + len(self._live_manual_markers)
        text = (str(label).strip() if label is not None else "") or f"Marker {manual_index}"
        record = EventRecord(
            time=elapsed,
            kind="Manual",
            label=text,
            source="mlg",
            original_label=text,
        )
        if isinstance(self.recorder, AsyncMlgWriter):
            marker = MlgMarker(
                recording_id=self.recorder.recording_id,
                elapsed=elapsed,
                message=text,
            )
            self._submit_mlg_row(marker)
        else:
            try:
                self.recorder.append_marker(text, elapsed)
            except (OSError, ValueError) as error:
                recorder = self.recorder
                self.recorder = None
                self.recording_clock = None
                self.bus_recording.stop()
                self._notify_record_state()
                self.recording_failed(recorder, error)
                return None
        self._live_manual_markers.append(record)
        self.live_events.append(record)
        if self._live_trc_path is not None:
            try:
                dashboard_events.save_sidecar(
                    self._live_trc_path,
                    self._live_manual_markers,
                    self._live_marker_renames,
                )
            except OSError as error:
                self.log.warning("failed to persist TRC marker sidecar: %s", error)
        return record

    def events(self) -> tuple[EventRecord, ...]:
        """Return events for the active replay or the current/most-recent live capture."""
        if self.player is not None:
            return self.player.timeline.events
        return tuple(self.live_events)

    def rename_marker(self, event: EventRecord, new_label: str) -> EventRecord | None:
        """Rename a manual marker and persist via sidecar JSON without mutating raw logs."""
        cleaned = str(new_label).strip()
        if not event.is_manual or not cleaned:
            return None
        if self.player is not None:
            return self.player.timeline.rename_marker(event, cleaned)
        updated: EventRecord | None = None
        for idx, item in enumerate(self.live_events):
            if (
                item.is_manual
                and abs(item.time - event.time) <= 1e-6
                and item.rename_key == event.rename_key
            ):
                updated = EventRecord(
                    time=item.time,
                    kind="Manual",
                    label=cleaned,
                    source=item.source,
                    original_label=item.original_label,
                )
                self.live_events[idx] = updated
                break
        if updated is None:
            return None
        for idx, item in enumerate(self._live_manual_markers):
            if abs(item.time - event.time) <= 1e-6 and item.rename_key == event.rename_key:
                self._live_manual_markers[idx] = updated
                break
        self._live_marker_renames[event.rename_key] = cleaned
        target_path = self._live_trc_path or self._live_mlg_path
        if target_path is not None and target_path.parent.exists():
            try:
                dashboard_events.save_sidecar(
                    target_path,
                    self._live_manual_markers,
                    self._live_marker_renames,
                )
            except OSError as error:
                self.log.warning("failed to persist renamed marker sidecar: %s", error)
        return updated

    def add_snapshot_listener(
        self, listener: Callable[[dict[str, float], float, bool], None]
    ) -> None:
        """Register a toolkit-free listener invoked on live snapshots, replay steps, and seeks."""
        if listener not in self._snapshot_listeners:
            self._snapshot_listeners.append(listener)

    def remove_snapshot_listener(
        self, listener: Callable[[dict[str, float], float, bool], None]
    ) -> None:
        if listener in self._snapshot_listeners:
            self._snapshot_listeners.remove(listener)

    def _current_numeric_values(self) -> dict[str, float]:
        if not hasattr(self.model, "numeric_values"):
            return {}
        numeric = self.model.numeric_values()
        if self.virtual_engine is not None and self.virtual_engine.keys:
            active_cfg = getattr(self.model, "page_configuration_id", None)
            evaluated = self.virtual_engine.evaluate_all(
                numeric.get,
                active_config_id=active_cfg,
                check_dynamic_page=active_cfg is not None,
            )
            for vkey, val in evaluated.items():
                if val is not None and math.isfinite(val):
                    numeric[vkey] = val
        return numeric

    def _notify_snapshot_listeners(
        self, values: dict[str, float], timestamp: float, *, is_seek: bool = False
    ) -> None:
        for listener in tuple(self._snapshot_listeners):
            listener(values, timestamp, is_seek)

    def _record_live_sample(self, now: float) -> None:
        if self.player is not None:
            return
        if not hasattr(self.model, "numeric_values"):
            return
        if self._live_time_origin is None:
            self._live_time_origin = now
        sample_time = max(0.0, now - self._live_time_origin)
        numeric = self._current_numeric_values()
        self.history.append(sample_time, numeric)
        if self._snapshot_listeners:
            self._notify_snapshot_listeners(numeric, sample_time, is_seek=False)

    def series_window(
        self,
        channel_keys,
        t_start: float | None = None,
        t_end: float | None = None,
        *,
        window_seconds: float = 30.0,
        max_points: int | None = None,
    ) -> SeriesWindow:
        """Query a time-aligned window of channels from replay or live history."""
        keys = tuple(channel_keys)
        if self.player is not None:
            series = self.player.timeline.series
            hi = self.player.position if t_end is None else float(t_end)
            lo = max(0.0, hi - window_seconds) if t_start is None else float(t_start)
            if series is None:
                return SeriesWindow(
                    times=(),
                    series={key: () for key in keys},
                    gaps=(),
                    t_start=lo,
                    t_end=hi,
                )
            return series.query(
                keys,
                lo,
                hi,
                virtual_engine=self.virtual_engine,
                max_points=max_points,
            )
        latest = self.history.latest_time
        hi = (0.0 if latest is None else latest) if t_end is None else float(t_end)
        lo = max(0.0, hi - window_seconds) if t_start is None else float(t_start)
        return self.history.query(keys, lo, hi, max_points=max_points)

    def range_stats(
        self,
        channel_keys,
        t_start: float | None = None,
        t_end: float | None = None,
        *,
        window_seconds: float = 30.0,
    ) -> dict[str, ChannelStats]:
        """Compute Min/Max/Mean statistics for channels over the active window."""
        window = self.series_window(
            channel_keys,
            t_start,
            t_end,
            window_seconds=window_seconds,
        )
        return {
            key: dashboard_events.compute_stats(values)
            for key, values in window.series.items()
        }

    def control_ready(self) -> bool:
        """Report whether an active PCAN connection or the demo source
        takes control frames."""
        if (
            self.control_requests is None
            or self.worker is None
            or not self.worker.is_alive()
        ):
            self.set_control_status(
                "Control error: connect PCAN or start DEMO first"
            )
            return False
        if not self.control_active:
            self.set_control_status(
                "Control error: reconnect with ACK enabled"
            )
            return False
        return True

    def _submit_control_batch(
        self,
        batch: tuple[ControlRequest, ...],
        *,
        before_publish: Callable[[], None] | None = None,
    ) -> str:
        requests = self.control_requests
        if requests is None:
            return "closed"
        if isinstance(requests, ControlMailbox):
            return requests.try_submit_batch(batch, before_publish=before_publish)
        free = requests.maxsize - requests.qsize()
        if free < len(batch):
            return "full"
        if before_publish is not None:
            before_publish()
        for item in batch:
            requests.put_nowait(item)
        return "accepted"

    def toggle_stream(self) -> bool:
        return self.send_stream_command(self.stream_command)

    def toggle_autostart(self) -> bool:
        enabled = self.model.telemetry_autostart_enabled
        unknown = enabled is None
        if unknown:
            enabled = self.autostart_desired
        command = "autostart_off" if enabled else "autostart_on"
        queued = self.send_stream_command(command)
        if queued and unknown:
            self.autostart_desired = not enabled
        return queued

    def autostart_face(self) -> tuple[str, bool]:
        enabled = self.model.telemetry_autostart_enabled
        saved = self.model.telemetry_autostart_saved
        if enabled is None or saved is None:
            return "AUTO", False
        if enabled:
            return ("AUTO ON" if saved else "AUTO..."), True
        return ("AUTO OFF" if saved else "AUTO..."), False

    def send_stream_command(self, command: str) -> bool:
        if not self.control_ready():
            return False
        try:
            can_id, payload = can_telemetry_schema.control_frame(
                self.model.decoder.schema,
                self.model.can_id,
                command,
            )
        except ValueError as error:
            self.set_control_status(f"Control error: {error}")
            return False
        req_id = self._allocate_request_id()
        result = self._submit_control_batch(
            (ControlRequest(command, can_id, payload, request_id=req_id),)
        )
        if result == "full":
            self.set_control_status("Control error: command queue is full")
            return False
        if result != "accepted":
            self.set_control_status("Control error: command queue is busy")
            return False
        self.set_control_status(f"Control: {command.upper()} queued")
        return True

    def set_page_resend(self, enabled: bool) -> OSError | None:
        error = self.store_settings(page_resend=bool(enabled))
        state = "on" if enabled else "off"
        self.set_control_status(f"Control: restart resend {state}")
        return error

    def current_page_profile(self, now: float | None = None) -> bool:
        decoder = self.model.decoder
        last = self.model.last_snapshot_monotonic
        timeout = self._page_freshness_timeout()
        current = self.clock.monotonic() if now is None else now
        return (
            last is not None
            and current - last <= timeout
            and decoder.schema_verified
            and decoder.reported_identity == decoder.expected_identity
        )

    def matching_page_frames(self, now: float | None = None):
        if self.demo_source:
            rom = "JK08A"
        elif (
            self.page_identity_valid is not None
            and self.page_identity_valid.is_set()
            and self.current_page_profile(now)
        ):
            rom = self.page_rom
        else:
            return None
        frames = can_telemetry_schema.configuration_target(
            self.configuration_frames, rom
        )
        if frames is not None and frames.get("profile") == self.model.decoder.profile["name"]:
            return frames
        return None

    def clear_page_identity(self) -> None:
        if self.page_identity_valid is not None:
            self.page_identity_valid.clear()
        self.page_identity_valid = None
        self.page_lease_id = None
        self.page_rom = None
        self.page_identity_pending = False
        self.page_identity_request_id = None
        self.page_resend_pending = False
        self._publish_source_gate()

    def verify_page_identity(self, now: float | None = None) -> bool:
        if not self.control_ready() or self.page_identity_pending:
            return False
        if self.page_request is not None and self.page_request.active:
            self.set_control_status(
                "Control error: wait for the active page request to finish"
            )
            return False
        if self.page_run is None or not self.current_page_profile(now):
            self.set_control_status(
                "Control error: start the current telemetry profile before verifying ECU ROM"
            )
            return False
        req_id = self._allocate_request_id()
        result = self._submit_control_batch(
            (
                ControlRequest(
                    IDENTIFY_ECU,
                    CALIBRATION_REQUEST_ID,
                    CALIBRATION_REQUEST,
                    identity_run=self.page_run,
                    request_id=req_id,
                ),
            )
        )
        if result == "full":
            self.set_control_status("Control error: command queue is full")
            return False
        if result != "accepted":
            self.set_control_status("Control error: command queue is busy")
            return False
        self.clear_page_identity()
        self.page_identity_pending = True
        self.page_identity_request_id = req_id
        self.set_control_status("Control: reading ECU calibration identity")
        return True

    def note_ecu_identity(
        self,
        identity: EcuIdentity,
        now: float | None = None,
    ) -> None:
        if not self.page_identity_pending or identity.run != self.page_run:
            return
        if (
            identity.request_id is not None
            and self.page_identity_request_id is not None
            and identity.request_id != self.page_identity_request_id
        ):
            return
        self.page_identity_pending = False
        self.page_identity_request_id = None
        resend, self.page_resend_pending = self.page_resend_pending, False
        if not self.current_page_profile(now):
            self.set_control_status(
                "Control error: current telemetry identity was lost"
            )
            return
        rom = identified_rom(self.configuration_frames, identity.calibration_ids)
        if rom is None:
            detail = ", ".join(identity.calibration_ids)
            self.set_control_status(
                f"Control error: no page configurations match ECU calibration {detail}"
                if detail
                else "Control error: ECU calibration identity unavailable"
            )
            return
        self.page_rom = rom
        self.page_identity_valid = threading.Event()
        self.page_identity_valid.set()
        self._next_lease_id += 1
        self.page_lease_id = self._next_lease_id
        self._publish_source_gate()
        self.set_control_status(f"Control: ECU ROM {rom} verified")
        if resend and self.page_memory_rom == rom and self.settings.page_resend:
            self.send_page_configuration(self.page_memory, resent=True, now=now)

    def send_page_configuration(
        self,
        configuration_id: int,
        *,
        resent: bool = False,
        now: float | None = None,
    ) -> bool:
        """Queue the frames that install one configuration of the dynamic
        page; one transaction is active at a time."""
        if not self.control_ready():
            return False
        if self.page_request is not None and self.page_request.active:
            self.set_control_status(
                "Control error: a page configuration request is already in progress"
            )
            return False
        try:
            if self.configuration_frames is None:
                raise ValueError("the configuration frames are not loaded")
            document = self.matching_page_frames(now)
            if document is None:
                raise ValueError("no page configurations match a verified ECU ROM")
            can_id, frames = can_telemetry_schema.configuration_commands(
                document,
                self.model.decoder.profile,
                self.model.can_id,
                configuration_id,
            )
        except ValueError as error:
            self.set_control_status(f"Control error: {error}")
            return False
        req_id = self._allocate_request_id()
        lease_id = None if self.demo_source else self.page_lease_id
        batch = tuple(
            ControlRequest(
                command,
                can_id,
                payload,
                PAGE_FRAME_SPACING,
                identity_run=self.page_run,
                identity_valid=self.page_identity_valid,
                request_id=req_id,
                frame_index=index,
                lease_id=lease_id,
                final=(index == len(frames) - 1),
            )
            for index, (command, payload) in enumerate(frames)
        )
        result = self._submit_control_batch(
            batch,
            before_publish=lambda: self._publish_source_gate(page_tx_id=req_id),
        )
        if result == "full":
            self.set_control_status("Control error: command queue is full")
            return False
        if result != "accepted":
            self.set_control_status("Control error: command queue is busy")
            return False
        if configuration_id == 0:
            self.page_memory = None
            self.page_memory_rom = None
        current = self.clock.monotonic() if now is None else now
        self.page_request = PageTx(
            request_id=req_id,
            generation=self.generation,
            producer_run=self.page_run,
            lease_id=lease_id,
            configuration_id=configuration_id,
            resent=resent,
            admitted_at=current,
            dispatch_by=current + len(frames) * PAGE_FRAME_SPACING + PAGE_ECHO_TIMEOUT,
            phase="queued",
        )
        self.page_echo_reported = None
        label = self.model.configuration_labels[configuration_id]
        if resent:
            self.set_control_status(
                "Control: an ECU restart reset the page to Default;"
                f" page configuration {label} resent"
            )
        else:
            self.set_control_status(f"Control: page configuration {label} queued")
        return True

    def evaluate_page_timeouts(self, watermark: float) -> None:
        request = self.page_request
        if request is None or not request.active:
            return
        if request.phase == "queued" and watermark > request.dispatch_by:
            self.page_request = replace(request, phase="not_echoed")
            self._publish_source_gate()
        elif (
            request.phase == "wait_echo"
            and request.echo_by is not None
            and watermark > request.echo_by
        ):
            self.page_request = replace(request, phase="not_echoed")
            self._publish_source_gate()

    def page_echo(self, now: float) -> str | None:
        request = self.page_request
        if request is None:
            return None
        if request.phase == "confirmed":
            return "confirmed"
        if request.phase in {"not_echoed", "failed", "cancelled"}:
            return "not echoed"
        reference = now if self._last_watermark is None else self._last_watermark
        return "not echoed" if reference > request.deadline else "waiting"

    def note_page_frame(
        self,
        command: str,
        sent: bool,
        *,
        request_id: int | None = None,
        sequence: int | None = None,
        sent_at: float | None = None,
        accepted_at: float | None = None,
        state: str | None = None,
    ) -> None:
        request = self.page_request
        if request is None or not request.active:
            return
        if request_id is not None and request_id != request.request_id:
            return
        if request_id is None and command not in PAGE_FINAL_COMMANDS and not command.startswith("page-"):
            return
        if not sent:
            next_phase: PagePhase = "cancelled" if state == "cancelled" else "failed"
            self.page_request = replace(request, phase=next_phase)
            self._publish_source_gate()
            return
        if command not in PAGE_FINAL_COMMANDS:
            return
        anchor = (
            sent_at
            if sent_at is not None
            else (accepted_at if accepted_at is not None else self.clock.monotonic())
        )
        self.page_request = replace(
            request,
            phase="wait_echo",
            committed_sequence=sequence,
            echo_by=anchor + PAGE_ECHO_TIMEOUT,
        )

    def note_page_snapshot(
        self,
        snapshot=None,
        *,
        sequence: int | None = None,
        accepted_at: float | None = None,
    ) -> None:
        request = self.page_request
        if request is None or request.phase != "wait_echo":
            return
        if (
            sequence is not None
            and request.committed_sequence is not None
            and sequence <= request.committed_sequence
        ):
            return
        if (
            accepted_at is not None
            and request.echo_by is not None
            and accepted_at > request.echo_by
        ):
            return
        if snapshot is not None:
            if not getattr(snapshot, "schema_verified", False):
                return
            if request.producer_run is not None and snapshot.run != request.producer_run:
                return
            selector = snapshot.fields.get(self.model.configuration_field)
            if selector is None or (selector & 0x7F) != request.configuration_id:
                return
        elif self.model.page_configuration_id != request.configuration_id:
            return
        self.page_request = replace(request, phase="confirmed")
        if request.configuration_id:
            self.page_memory = request.configuration_id
            self.page_memory_rom = self.page_rom
        self._publish_source_gate()

    def note_page_restart(
        self,
        snapshot: SnapshotRecord,
        now: float | None = None,
    ) -> None:
        run, self.page_run = self.page_run, snapshot.run
        if run is not None and snapshot.run != run:
            self.page_request = None
            self.clear_page_identity()
            self.page_restart = True
        else:
            self._publish_source_gate()
        echoed = self.model.page_configuration_id
        if echoed is None:
            return
        restarted, self.page_restart = self.page_restart, False
        previous, self.page_echoed = self.page_echoed, echoed
        if echoed != 0 or self.page_memory is None:
            return
        label = self.model.configuration_labels[self.page_memory]
        if not restarted:
            if previous:
                self.set_control_status(
                    "Control error: the ECU reset the page to Default"
                    f" without a restart; {label} is not resent"
                )
            return
        if not self.settings.page_resend:
            self.set_control_status(
                "Control: an ECU restart reset the page to Default;"
                " restart resend is off"
            )
            return
        if self.demo_source:
            self.send_page_configuration(self.page_memory, resent=True, now=now)
        elif self.page_memory_rom is not None:
            self.page_resend_pending = self.verify_page_identity(now=now)

    def report_page_echo(self, now: float) -> None:
        state = self.page_echo(now)
        if state in (None, "waiting") or state == self.page_echo_reported:
            return
        self.page_echo_reported = state
        label = self.model.configuration_labels[
            self.page_request.configuration_id
        ]
        if self.page_request.resent:
            label = f"{label} (resent)"
        if state == "confirmed":
            self.set_control_status(f"Control: page configuration {label} echoed")
        else:
            self.set_control_status(
                f"Control error: page configuration {label} not echoed"
            )

    def page_metric(self, key: str, now: float | None = None):
        model = self.model
        if key == "page_configuration":
            return model.page_configuration_label
        if key == "page_group":
            if model.page_configuration_id is None:
                return None
            return model.page_configuration >> 7
        if key == "page_request":
            if self.page_request is None:
                return None
            label = model.configuration_labels[
                self.page_request.configuration_id
            ]
            if self.page_request.resent:
                return f"{label}, resent after restart"
            return label
        if key == "page_resend":
            if not self.settings.page_resend:
                return "off"
            if self.page_memory is None:
                return "on"
            return f"on: {model.configuration_labels[self.page_memory]}"
        if key == "page_echo":
            current = self.clock.monotonic() if now is None else now
            return self.page_echo(current)
        return model.decoder.unknown_configurations

    def metric_value(self, key: str, now: float | None = None):
        if key.startswith("fx:") and self.virtual_engine is not None:
            numeric = self.model.numeric_values()
            active_cfg = getattr(self.model, "page_configuration_id", None)
            return self.virtual_engine.evaluate(
                key,
                numeric.get,
                active_config_id=active_cfg,
                check_dynamic_page=active_cfg is not None,
            )
        if key == "selected_map":
            return self.model.selected_map
        if key in PAGE_METRICS:
            return self.page_metric(key, now=now)
        if key in RUN_METRICS:
            run = self.model.drive.acceleration.run(RUN_METRICS[key])
            return None if run.last is None else run.last.seconds
        if key == "rpm":
            return self.model.value("rpm", self.model.stock_rpm)
        if key == "stock_rpm":
            return self.model.stock_rpm
        if key == "vehicle_speed_kmh":
            return self.model.vehicle_speed_kmh
        if key == "gear":
            return self.model.gear
        if key == "tcm_gear":
            return self.model.tcm_gear
        if key == "ascd_button":
            return self.model.ascd_button
        if key == "dashboard_state":
            return self.model.dashboard_state
        if key in {"gps_lat", "gps_lon", "gps_status"}:
            return getattr(self.model, key)
        if key == "injection_average_ms":
            values = [
                self.model.value(f"injection_{index}")
                for index in range(6)
            ]
            values = [
                value
                for value in values
                if isinstance(value, (int, float)) and math.isfinite(value)
            ]
            return sum(values) / len(values) if values else None
        return self.model.value(key)

    def describe_metric(self, key: str) -> str:
        """What a metric means; the selected map adds its source."""
        text = self.presentation.describe(key)
        if key == "selected_map":
            if self.model.telemetry_map is None:
                source = f"Last observation: {self.model.drive.map.reason}."
            else:
                source = f"Source: {TELEMETRY_MAP_SOURCE}."
            text = f"{text}\n\n{source}"
        return text

    def snapshot(self, now: float | None = None) -> ViewSnapshot:
        """Build an immutable view snapshot and advance paint-tick state."""
        current = self.clock.monotonic() if now is None else now
        raw_text = None
        if self.bus_recording.writer is not None:
            raw_text = self.bus_recording.status()
            self.raw_record_status = raw_text

        stats = self.model.stats(current)
        age = stats.last_snapshot_age
        if self.source_state == "error":
            status = StatusBadge("ERROR", "red")
        elif self.source_state not in {"connected"}:
            status = StatusBadge(self.source_state.upper(), "muted")
        elif self.player is not None and not self.player.playing:
            status = StatusBadge("PAUSED", "amber")
        elif (
            not self.model.schema_verified
            and self.model.decoder.reported_identity is not None
            and self.model.decoder.reported_identity
            not in self.model.decoder.accepted_identities
        ):
            status = StatusBadge("SCHEMA MISMATCH", "red")
        elif age is None:
            status = StatusBadge(f"WAITING FOR 0x{self.model.can_id:03X}", "amber")
        elif age > 0.5:
            status = StatusBadge(f"STALE {age:.1f}s", "red")
        elif not self.model.schema_verified:
            status = StatusBadge("WAITING FOR HEALTH CONTEXT", "amber")
        else:
            status = StatusBadge("LIVE", "green")

        new_group = stats.completed_groups != self.last_ui_group
        self.last_ui_group = stats.completed_groups
        hero_series = []
        for key in self.settings.hero:
            history = self.hero_history.get(key)
            if history is None:
                history = deque(maxlen=HERO_HISTORY_LIMIT)
                self.hero_history[key] = history
            if new_group:
                value = self.metric_value(key, now=current)
                if isinstance(value, (int, float)) and math.isfinite(value):
                    history.append(float(value))
            hero_series.append((key, tuple(history)))

        self.report_page_echo(current)

        flags = self.model.telemetry_status_flags
        active_flags = ",".join(
            name for name, active in flags.items() if active
        )
        health = HealthCounters(
            tick=self.model.last_tick if self.model.last_tick is not None else "--",
            groups=stats.completed_groups,
            mismatch=stats.schema_mismatches,
            errors=stats.error_frames,
            overrun=self.model.value("snapshot_overrun_count", "--"),
            tx_abort=self.model.value("tx_abort_count", "--"),
            flags=(active_flags or "none") if self.model.schema_verified else "--",
        )
        runs = tuple(
            RunSummary(
                name=run.name,
                elapsed=run.elapsed(),
                last=None if run.last is None else run.last.seconds,
                best=None if run.best is None else run.best.seconds,
            )
            for run in self.model.drive.acceleration.runs
        )

        return ViewSnapshot(
            generated_at=current,
            source_active=self.source_is_active(),
            source_state=self.source_state,
            source_detail=self.source_detail,
            status=status,
            schema_text=schema_status(self.model),
            rate_text=(
                f"Groups: {stats.snapshot_hz:5.1f} Hz | "
                f"Frames: {stats.telemetry_frame_hz:6.1f} Hz"
            ),
            loss_text=(
                f"Loss: {stats.missed_snapshots} | "
                f"Incomplete: {stats.incomplete_groups} | "
                f"Malformed: {stats.malformed_frames} | "
                f"Restarts: {stats.producer_restarts} | "
                f"Source drops: {self.source_drops}"
            ),
            raw_record_text=raw_text,
            autostart_face=self.autostart_face(),
            new_group=new_group,
            completed_groups=stats.completed_groups,
            health=health,
            runs=runs,
            hero_series=tuple(hero_series),
        )

    def completed_groups(self, now: float | None = None) -> int:
        current = self.clock.monotonic() if now is None else now
        return self.model.stats(current).completed_groups

    def _sync_drop_stats(self) -> None:
        if self.active_source_port is None:
            return
        stats = self.inbox.try_stats(self.active_source_port)
        if stats is not None and stats.port_frame_limit_drops is not None:
            self.source_drops = stats.port_frame_limit_drops

    @property
    def close_ready(self) -> bool:
        return self.closing and not self._pending_resources

    @property
    def pending_resources(self) -> tuple[Origin, ...]:
        return tuple(
            sorted(
                self._pending_resources,
                key=lambda item: (item.resource, item.instance_id),
            )
        )

    def _handle_worker_event(self, envelope: Envelope) -> None:
        origin = envelope.origin
        event = envelope.event
        resource = origin.resource

        if resource == "mlg":
            active = origin.instance_id == self._active_recording_id
            if isinstance(event, WriterReady):
                return
            if isinstance(event, WriterSaved):
                self._pending_resources.discard(origin)
                if active:
                    self.recorder = None
                    self.recording_clock = None
                    self._active_recording_id = None
                    self._notify_record_state()
                if event.records:
                    status = (
                        f"MLG: saved {event.output.name}, {event.records} snapshots"
                    )
                    self.log.info(
                        "recording saved: %s, %d snapshots",
                        event.output,
                        event.records,
                    )
                else:
                    detail = (
                        "existing file unchanged"
                        if event.output_existed
                        else "file not created"
                    )
                    status = f"MLG: no complete snapshots, {detail}"
                if active or self.recorder is None:
                    self._set_record_status(status)
                self._emit_notice(
                    origin_sequence=envelope.sequence,
                    origin=origin,
                    retired=not active and self.recorder is not None,
                    kind="recording",
                    severity="info",
                    detail=status,
                    retained=event.output if event.records else None,
                )
            elif isinstance(event, WriterFailed):
                if event.terminal:
                    self._pending_resources.discard(origin)
                if active:
                    self.recorder = None
                    self.recording_clock = None
                    self._active_recording_id = None
                    self._deferred_mlg_row = None
                    self.bus_recording.stop()
                    self._notify_record_state()
                if event.retained is None:
                    status = f"MLG error: {event.detail}"
                    self.log.error(
                        "recording failed without retained data: %s",
                        event.detail,
                    )
                else:
                    status = f"MLG incomplete: {event.retained}"
                    self.log.error(
                        "incomplete recording retained at %s: %s",
                        event.retained,
                        event.detail,
                    )
                if event.close_error is not None:
                    self.log.error(
                        "recording stream close failed: %s",
                        event.close_error,
                    )
                if active or self.recorder is None:
                    self._set_record_status(status)
                self._emit_notice(
                    origin_sequence=envelope.sequence,
                    origin=origin,
                    retired=not active and self.recorder is not None,
                    kind="recording",
                    severity="error",
                    detail=status,
                    retained=event.retained,
                )
            return

        if resource == "trc":
            if isinstance(event, WriterSaved):
                self._pending_resources.discard(origin)
                if self.bus_recording.writer is not None:
                    self._set_raw_record_status(self.bus_recording.status())
            elif isinstance(event, WriterFailed):
                if event.terminal:
                    self._pending_resources.discard(origin)
                if self.bus_recording.writer is not None:
                    self._set_raw_record_status(self.bus_recording.status())
                self._emit_notice(
                    origin_sequence=envelope.sequence,
                    origin=origin,
                    retired=origin.instance_id != self._active_recording_id,
                    kind="recording",
                    severity="error",
                    detail=event.detail,
                    retained=event.retained,
                )
            return

        if resource == "feed":
            active = origin.instance_id == self._feed_id and self.feed is not None
            if isinstance(event, WriterReady):
                return
            if isinstance(event, FeedProgress):
                if active and isinstance(self.feed, AsyncFeedWorker):
                    host, port_num = self.feed.endpoint
                    if event.errors:
                        text = (
                            f"Feed: udp {host}:{port_num}, {event.sent} sent, "
                            f"{event.errors} errors"
                        )
                    else:
                        text = f"Feed: udp {host}:{port_num}, {event.sent} sent"
                    self._set_feed_status(text)
            elif isinstance(event, WriterFailed):
                if event.terminal:
                    self._pending_resources.discard(origin)
                    if active:
                        self.feed = None
                        self._publish_feed_gate(enabled=False)
                        self._set_feed_status(f"Feed: {event.detail}")
                self._emit_notice(
                    origin_sequence=envelope.sequence,
                    origin=origin,
                    retired=not active,
                    kind="feed",
                    severity="error",
                    detail=event.detail,
                )
            elif isinstance(event, WorkerExited):
                self._pending_resources.discard(origin)
            return

        if resource == "excerpt":
            if isinstance(event, WriterSaved):
                self._pending_resources.discard(origin)
                name = event.output.name if event.output is not None else ""
                self._set_replay_note(f"saved {name}")
                self.log.info(
                    "loop saved to %s, %d records",
                    event.output,
                    event.records,
                )
                self._emit_notice(
                    origin_sequence=envelope.sequence,
                    origin=origin,
                    retired=False,
                    kind="export",
                    severity="info",
                    detail=f"saved {name}",
                    retained=event.output,
                )
            elif isinstance(event, WriterFailed):
                if event.terminal:
                    self._pending_resources.discard(origin)
                self._set_replay_note(f"loop not saved: {event.detail}")
                self.log.error("loop not saved: %s", event.detail)
                self._emit_notice(
                    origin_sequence=envelope.sequence,
                    origin=origin,
                    retired=False,
                    kind="export",
                    severity="error",
                    detail=f"loop not saved: {event.detail}",
                )
            return

        if resource == "settings":
            if isinstance(event, WriterFailed):
                self._emit_notice(
                    origin_sequence=envelope.sequence,
                    origin=origin,
                    retired=False,
                    kind="settings",
                    severity="warning",
                    detail=event.detail,
                )
                if self._on_settings_error is not None:
                    self._on_settings_error(event.output, event.detail)
            elif isinstance(event, WorkerExited):
                self._pending_resources.discard(origin)

    def _offer_feed_snapshot(self) -> None:
        feed = self.feed
        if feed is None:
            return
        if isinstance(feed, AsyncFeedWorker):
            if not getattr(self.model, "schema_verified", False):
                return
            values = live_feed.feed_values(self.model, self.feed_channels)
            if not values:
                return
            datagram = live_feed.encode(values)
            feed.try_offer(
                FeedPacket(
                    feed_id=feed.feed_id,
                    generation=self.generation,
                    verification_epoch=self._verification_epoch,
                    datagram=datagram,
                )
            )
            return
        feed.publish(self.model)
        self._set_feed_status(f"Feed: {feed.status()}")

    def pump_step(
        self,
        budget: PumpBudget | None = None,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_open_replay: Callable[[object], None] | None = None,
        on_record_snapshot: Callable[[FrameRecord, float], None] | None = None,
        on_advance_replay: Callable[[float], bool] | None = None,
        on_publish_feed: Callable[[DashboardModel], None] | None = None,
        now: float | None = None,
        consume_notices: bool = True,
    ) -> PumpResult:
        """Process one bounded slice of inbox events and replay work."""
        effective = PumpBudget() if budget is None else budget
        start_ns = time.perf_counter_ns()
        current = self.clock.monotonic() if now is None else now
        new_snapshot = False
        stop_recording_fn = (
            self.stop_recording if on_stop_recording is None else on_stop_recording
        )
        open_replay_fn = (
            self.open_replay if on_open_replay is None else on_open_replay
        )
        record_snapshot_fn = (
            self.record_snapshot if on_record_snapshot is None else on_record_snapshot
        )

        if self._deferred_mlg_row is not None:
            deferred = self._deferred_mlg_row
            self._deferred_mlg_row = None
            if not self._submit_mlg_row(deferred):
                result = PumpResult(
                    new_snapshot=False,
                    notices=self.drain_notices() if consume_notices else (),
                    more_work=True,
                    close_ready=self.close_ready,
                    consumed_events=0,
                    consumed_replay_items=0,
                )
                self.last_pump_result = result
                return result

        processed = 0
        inbox_more = False
        while processed < effective.max_events:
            if processed > 0 and self._budget_exhausted(start_ns, effective.max_ns):
                inbox_more = True
                break
            pulled = self.inbox.try_pop()
            if pulled.kind == "busy":
                inbox_more = True
                break
            if pulled.kind == "empty":
                self._last_watermark = pulled.observed_at
                if pulled.observed_at is not None:
                    self.evaluate_page_timeouts(pulled.observed_at)
                break
            envelope = pulled.envelope
            processed += 1
            if envelope.origin.resource != "source":
                self._handle_worker_event(envelope)
                self._last_watermark = envelope.accepted_at
                self.evaluate_page_timeouts(envelope.accepted_at)
                continue
            if envelope.origin.generation != self.generation:
                if isinstance(envelope.event, WorkerExited):
                    self._pending_resources.discard(envelope.origin)
                    self._handle_retired_source_event(envelope)
                elif isinstance(envelope.event, FrameRecord):
                    self.stale_discards += 1
                else:
                    self._handle_retired_source_event(envelope)
                continue
            event = envelope.event
            if isinstance(event, WorkerExited):
                self._pending_resources.discard(envelope.origin)
            elif isinstance(event, SourceStatus):
                self.set_source_status(event.state, event.detail)
                if event.state == "connected":
                    # Live frames carry source time from the moment the
                    # source opened; the bus silence before the first frame
                    # tells a controller start from a running stream.
                    open_at = event.at if event.at is not None else current
                    self.model.clock = FrameClock(open_at)
                if event.state in {"stopped", "error"}:
                    self.clear_page_identity()
                    stop_recording_fn()
            elif isinstance(event, EcuIdentity):
                self.note_ecu_identity(event, now=current)
            elif isinstance(event, ControlStatus):
                sent = event.state == "sent"
                prefix = "Control" if sent else "Control error"
                self.set_control_status(f"{prefix}: {event.detail}")
                (self.log.info if sent else self.log.error)(
                    "control %s: %s",
                    event.command,
                    event.detail,
                )
                if sent and event.command in {"start", "stop"}:
                    self.set_stream_command(
                        "stop" if event.command == "start" else "start"
                    )
                self.note_page_frame(
                    event.command or "",
                    sent,
                    request_id=event.request_id,
                    sequence=envelope.sequence,
                    sent_at=event.sent_at,
                    accepted_at=envelope.accepted_at,
                    state=event.state,
                )
            elif isinstance(event, ReplayLoaded):
                open_replay_fn(event.timeline)
            elif isinstance(event, FrameRecord):
                frame_now = (
                    event.received_monotonic
                    if event.received_monotonic is not None
                    else envelope.accepted_at
                )
                snapshot = self.model.process_frame(event, now=frame_now)
                verified_now = bool(getattr(self.model, "schema_verified", False))
                if verified_now != self._last_schema_verified:
                    self._last_schema_verified = verified_now
                    self._verification_epoch += 1
                    self._publish_feed_gate()
                if (
                    self.page_identity_valid is not None
                    and not self.current_page_profile(now=frame_now)
                ):
                    self.clear_page_identity()
                if snapshot is not None:
                    new_snapshot = True
                    self.note_page_restart(snapshot, now=frame_now)
                    self.note_page_snapshot(
                        snapshot,
                        sequence=envelope.sequence,
                        accepted_at=envelope.accepted_at,
                    )
                    self._record_live_sample(frame_now)
                    record_snapshot_fn(event, frame_now)
            self._last_watermark = envelope.accepted_at
            self.evaluate_page_timeouts(envelope.accepted_at)
            if self._deferred_mlg_row is not None:
                inbox_more = True
                break
        else:
            if effective.max_events > 0:
                inbox_more = True

        self._sync_drop_stats()
        consumed_replay = 0
        replay_more = False
        if on_advance_replay is not None:
            new_snapshot = on_advance_replay(current) or new_snapshot
        elif self._pending_seek is not None:
            stepped, seek_more, _committed = self._step_pending_seek(
                max_items=effective.max_replay_items,
                start_ns=start_ns,
                max_ns=effective.max_ns,
                host_now=current,
            )
            consumed_replay += stepped
            replay_more = seek_more
        elif self.player is not None and self._deferred_mlg_row is None:
            snap, stepped, more = self._advance_replay_budgeted(
                current,
                max_items=effective.max_replay_items,
                start_ns=start_ns,
                max_ns=effective.max_ns,
            )
            new_snapshot = snap or new_snapshot
            consumed_replay += stepped
            replay_more = more
        if new_snapshot:
            if on_publish_feed is not None:
                on_publish_feed(self.model)
            else:
                self._offer_feed_snapshot()
        result = PumpResult(
            new_snapshot=new_snapshot,
            notices=self.drain_notices() if consume_notices else (),
            more_work=(
                inbox_more
                or replay_more
                or self._deferred_mlg_row is not None
                or self._pending_seek is not None
            ),
            close_ready=self.close_ready,
            consumed_events=processed,
            consumed_replay_items=consumed_replay,
        )
        self.last_pump_result = result
        return result

    def pump(
        self,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_open_replay: Callable[[object], None] | None = None,
        on_record_snapshot: Callable[[FrameRecord, float], None] | None = None,
        on_advance_replay: Callable[[float], bool] | None = None,
        on_publish_feed: Callable[[DashboardModel], None] | None = None,
        now: float | None = None,
        max_events: int = DEFAULT_DRAIN_LIMIT,
    ) -> bool:
        result = self.pump_step(
            PumpBudget(
                max_events=max_events,
                max_replay_items=MAX_ITEMS_PER_STEP,
                max_ns=0,
            ),
            on_stop_recording=on_stop_recording,
            on_open_replay=on_open_replay,
            on_record_snapshot=on_record_snapshot,
            on_advance_replay=on_advance_replay,
            on_publish_feed=on_publish_feed,
            now=now,
            consume_notices=False,
        )
        return result.new_snapshot

    def request_close(self) -> None:
        """Idempotently request teardown of all active sources, writers, and feed."""
        if self.closing:
            return
        self.closing = True
        self.stop_source()
        self._stop_current_feed()
        if self._settings_writer is not None:
            self._settings_writer.request_close()

    def wait_background(self, timeout: float = 2.0) -> bool:
        """Wait for queued settings writes and one-shot excerpt exports to settle."""
        deadline = time.monotonic() + timeout
        if self._settings_writer is not None:
            remaining = max(0.0, deadline - time.monotonic())
            if not self._settings_writer.wait_idle(remaining):
                return False
        while True:
            self.pump()
            has_excerpt = any(
                origin.resource == "excerpt" for origin in self._pending_resources
            )
            if not has_excerpt:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)

    def drain_until_idle(self, timeout: float = 2.0) -> bool:
        """Pump inbox events until all pending resources report completion."""
        deadline = time.monotonic() + timeout
        while True:
            self.pump()
            if not self._pending_resources:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)

    def close(self, *, timeout: float = 2.0) -> bool:
        self.request_close()
        return self.drain_until_idle(timeout=timeout)
