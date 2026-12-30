"""Toolkit-free controller for nulz transport, protocol sessions, plugins, replay, and view."""

from __future__ import annotations

import contextlib
import functools
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import analytics as dashboard_analytics
from nulz import logfile as dashboard_log
from nulz import presentation as dashboard_presentation
from nulz import settings as dashboard_settings
from nulz._controller_catalog import _ControllerCatalogMixin
from nulz._controller_protocol_live import (
    ConnectionMode,
    ProtocolSessionMeta,
    _ControllerProtocolLiveMixin,
)
from nulz._controller_pump import _ControllerPumpMixin
from nulz._controller_sessions import _ControllerSessionsMixin
from nulz._controller_sources import _ControllerSourcesMixin, _SourceCapture
from nulz.acceleration import DEFAULT_RANGES
from nulz.controller_recording import _ControllerRecordingMixin
from nulz.controller_replay import _ControllerReplayMixin
from nulz.controller_types import (
    CONTROL_QUEUE_SIZE,
    DEFAULT_PUMP_BUDGET_NS,
    DEFAULT_REPLAY_BUDGET,
    HERO_HISTORY_LIMIT,
    Clock,
    HealthCounters,
    PrimarySource,
    PrimarySourceKind,
    PumpBudget,
    PumpResult,
    RecordingPreflight,
    RunSummary,
    SeekToken,
    StatusBadge,
    StatusRole,
    SystemClock,
    ViewSnapshot,
    _PendingSeek,
    default_recording_name,
    format_metric,
    format_replay_time,
    hero_catalog,
    schema_status,
)
from nulz.events import (
    ChannelStats,
    EventDetector,
    EventRecord,
    SeriesWindow,
    TimeSeriesBuffer,
)
from nulz.inbox import Inbox, Notice, Origin, ProducerPort
from nulz.model import (
    DEFAULT_BITRATE,
    DEFAULT_CAN_SNAPSHOT_INTERVAL_S,
    CanSnapshotCoalescer,
    DashboardModel,
    FrameClock,
    FrameRecord,
    TelemetryModel,
)
from nulz.plugins import create_plugin_host
from nulz.raw_bus import RawBusMonitor
from nulz.raw_log import BusRecording
from nulz.recording import FieldBinding, TelemetryMlgRecorder
from nulz.runtime import (
    AsyncMlgWriter,
    AsyncSettingsWriter,
    MlgMarker,
    MlgRow,
    run_source_with_exit,
)
from nulz.sources import ControlMailbox, GateHolder, SourceGate, run_demo
from nulz.telemetry.watch_manager import DynamicWatchManager

if TYPE_CHECKING:
    import logging
    import queue
    from collections.abc import Callable, Sequence

    from nulz import channels as dashboard_channels
    from nulz import csv_log as dashboard_csv
    from nulz import virtuals as dashboard_virtuals
    from nulz.plugins.api_runtime import DemoSourceProvider
    from nulz.plugins.host import PluginHost
    from nulz.protocols import (
        ProtocolParameter,
        ProtocolRegistry,
        ProtocolSession,
    )
    from nulz.replay import ReplayPlayer, ReplayProgress
    from nulz.transport import (
        ExternalChannelDef,
        ExternalSensorConnection,
        TransportRegistry,
    )

LOG = dashboard_log.logger()

__all__ = [
    "CONTROL_QUEUE_SIZE",
    "DEFAULT_PUMP_BUDGET_NS",
    "DEFAULT_REPLAY_BUDGET",
    "HERO_HISTORY_LIMIT",
    "LOG",
    "ChannelStats",
    "Clock",
    "ConnectionMode",
    "DashboardController",
    "DashboardModel",
    "HealthCounters",
    "MlgMarker",
    "MlgRow",
    "PrimarySource",
    "PrimarySourceKind",
    "ProtocolSessionMeta",
    "PumpBudget",
    "PumpResult",
    "RecordingPreflight",
    "RunSummary",
    "SeekToken",
    "SeriesWindow",
    "StatusBadge",
    "StatusRole",
    "SystemClock",
    "ViewSnapshot",
    "_PendingSeek",
    "_SourceCapture",
    "default_recording_name",
    "format_metric",
    "format_replay_time",
    "hero_catalog",
    "run_demo",
    "schema_status",
]


def _create_default_plugin_host(
    settings: dashboard_settings.Settings,
    plugin_dirs: Sequence[Path | str],
    disabled_plugins: Sequence[str],
    enabled_plugins: Sequence[str],
) -> PluginHost:
    merged_dirs: list[Path] = []
    default_dir = dashboard_settings.default_plugins_dir()
    if default_dir.is_dir():
        merged_dirs.append(default_dir)
    for raw_dir in (*settings.plugin_dirs, *plugin_dirs):
        p = Path(raw_dir)
        if p not in merged_dirs:
            merged_dirs.append(p)
    merged_disabled = tuple(dict.fromkeys((*settings.disabled_plugins, *disabled_plugins)))
    merged_enabled = tuple(dict.fromkeys((*settings.enabled_plugins, *enabled_plugins)))
    return create_plugin_host(
        include_entry_points=True,
        plugin_dirs=merged_dirs,
        disabled_ids=merged_disabled,
        enabled_ids=merged_enabled,
    )


class DashboardController(
    _ControllerReplayMixin,
    _ControllerRecordingMixin,
    _ControllerCatalogMixin,
    _ControllerProtocolLiveMixin,
    _ControllerSessionsMixin,
    _ControllerSourcesMixin,
    _ControllerPumpMixin,
):
    """Headless universal workbench controller for transports, protocols, plugins, and replay."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        bitrate: int = DEFAULT_BITRATE,
        reset_channel: bool = False,
        replay_speed: float = 1.0,
        replay_loop: bool = False,
        settings: dashboard_settings.Settings | None = None,
        settings_path: Path | None = None,
        plugin_dirs: Sequence[Path | str] = (),
        disabled_plugins: Sequence[str] = (),
        enabled_plugins: Sequence[str] = (),
        inbox: Inbox | None = None,
        model: TelemetryModel | None = None,
        clock: Clock | None = None,
        log: logging.Logger | None = None,
        thread_factory: Callable[..., threading.Thread] = threading.Thread,
        recorder_factory: Callable[..., TelemetryMlgRecorder] = TelemetryMlgRecorder,
        on_source_status: Callable[[str, str], None] | None = None,
        on_control_status: Callable[[str], None] | None = None,
        on_record_status: Callable[[str], None] | None = None,
        on_raw_record_status: Callable[[str], None] | None = None,
        on_record_state: Callable[[bool], None] | None = None,
        on_replay_bar: Callable[[], None] | None = None,
        on_replay_controls: Callable[[], None] | None = None,
        on_replay_note: Callable[[str], None] | None = None,
        on_settings_error: Callable[[Path | None, str], None] | None = None,
        plugin_host: PluginHost | None = None,
        can_snapshot_interval_s: float = DEFAULT_CAN_SNAPSHOT_INTERVAL_S,
    ) -> None:
        self.bitrate = int(bitrate)
        self.reset_channel = bool(reset_channel)
        self.replay_speed = float(replay_speed)
        self.replay_loop = bool(replay_loop)
        self.clock: Clock = SystemClock() if clock is None else clock
        self.log = LOG if log is None else log
        self.thread_factory = thread_factory
        self.recorder_factory = recorder_factory
        self._on_source_status = on_source_status
        self._on_control_status = on_control_status
        self._on_record_status = on_record_status
        self._on_raw_record_status = on_raw_record_status
        self._on_record_state = on_record_state
        self._on_replay_bar = on_replay_bar
        self._on_replay_controls = on_replay_controls
        self._on_replay_note = on_replay_note
        self._on_settings_error = on_settings_error
        self._snapshot_listeners: list[Callable[[dict[str, float], float, bool], None]] = []

        self.settings_path = settings_path
        if settings is not None:
            self.settings = settings
        elif self.settings_path is not None:
            self.settings = dashboard_settings.load(self.settings_path)
        else:
            self.settings = dashboard_settings.Settings()

        self.plugin_host = (
            _create_default_plugin_host(
                self.settings, plugin_dirs, disabled_plugins, enabled_plugins
            )
            if plugin_host is None
            else plugin_host
        )
        self._bind_plugin_settings_store()

        self.presentation = dashboard_presentation.build(
            extra_descriptions=self._plugin_channel_descriptions()
        )
        self.hero_catalog, self.hero_choices = hero_catalog(self.presentation)
        if not self.settings.hero:
            self.settings = replace(self.settings, hero=self.presentation.default_hero)

        self._init_runtime_state(
            inbox=inbox,
            model=model,
            can_snapshot_interval_s=can_snapshot_interval_s,
        )
        self._init_session_registries()
        self._init_recording_and_replay_state()
        self._init_catalog_state()
        self._autoload_configured_logger_xml()
        self.sync_workspace_runtime()

    def _init_runtime_state(
        self,
        *,
        inbox: Inbox | None,
        model: TelemetryModel | None,
        can_snapshot_interval_s: float = DEFAULT_CAN_SNAPSHOT_INTERVAL_S,
    ) -> None:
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
        self._source_stop_callbacks: list[Callable[[], None]] = []
        self.closing = False

        self._timer_ranges: tuple[tuple[float, float], ...] = DEFAULT_RANGES
        self.model = (
            model
            if model is not None
            else TelemetryModel(
                can_decoders=self.plugin_host.can_decoders,
                acceleration_ranges=self._timer_ranges,
            )
        )
        self._can_coalescer = CanSnapshotCoalescer(can_snapshot_interval_s)
        self._settings_writer: AsyncSettingsWriter | None = None
        self.stop_event: threading.Event | None = None
        self.worker: threading.Thread | None = None
        self._manual_source_active: bool = False
        self._retiring_workers: list[threading.Thread] = []
        self.control_requests: ControlMailbox | queue.Queue[object] | None = None
        self.control_active = False
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        self._request_id_lock = threading.Lock()
        self._next_request_id = 0
        self._can_rx_lock = threading.Lock()
        self._can_rx_listeners: list[tuple[int | None, Callable[[int, bytes], None], bool]] = []
        self._pump_can_rx_listeners: list[
            tuple[int | None, Callable[[int, bytes], None], bool]
        ] = []
        self._can_rx_capture_seen: dict[int, FrameRecord] = {}
        self._bus_lifecycle_lock = threading.Lock()
        self._bus_lifecycle_listeners: list[Callable[[str], None]] = []
        self._disconnect_emitted_gen: int = -1
        self.source_state = "stopped"
        self.source_detail = "not connected"
        self.control_status = "Control: idle"
        self._last_raw_status_at: float = 0.0
        self.demo_source = False
        self.demo_source_selection: str = "auto"
        self.active_demo_provider: DemoSourceProvider | None = None
        self.active_demo_source_id: str | None = None
        self.active_demo_source_name: str = ""
        self.active_demo_scenario: str | None = None

    def _init_session_registries(self) -> None:
        self.transport_registry: TransportRegistry = self.plugin_host.transports
        self.log_format_registry = self.plugin_host.log_formats
        self.protocol_registry: ProtocolRegistry = self.plugin_host.protocols
        self.transport_provider: str = "python-can"
        self.transport_interface: str = "pcan"
        self.transport_options: dict[str, object] = {}
        self.pcan_channel = ""
        self.pcan_listen_only = True

        self._external_sensors: dict[
            str,
            tuple[
                ExternalSensorConnection,
                threading.Event,
                threading.Thread | None,
                ProducerPort | None,
                Origin | None,
            ],
        ] = {}
        self._external_sensor_by_origin: dict[Origin, str] = {}
        self._external_sensor_keys: dict[str, set[str]] = {}
        self._external_channel_defs: dict[str, ExternalChannelDef] = {}
        self._external_sensor_seq = 0

        self._protocol_sessions: dict[
            str,
            tuple[
                ProtocolSession,
                threading.Event,
                threading.Thread | None,
                ProducerPort | None,
                Origin | None,
            ],
        ] = {}
        self._protocol_by_origin: dict[Origin, str] = {}
        self._protocol_keys: dict[str, set[str]] = {}
        self._protocol_logparams: dict[str, set[str]] = {}
        self._static_protocol_channel_defs: dict[str, dict[str, ProtocolParameter]] = {}
        self._init_can_protocol_taps_state()
        self._replay_channel_defs: dict[str, ProtocolParameter] = {}
        self._replay_logparam_aliases: dict[str, str] = {}
        self._protocol_channel_defs: dict[str, ProtocolParameter] = {}
        self._init_logger_xml_state()
        self._protocol_seq = 0
        self._init_protocol_live_state()
        self.watch_manager = DynamicWatchManager(self)
        self._last_watch_runtime_rev = -1
        add_pre_unload = getattr(self.plugin_host, "add_pre_unload_listener", None)
        if callable(add_pre_unload):
            add_pre_unload(self._on_plugin_unloading)

    def on_plugins_reloaded(self) -> None:
        """Reset transient plugin-backed managers after a live plugin reload."""
        self.watch_manager.on_plugins_reloaded()
        self._rematch_replay_decoders_on_reload()
        self.sync_workspace_runtime(refresh_plugin_metadata=True)

    def _init_recording_and_replay_state(self) -> None:
        self.player: ReplayPlayer | None = None
        self.replay_loading: ReplayProgress | None = None
        self.replay_note = ""
        self._next_seek_serial = 0
        self._pending_seek: _PendingSeek | None = None
        self._loop_start_cache: tuple[int, float, float, TelemetryModel] | None = None
        self.data_epoch = 0
        self.last_pump_result: PumpResult | None = None

        self._next_recording_id = 0
        self._active_recording_id: int | None = None
        self._pending_recording_analytics: dict[int, int | None] = {}
        self._active_recording_start_epoch: float = 0.0
        self._last_recording_elapsed: float = 0.0
        self._deferred_mlg_row: MlgRow | MlgMarker | None = None
        self.recorder: (
            AsyncMlgWriter | TelemetryMlgRecorder | dashboard_csv.CsvLogRecorder | None
        ) = None
        self.recording_clock: FrameClock | None = None
        self.bus_recording = BusRecording()
        self.raw_bus_monitor = RawBusMonitor()
        self.record_status = "MLG: idle"
        self.raw_record_status = "TRC: idle" if self.settings.record_trc else "TRC: off"

        self.catalog: dashboard_channels.ChannelCatalog | None = None
        self.virtual_engine: dashboard_virtuals.VirtualEngine | None = None
        self._mlg_bindings: tuple[FieldBinding, ...] = ()
        self.history = TimeSeriesBuffer()
        self._live_time_origin: float | None = None
        self._last_live_snapshot_mono: float | None = None
        self._live_event_detector = EventDetector(rule_registry=self.plugin_host.event_rules)
        self._event_rules_sig: tuple[object, ...] = tuple(self.plugin_host.event_rules.providers())
        self._live_events_owned_by_recording: bool = False
        self.live_events: list[EventRecord] = []
        self._live_manual_markers: list[EventRecord] = []
        self._live_markers_revision: int = 0
        self._live_marker_renames: dict[str, str] = {}
        self._live_mlg_path: Path | None = None
        self._live_trc_path: Path | None = None
        self._workspace_catalog_sig: object = None
        self._eval_numeric_cache = None

        self.last_ui_group = 0
        self.hero_history: dict[str, deque[float]] = {
            key: deque(maxlen=HERO_HISTORY_LIMIT) for key in self.settings.hero
        }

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

    def _set_replay_note(self, text: str) -> None:
        self.replay_note = text
        if self._on_replay_note is not None:
            self._on_replay_note(text)

    @property
    def can_snapshot_interval_s(self) -> float:
        return self._can_coalescer.min_interval_s

    @can_snapshot_interval_s.setter
    def can_snapshot_interval_s(self, value: float) -> None:
        self._can_coalescer.min_interval_s = value

    def new_model(self) -> None:
        """Reset the universal telemetry model while preserving attached sensor/protocol state."""
        prev_ext = dict(self.model.external_values) if self._external_sensors else {}
        prev_ext_at = dict(self.model.external_updated_at) if self._external_sensors else {}
        prev_proto = dict(self.model.protocol_values) if self._protocol_sessions else {}
        prev_proto_at = dict(self.model.protocol_updated_at) if self._protocol_sessions else {}
        prev_lp = dict(self.model.logparam_values) if self._protocol_sessions else {}
        reset_decoders = getattr(self.plugin_host.can_decoders, "reset_all", None)
        if callable(reset_decoders):
            with contextlib.suppress(RuntimeError, ValueError, TypeError, OSError):
                reset_decoders()
        self.model = TelemetryModel(
            can_decoders=self.plugin_host.can_decoders,
            acceleration_ranges=self._timer_ranges,
        )
        if prev_ext:
            self.model.external_values.update(prev_ext)
            self.model.external_updated_at.update(prev_ext_at)
            self.model.values.update(prev_ext)
        if prev_proto:
            self.model.protocol_values.update(prev_proto)
            self.model.protocol_updated_at.update(prev_proto_at)
            self.model.values.update(prev_proto)
            self.model.logparam_values.update(prev_lp)
        if prev_ext or prev_proto:
            self.model.mark_mutated()
        self._eval_numeric_cache = None
        self._reset_can_tap_stats()
        self.history.clear()
        self.live_events.clear()
        self._live_events_owned_by_recording = False
        self._live_manual_markers.clear()
        self._live_markers_revision += 1
        self._live_time_origin = None
        self._last_live_snapshot_mono = None
        self._live_event_detector = EventDetector(rule_registry=self.plugin_host.event_rules)
        self._event_rules_sig = tuple(self.plugin_host.event_rules.providers())
        self.data_epoch += 1
        self.last_ui_group = 0
        self.source_drops = 0
        self._can_coalescer.reset()
        self.sync_workspace_runtime()
        self._publish_source_gate()

    def allocate_source_port(self) -> ProducerPort:
        self._next_instance_id += 1
        port = self.inbox.producer(Origin("source", self._next_instance_id, self.generation))
        self.active_source_port = port
        return port

    def source_is_active(self, *, has_player: bool | None = None) -> bool:
        player_active = self.player is not None if has_player is None else has_player
        return (
            player_active
            or self._manual_source_active
            or (self.worker is not None and self.worker.is_alive())
            or self.has_primary_protocol_session()
        )

    def _reset_replay_state_on_stop(self, on_clear_player: Callable[[], None] | None) -> None:
        had_player = self.player is not None
        self.player = None
        self.replay_loading = None
        self._clear_replay_catalog_state(had_player=had_player)
        self.raw_bus_monitor.clear()
        self._pending_seek = None
        self._loop_start_cache = None
        if on_clear_player is not None:
            on_clear_player()
        elif self._on_replay_bar is not None:
            self._on_replay_bar()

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
        self._can_coalescer.reset()
        self._last_live_snapshot_mono = None
        self._reset_replay_state_on_stop(on_clear_player)
        was_primary_proto = self._stop_primary_protocol_session()
        prev_generation = self.generation
        self.generation += 1
        if self.active_source_port is not None:
            self.active_source_port.seal_frames()
            self.active_source_port = None
        self._publish_source_gate(stop_requested=True)
        was_active = (
            was_primary_proto
            or self._manual_source_active
            or self.worker is not None
            or self.control_requests is not None
            or self.source_state in {"connected", "connecting"}
        )
        was_demo = bool(self.demo_source)
        self._manual_source_active = False
        self.demo_source = False
        self.active_demo_provider = None
        self.active_demo_source_id = None
        self.active_demo_source_name = ""
        self.active_demo_scenario = None
        if was_demo:
            self.sync_workspace_runtime()
        if self.stop_event is not None:
            self.stop_event.set()
        self.stop_event = None
        self.bus_recording.clear_timestamp_source()
        self._retire_previous_worker(self.worker, was_demo=was_demo)
        self.worker = None
        self.control_requests = None
        self.control_active = False
        with self._can_rx_lock:
            self._can_rx_capture_seen.clear()
        self.pcan_listen_only = True
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        if self.source_state not in {"stopped", "error"}:
            self.set_source_status("stopped", "source stopped")
        if was_active and not was_demo and self._disconnect_emitted_gen != prev_generation:
            self._disconnect_emitted_gen = prev_generation
            self.emit_bus_lifecycle("disconnected")
        if was_active:
            dashboard_analytics.track(
                "source_disconnected",
                {
                    "transport": "demo" if was_demo else self.transport_provider,
                    "protocol": self.transport_interface if not was_demo else "demo",
                    "reason": "user",
                },
            )
        for cb in tuple(self._source_stop_callbacks):
            try:
                cb()
            except Exception:
                self.log.exception("source stop listener failed")

    def _spawn_source_worker(
        self,
        *,
        target: Callable[..., object],
        args: tuple[object, ...],
        port: ProducerPort,
        name: str,
    ) -> threading.Thread:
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
        return self.thread_factory(target=target, args=args, daemon=True, name=name)

    def available_demo_sources(self) -> tuple[tuple[str, str, str], ...]:
        """Return ``(source_id, display_name, mode)`` choices for Auto, Universal, and plugins."""
        default_prov = self.plugin_host.demo_sources.default_provider()
        if default_prov is not None:
            auto_label = f"Auto ({default_prov.display_name})"
            auto_mode = (
                str(getattr(default_prov, "mode", "snapshots") or "snapshots").strip().lower()
            )
        else:
            auto_label = "Auto (Universal Semantic Demo)"
            auto_mode = "snapshots"
        choices: list[tuple[str, str, str]] = [
            ("auto", auto_label, auto_mode),
            ("universal", "Universal Semantic Demo", "snapshots"),
        ]
        for prov in self.plugin_host.demo_sources.providers():
            sid = str(getattr(prov, "source_id", "") or "").strip().lower()
            name = str(getattr(prov, "display_name", sid) or sid).strip()
            mode = str(getattr(prov, "mode", "snapshots") or "snapshots").strip().lower()
            choices.append((sid, name, mode))
        return tuple(choices)

    def set_demo_source_selection(self, source_id: str | None) -> str:
        """Select the session-only demo source ('auto', 'universal', or plugin source_id)."""
        cleaned = str(source_id or "").strip().lower()
        self.demo_source_selection = cleaned or "auto"
        return self.demo_source_selection

    def resolve_demo_source(
        self,
        source_id: str | None = None,
    ) -> tuple[DemoSourceProvider | None, str, str]:
        """Resolve ``source_id`` (or current selection) to ``(provider, id, display_name)``."""
        requested = (
            self.demo_source_selection
            if source_id is None
            else str(source_id or "").strip().lower()
        ) or "auto"
        if requested == "universal":
            return None, "universal", "Universal Semantic Demo"
        if requested == "auto":
            prov = self.plugin_host.demo_sources.default_provider()
            if prov is not None:
                sid = str(getattr(prov, "source_id", "") or "").strip().lower()
                name = str(getattr(prov, "display_name", sid) or sid).strip()
                return prov, sid, name
            return None, "universal", "Universal Semantic Demo"
        prov = self.plugin_host.demo_sources.get(requested)
        if prov is not None:
            sid = str(getattr(prov, "source_id", "") or "").strip().lower()
            name = str(getattr(prov, "display_name", sid) or sid).strip()
            return prov, sid, name
        self.log.warning(
            "demo source %r is not registered; falling back to Universal Semantic Demo",
            requested,
        )
        return None, "universal", "Universal Semantic Demo"

    def start_demo(
        self,
        *,
        source_id: str | None = None,
        scenario: str | None = None,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[], None] | None = None,
    ) -> bool:
        """Start an RX-only synthetic telemetry demo source (plugin or universal semantic)."""
        if source_id is not None:
            self.set_demo_source_selection(source_id)
        self.stop_source(on_stop_recording=on_stop_recording, on_clear_player=on_clear_player)
        provider, resolved_id, resolved_name = self.resolve_demo_source()
        self._apply_demo_primary_source(provider, resolved_id)
        (on_new_model or self.new_model)()
        self.demo_source = True
        self.active_demo_provider = provider
        self.active_demo_source_id = resolved_id
        self.active_demo_source_name = resolved_name
        self.active_demo_scenario = scenario
        self.sync_workspace_runtime()
        self.stop_event = threading.Event()
        self.control_requests = ControlMailbox(capacity=CONTROL_QUEUE_SIZE)
        self.control_active = False
        self.pcan_listen_only = True
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        port = self.allocate_source_port()
        prov_mode = str(getattr(provider, "mode", "snapshots") or "snapshots").strip().lower()
        capture = (
            self.source_capture() if (provider is not None and prov_mode == "frames") else None
        )
        demo_target = functools.partial(
            run_demo,
            control_requests=self.control_requests,
            provider=provider,
            capture=capture,
            scenario=scenario,
        )
        self.worker = self._spawn_source_worker(
            target=demo_target,
            args=(self.stop_event, port),
            port=port,
            name="telemetry-demo",
        )
        dashboard_analytics.track(
            "source_connect_started",
            {
                "transport": "demo",
                "protocol": dashboard_analytics.sanitize_provider_id(resolved_id),
                "listen_only": True,
                "external_sensors_count": len(self._external_sensors),
            },
        )
        self.worker.start()
        return True

    def request_close(self) -> None:
        """Idempotently request teardown of all active sources and writers."""
        if self.closing:
            return
        self.closing = True
        self.stop_all_protocol_sessions()
        self.stop_all_external_sensors()
        self.stop_source()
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
            has_excerpt = any(origin.resource == "excerpt" for origin in self._pending_resources)
            if not has_excerpt:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)

    def drain_until_idle(self, timeout: float = 2.0) -> bool:
        """Pump inbox events until all pending resources report completion."""
        deadline = time.monotonic() + timeout
        while True:
            sw = self._settings_writer
            idle_pre = (not self.closing) and sw is not None and sw.wait_idle(0)
            self.pump()
            pending = self._pending_resources
            idle_cfg = (
                idle_pre and sw is not None and self._settings_writer is sw and sw.wait_idle(0)
            )
            if not pending or (idle_cfg and all(o.resource == "settings" for o in pending)):
                return True
            if time.monotonic() >= deadline:
                if self.closing:
                    self._fail_pending_recording_analytics("shutdown_timeout")
                return False
            time.sleep(0.005)

    def close(self, *, timeout: float = 2.0) -> bool:
        self.request_close()
        return self.drain_until_idle(timeout=timeout)
