"""Toolkit-free controller for nulz transport, protocol sessions, plugins, replay, and view state."""

from __future__ import annotations

from collections import deque
from dataclasses import replace
import math
from pathlib import Path
import queue
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from nulz import channels as dashboard_channels
from nulz import logfile as dashboard_log
from nulz import presentation as dashboard_presentation
from nulz import presets as dashboard_presets
from nulz import road_dyno as dashboard_dyno
from nulz import settings as dashboard_settings
from nulz import units as dashboard_units
from nulz import virtuals as dashboard_virtuals
from nulz import workspace as dashboard_workspace
from nulz.acceleration import DEFAULT_RANGES
from nulz.controller_recording import _ControllerRecordingMixin
from nulz.controller_replay import _ControllerReplayMixin
from nulz.controller_types import (
    CONTROL_QUEUE_SIZE,
    DEFAULT_PUMP_BUDGET_NS,
    DEFAULT_REPLAY_BUDGET,
    HERO_HISTORY_LIMIT,
    RUN_METRICS,
    Clock,
    HealthCounters,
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
    EVENT_KINDS,
    ChannelStats,
    EventDetector,
    EventRecord,
    SeriesWindow,
    TimeSeriesBuffer,
)
from nulz.inbox import (
    DEFAULT_DRAIN_LIMIT,
    Envelope,
    Inbox,
    Notice,
    Origin,
    ProducerPort,
    WorkerExited,
    WriterFailed,
    WriterReady,
    WriterSaved,
)
from nulz.model import (
    DEFAULT_BITRATE,
    DashboardModel,
    FrameClock,
    FrameRecord,
    SnapshotRecord,
    TelemetryModel,
)
from nulz.protocols import (
    LoggerXmlDefinition,
    ProtocolParameter,
    ProtocolRegistry,
    ProtocolSample,
    ProtocolSession,
    RomRaiderLoggerXmlProvider,
)
from nulz.raw_bus import RawBusMonitor
from nulz.raw_log import BusRecording
from nulz.recording import (
    FieldBinding,
    TelemetryMlgRecorder,
    build_bindings,
)
from nulz.replay import (
    MAX_ITEMS_PER_STEP,
    ReplayLoaded,
    ReplayPlayer,
    ReplayProgress,
)
from nulz.runtime import (
    AsyncMlgWriter,
    AsyncSettingsWriter,
    MlgMarker,
    MlgRow,
    run_source_with_exit,
)
from nulz.sources import (
    ControlMailbox,
    ControlRequest,
    ControlStatus,
    EcuIdentity,
    GateHolder,
    PcanConfiguration,
    SourceGate,
    SourceStatus,
    TrySubmit,
    run_demo,
    run_pcan,
    run_transport,
)
from nulz.transport import (
    ExternalChannelDef,
    ExternalSensorConnection,
    ExternalSensorSample,
    TransportConfig,
    TransportRegistry,
)
from nulz.transport.external_sensors import (
    make_external_label,
    sanitize_external_key,
)

LOG = dashboard_log.logger()


class DashboardController(
    _ControllerReplayMixin,
    _ControllerRecordingMixin,
):
    """Headless universal workbench controller for transports, protocols, plugins, and replay."""

    def __init__(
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
        log=None,
        thread_factory=threading.Thread,
        recorder_factory=TelemetryMlgRecorder,
        on_source_status: Callable[[str, str], None] | None = None,
        on_control_status: Callable[[str], None] | None = None,
        on_record_status: Callable[[str], None] | None = None,
        on_raw_record_status: Callable[[str], None] | None = None,
        on_record_state: Callable[[bool], None] | None = None,
        on_replay_bar: Callable[[], None] | None = None,
        on_replay_controls: Callable[[], None] | None = None,
        on_replay_note: Callable[[str], None] | None = None,
        on_settings_error: Callable[[Path | None, str], None] | None = None,
        plugin_host=None,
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
        self._snapshot_listeners: list[
            Callable[[dict[str, float], float, bool], None]
        ] = []

        self.settings_path = settings_path
        if settings is not None:
            self.settings = settings
        elif self.settings_path is not None:
            self.settings = dashboard_settings.load(self.settings_path)
        else:
            self.settings = dashboard_settings.Settings()

        if plugin_host is None:
            from nulz.plugins import create_plugin_host

            merged_dirs: list[Path] = []
            default_dir = dashboard_settings.default_plugins_dir()
            if default_dir.is_dir():
                merged_dirs.append(default_dir)
            for raw_dir in (*self.settings.plugin_dirs, *plugin_dirs):
                p = Path(raw_dir)
                if p not in merged_dirs:
                    merged_dirs.append(p)
            merged_disabled = tuple(
                dict.fromkeys((*self.settings.disabled_plugins, *disabled_plugins))
            )
            merged_enabled = tuple(
                dict.fromkeys((*self.settings.enabled_plugins, *enabled_plugins))
            )
            plugin_host = create_plugin_host(
                include_entry_points=True,
                plugin_dirs=merged_dirs,
                disabled_ids=merged_disabled,
                enabled_ids=merged_enabled,
            )
        self.plugin_host = plugin_host
        self._bind_plugin_settings_store()

        self.presentation = dashboard_presentation.build(
            extra_descriptions=self._plugin_channel_descriptions()
        )
        self.hero_catalog, self.hero_choices = hero_catalog(self.presentation)
        if not self.settings.hero:
            self.settings = replace(
                self.settings,
                hero=self.presentation.default_hero,
            )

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
        if model is not None:
            self.model = model
        else:
            self.model = TelemetryModel(
                can_decoders=self.plugin_host.can_decoders,
                acceleration_ranges=self._timer_ranges,
            )

        self._settings_writer: AsyncSettingsWriter | None = None
        self.stop_event: threading.Event | None = None
        self.worker = None
        self._retiring_workers: list[threading.Thread] = []
        self.control_requests: ControlMailbox | queue.Queue | None = None
        self.control_active = False
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        self._request_id_lock = threading.Lock()
        self._next_request_id = 0
        self._can_rx_lock = threading.Lock()
        self._can_rx_listeners: list[
            tuple[int | None, Callable[[int, bytes], None]]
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

        self.transport_registry: TransportRegistry = self.plugin_host.transports
        self.log_format_registry = self.plugin_host.log_formats
        self.protocol_registry: ProtocolRegistry = self.plugin_host.protocols
        self.transport_provider: str = "python-can"
        self.transport_interface: str = "pcan"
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
        self._logger_xml_channel_defs: dict[str, ProtocolParameter] = {}
        self._static_protocol_channel_defs: dict[str, dict[str, ProtocolParameter]] = {}
        self._can_protocol_taps: dict[
            str,
            tuple[
                Callable[[FrameRecord, float], ProtocolSample | None],
                tuple[ProtocolParameter, ...],
            ],
        ] = {}
        self._replay_channel_defs: dict[str, ProtocolParameter] = {}
        self._replay_logparam_aliases: dict[str, str] = {}
        self._protocol_channel_defs: dict[str, ProtocolParameter] = {}
        self._logger_xml_def: LoggerXmlDefinition | None = None
        self._protocol_seq = 0

        self.player: ReplayPlayer | None = None
        self.replay_loading: ReplayProgress | None = None
        self.replay_note = ""
        self._next_seek_serial = 0
        self._pending_seek: _PendingSeek | None = None
        self._loop_start_cache = None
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
        self.raw_bus_monitor = RawBusMonitor()
        self.record_status = "MLG: idle"
        self.raw_record_status = "TRC: idle" if self.settings.record_trc else "TRC: off"

        self.catalog: dashboard_channels.ChannelCatalog | None = None
        self.virtual_engine: dashboard_virtuals.VirtualEngine | None = None
        self._mlg_bindings: tuple[FieldBinding, ...] = ()
        self.history = TimeSeriesBuffer()
        self._live_time_origin: float | None = None
        self._live_event_detector = EventDetector(
            rule_registry=self.plugin_host.event_rules
        )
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

    def _bind_plugin_settings_store(self) -> None:
        def _get(plugin_id: str) -> dict[str, Any]:
            current = self.settings.plugin_settings.get(plugin_id, {})
            return dict(current) if isinstance(current, Mapping) else {}

        def _set(plugin_id: str, data: Mapping[str, Any]) -> None:
            merged = dict(self.settings.plugin_settings)
            merged[plugin_id] = dict(data)
            cleaned = dashboard_settings.normalize_plugin_settings(merged)
            self.store_settings(plugin_settings=cleaned)

        self.plugin_host.set_plugin_settings_store(_get, _set)

    def _plugin_channel_descriptions(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for provider in self.plugin_host.presets.providers():
            try:
                out.update(provider.channel_descriptions())
            except Exception:
                continue
        return out

    def _plugin_channel_aliases(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for provider in self.plugin_host.presets.providers():
            try:
                out.update(provider.channel_aliases())
            except Exception:
                continue
        return out

    def dyno_presets(self) -> dict[str, dashboard_dyno.VehicleDynoProfile]:
        """Return merged built-in generic and plugin-registered Road Dyno presets."""
        merged = dict(dashboard_dyno.VEHICLE_DYNO_PRESETS)
        merged.update(self.plugin_host.dyno_presets.all())
        return merged

    def all_presets(self) -> tuple[dashboard_workspace.SessionPreset, ...]:
        """Return built-in, plugin-registered, and user-saved session presets."""
        seen: set[str] = set()
        out: list[dashboard_workspace.SessionPreset] = []
        for preset in (
            *dashboard_presets.builtin_presets(),
            *self.plugin_host.presets.all_presets(),
            *self.settings.presets,
        ):
            if preset.id in seen:
                continue
            seen.add(preset.id)
            out.append(preset)
        return tuple(out)

    def event_kinds(self) -> tuple[str, ...]:
        """Return core event kinds plus any custom kinds registered by plugins."""
        kinds = list(EVENT_KINDS)
        for kind in self.plugin_host.event_rules.event_kinds():
            if kind and kind not in kinds:
                kinds.append(kind)
        return tuple(kinds)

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
        prev_unit_sys = getattr(
            self.settings, "unit_system", dashboard_units.DEFAULT_UNIT_SYSTEM
        )
        prev_ch_units = dict(getattr(self.settings, "channel_units", {}) or {})
        self.settings = replace(self.settings, **changes)
        units_changed = (
            getattr(self.settings, "unit_system", dashboard_units.DEFAULT_UNIT_SYSTEM)
            != prev_unit_sys
            or dict(getattr(self.settings, "channel_units", {}) or {}) != prev_ch_units
        )
        if units_changed:
            self.hero_history.clear()
            self.data_epoch += 1
        if "workspace" in changes or "plugin_settings" in changes or units_changed:
            self.sync_workspace_runtime()
        if self.settings_path is None:
            return None
        self._ensure_settings_writer().submit(self.settings_path, self.settings)
        return None

    def flush_settings(self, timeout: float = 2.0) -> bool:
        """Wait for any queued settings.json write to finish on disk."""
        writer = self._settings_writer
        if writer is None:
            return True
        return writer.wait_idle(timeout=timeout)

    def _can_decoder_channels(self) -> tuple[dashboard_channels.ChannelSpec, ...]:
        """Collect ``ChannelSpec`` descriptors from registered CAN frame decoders."""
        from nulz.telemetry import (
            ChannelDef,
            channel_def_to_spec,
            telemetry_def_channel_specs,
        )

        extra_desc = self._plugin_channel_descriptions()
        extra_aliases = self._plugin_channel_aliases()
        specs: list[dashboard_channels.ChannelSpec] = []
        seen: set[str] = set()
        for decoder in self.plugin_host.can_decoders.providers():
            did = getattr(decoder, "decoder_id", type(decoder).__name__)
            tdef = getattr(decoder, "telemetry_def", None)
            if tdef is not None and hasattr(tdef, "all_channel_defs"):
                try:
                    decoder_specs = telemetry_def_channel_specs(
                        tdef, source="telemetry"
                    )
                except Exception:
                    self.log.exception(
                        "failed to project TelemetryDef channels from decoder %s",
                        did,
                    )
                    continue
                for spec in decoder_specs:
                    if spec.key in seen:
                        continue
                    if not spec.description and extra_desc.get(spec.key):
                        spec = replace(spec, description=extra_desc[spec.key])
                    seen.add(spec.key)
                    specs.append(spec)
                continue

            raw_items: Sequence[Any] = ()
            for attr_name in ("channel_defs", "supported_parameters"):
                hook = getattr(decoder, attr_name, None)
                if callable(hook):
                    try:
                        raw_items = tuple(hook() or ())
                    except Exception:
                        self.log.exception(
                            "failed to query %s() from decoder %s",
                            attr_name,
                            did,
                        )
                        raw_items = ()
                    break
            for item in raw_items:
                if isinstance(item, dashboard_channels.ChannelSpec):
                    spec = item
                elif isinstance(item, ChannelDef):
                    spec = channel_def_to_spec(item, source="telemetry")
                    if not spec.description and extra_desc.get(spec.key):
                        spec = replace(spec, description=extra_desc[spec.key])
                else:
                    key = str(getattr(item, "key", "") or "").strip()
                    if not key:
                        continue
                    base_u = str(getattr(item, "unit", "") or "")
                    extra_u = (
                        item.extra_units()
                        if hasattr(item, "extra_units") and callable(item.extra_units)
                        else ()
                    )
                    lp = getattr(item, "logparam", None)
                    raw_sem = getattr(item, "semantics", ()) or ()
                    semantics = tuple(str(s).strip() for s in raw_sem if str(s).strip())
                    spec = dashboard_channels.ChannelSpec(
                        key=key,
                        label=str(getattr(item, "label", key) or key),
                        group=str(getattr(item, "group", "Telemetry") or "Telemetry"),
                        unit=base_u,
                        base_unit=base_u,
                        digits=int(getattr(item, "digits", 2)),
                        alias=str(getattr(item, "alias", "") or extra_aliases.get(key, "")),
                        numeric=bool(getattr(item, "numeric", True)),
                        hexadecimal=bool(getattr(item, "hexadecimal", False)),
                        description=str(
                            getattr(item, "description", "") or extra_desc.get(key, "")
                        ),
                        source="telemetry",
                        raw_name=str(getattr(item, "param_id", key) or key),
                        semantics=semantics,
                        semantic_priority=int(getattr(item, "semantic_priority", 100)),
                        logparam=str(lp).strip() if lp else None,
                        unit_choices=dashboard_units.unit_choices_for(base_u, extra_u),
                    )
                if spec.key and spec.key not in seen:
                    seen.add(spec.key)
                    specs.append(spec)
        return tuple(specs)

    def base_catalog(
        self,
        *,
        include_replay: bool = True,
        include_live_sessions: bool = True,
    ) -> dashboard_channels.ChannelCatalog:
        """Build the non-virtual base catalog including universal, plugin, external, and protocol channels."""
        plugin_lps = self.plugin_host.logparam_aliases.all()
        base_cat = dashboard_channels.ChannelCatalog.default(
            extra_descriptions=self._plugin_channel_descriptions(),
            extra_aliases=self._plugin_channel_aliases(),
            extra_logparams=plugin_lps,
        )
        decoder_channels = self._can_decoder_channels()
        if decoder_channels:
            base_cat = base_cat.with_channels(decoder_channels)
        ext_channels = tuple(self._external_channel_defs.values())
        if include_replay and include_live_sessions:
            proto_channels = tuple(self._protocol_channel_defs.values())
        else:
            merged: dict[str, ProtocolParameter] = dict(self._logger_xml_channel_defs)
            for tap_defs in self._static_protocol_channel_defs.values():
                merged.update(tap_defs)
            if include_replay:
                merged.update(self._replay_channel_defs)
            if include_live_sessions:
                for other_sid, (other_sess, _ev, _th, _p, _orig) in self._protocol_sessions.items():
                    for ch in other_sess.channel_defs():
                        merged[ch.key] = ch
                    for k in self._protocol_keys.get(other_sid, ()):
                        if k not in merged and k in self._protocol_channel_defs:
                            merged[k] = self._protocol_channel_defs[k]
            proto_channels = tuple(merged.values())
        if ext_channels:
            base_cat = base_cat.with_external_channels(ext_channels)
        if proto_channels:
            base_cat = base_cat.with_protocol_channels(proto_channels)
        if plugin_lps:
            base_cat = base_cat.with_logparam_aliases(plugin_lps)
        if include_replay and self._replay_logparam_aliases:
            base_cat = base_cat.with_logparam_aliases(self._replay_logparam_aliases)
        return base_cat

    def sync_workspace_runtime(self) -> None:
        """Rebuild channel catalog, virtual engine, and custom timer ranges from settings."""
        workspace = dashboard_settings.effective_workspace(
            self.settings,
            preset_registry=self.plugin_host.presets,
        )
        virtuals = workspace.virtuals if workspace is not None else ()
        decoder_channels = self._can_decoder_channels()
        ext_channels = tuple(self._external_channel_defs.values())
        proto_channels = tuple(self._protocol_channel_defs.values())
        unit_system = dashboard_units.normalize_unit_system(
            getattr(self.settings, "unit_system", dashboard_units.DEFAULT_UNIT_SYSTEM)
        )
        channel_units = dict(getattr(self.settings, "channel_units", {}) or {})
        channel_units_sig = tuple(sorted(channel_units.items()))
        replay_lp_sig = tuple(sorted(self._replay_logparam_aliases.items()))
        plugin_lp_sig = tuple(sorted(self.plugin_host.logparam_aliases.all().items()))
        plugin_desc_sig = tuple(sorted(self._plugin_channel_descriptions().items()))
        plugin_alias_sig = tuple(sorted(self._plugin_channel_aliases().items()))
        catalog_sig = (
            virtuals,
            decoder_channels,
            ext_channels,
            proto_channels,
            replay_lp_sig,
            plugin_lp_sig,
            plugin_desc_sig,
            plugin_alias_sig,
            unit_system,
            channel_units_sig,
        )
        if catalog_sig != getattr(self, "_workspace_catalog_sig", None):
            self._workspace_catalog_sig = catalog_sig
            base_cat = self.base_catalog()
            self.virtual_engine = dashboard_virtuals.VirtualEngine(
                base_cat,
                virtuals,
            )
            self.catalog = self.virtual_engine.catalog.with_unit_preferences(
                unit_system=unit_system,
                channel_units=channel_units,
            )
            self._mlg_bindings = build_bindings(
                tuple(base_cat),
                external_channels=ext_channels,
                protocol_channels=proto_channels,
            )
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

    def apply_hero_keys(self, keys) -> OSError | None:
        normalized = dashboard_settings.normalize_hero(
            keys,
            self.hero_catalog if self.presentation is not None else None,
        )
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

    def set_unit_system(self, unit_system: str) -> OSError | None:
        """Switch global display unit system ('metric' | 'imperial') and refresh catalog."""
        norm = dashboard_units.normalize_unit_system(unit_system)
        if norm == self.settings.unit_system:
            return None
        return self.store_settings(unit_system=norm)

    def set_channel_unit(self, key: str, unit: str | None) -> OSError | None:
        """Override display unit for a single channel (or clear override when unit is None/empty)."""
        cleaned_key = str(key or "").strip()
        if not cleaned_key:
            return None
        updated = dict(self.settings.channel_units)
        cleaned_unit = str(unit or "").strip()
        if not cleaned_unit:
            if cleaned_key not in updated:
                return None
            del updated[cleaned_key]
        else:
            disp = dashboard_units.display_unit_label(cleaned_unit)
            if updated.get(cleaned_key) == disp:
                return None
            updated[cleaned_key] = disp
        return self.store_settings(channel_units=updated)

    def toggle_timer(self) -> OSError | None:
        return self.store_settings(timer=not self.settings.timer)

    def toggle_record_trc(self) -> tuple[bool, OSError | None]:
        enabled = not self.settings.record_trc
        error = self.store_settings(record_trc=enabled)
        writer = self.bus_recording.writer
        if writer is None or (writer.done.is_set() and writer.error is None):
            self._set_raw_record_status("TRC: idle" if enabled else "TRC: off")
        return enabled, error

    def new_model(self) -> None:
        """Reset the universal telemetry model while preserving attached sensor/protocol state."""
        prev_ext = (
            dict(getattr(self.model, "external_values", {}))
            if self._external_sensors
            else {}
        )
        prev_ext_at = (
            dict(getattr(self.model, "external_updated_at", {}))
            if self._external_sensors
            else {}
        )
        prev_proto = (
            dict(getattr(self.model, "protocol_values", {}))
            if self._protocol_sessions
            else {}
        )
        prev_proto_at = (
            dict(getattr(self.model, "protocol_updated_at", {}))
            if self._protocol_sessions
            else {}
        )
        prev_lp = (
            dict(getattr(self.model, "logparam_values", {}))
            if self._protocol_sessions
            else {}
        )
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
        self.history.clear()
        self.live_events.clear()
        self._live_manual_markers.clear()
        self._live_time_origin = None
        self._live_event_detector.reset()
        self.data_epoch += 1
        self.last_ui_group = 0
        self.source_drops = 0
        self.sync_workspace_runtime()
        self._publish_source_gate()

    def _allocate_request_id(self) -> int:
        with self._request_id_lock:
            self._next_request_id += 1
            return self._next_request_id

    def _publish_source_gate(self, *, stop_requested: bool = False) -> None:
        self.source_gate.update(
            SourceGate(
                generation=self.generation,
                stop_requested=stop_requested,
            )
        )

    def _submit_control_batch(
        self,
        batch: tuple[ControlRequest, ...],
        *,
        before_publish: Callable[[], None] | None = None,
    ) -> TrySubmit:
        requests = self.control_requests
        if requests is None:
            return "closed"
        if isinstance(requests, ControlMailbox):
            return requests.try_submit_batch(batch, before_publish=before_publish)
        try:
            if before_publish is not None:
                before_publish()
            for item in batch:
                requests.put_nowait(item)
            return "accepted"
        except queue.Full:
            return "full"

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

        def capture(frame: FrameRecord, *, stamp: bool = True) -> FrameRecord:
            if generation != self.generation:
                return frame
            if stamp or self.raw_bus_monitor.wants_all_frames:
                self.raw_bus_monitor.record_frame(frame, direction="rx")
            stamped = self.bus_recording.capture(frame, stamp=stamp)
            self._dispatch_can_rx(stamped, from_capture=True)
            return stamped

        def record_tx(request, sent_at: float) -> None:
            if generation != self.generation:
                return
            self.raw_bus_monitor.record_raw(
                arbitration_id=request.can_id,
                data=request.payload,
                timestamp=sent_at,
                received_monotonic=sent_at,
                is_extended_id=bool(getattr(request, "is_extended_id", False)),
                direction="tx",
            )

        capture.record_tx = record_tx  # type: ignore[attr-defined]
        capture.bus_recording = self.bus_recording  # type: ignore[attr-defined]
        capture.raw_bus_monitor = self.raw_bus_monitor  # type: ignore[attr-defined]
        capture.accepts_stamp = True  # type: ignore[attr-defined]
        return capture

    def source_is_active(self, *, has_player: bool | None = None) -> bool:
        player_active = self.player is not None if has_player is None else has_player
        return player_active or (
            self.worker is not None and self.worker.is_alive()
        )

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
        self.replay_loading = None
        if self._replay_channel_defs or self._replay_logparam_aliases:
            self._replay_channel_defs.clear()
            self._replay_logparam_aliases.clear()
            self._rebuild_protocol_channel_defs()
            self._rebuild_external_runtime()
        self.raw_bus_monitor.clear()
        self._pending_seek = None
        self._loop_start_cache = None
        if on_clear_player is not None:
            on_clear_player()
        elif self._on_replay_bar is not None:
            self._on_replay_bar()
        prev_generation = self.generation
        self.generation += 1
        if self.active_source_port is not None:
            self.active_source_port.seal_frames()
            self.active_source_port = None
        self._publish_source_gate(stop_requested=True)
        was_active = (
            self.worker is not None
            or self.control_requests is not None
            or self.source_state in {"connected", "connecting"}
        )
        was_demo = bool(self.demo_source)
        self.demo_source = False
        if self.stop_event is not None:
            self.stop_event.set()
        self.stop_event = None
        prev_worker = self.worker
        if (
            prev_worker is not None
            and getattr(prev_worker, "is_alive", lambda: False)()
            and getattr(prev_worker, "name", "") != "replay-loader"
            and not was_demo
        ):
            self._retiring_workers = [
                w
                for w in self._retiring_workers
                if getattr(w, "is_alive", lambda: False)()
            ]
            if prev_worker not in self._retiring_workers:
                self._retiring_workers.append(prev_worker)
        self.worker = None
        self.control_requests = None
        self.control_active = False
        with self._can_rx_lock:
            self._can_rx_capture_seen.clear()
        self.pcan_listen_only = True
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        if self.source_state not in {"stopped", "error"}:
            self.set_source_status("stopped", "source stopped")
        if (
            was_active
            and not was_demo
            and self._disconnect_emitted_gen != prev_generation
        ):
            self._disconnect_emitted_gen = prev_generation
            self.emit_bus_lifecycle("disconnected")
        for cb in tuple(self._source_stop_callbacks):
            try:
                cb()
            except Exception:
                self.log.exception("source stop listener failed")

    def active_retiring_live_workers(self) -> tuple[threading.Thread, ...]:
        """Return previously stopped live transport workers whose threads have not exited yet."""
        alive = [
            w for w in self._retiring_workers if getattr(w, "is_alive", lambda: False)()
        ]
        self._retiring_workers = alive
        return tuple(alive)

    def add_source_stop_listener(self, callback: Callable[[], None]) -> None:
        if callback not in self._source_stop_callbacks:
            self._source_stop_callbacks.append(callback)

    def remove_source_stop_listener(self, callback: Callable[[], None]) -> None:
        try:
            self._source_stop_callbacks.remove(callback)
        except ValueError:
            pass

    def add_can_rx_listener(
        self,
        arb_id: int | None,
        cb: Callable[[int, bytes], None],
    ) -> None:
        """Subscribe to incoming CAN frames matching ``arb_id`` (or all frames when ``None``)."""
        target_id = None if arb_id is None else int(arb_id)
        with self._can_rx_lock:
            entry = (target_id, cb)
            if entry not in self._can_rx_listeners:
                self._can_rx_listeners.append(entry)

    def remove_can_rx_listener(
        self,
        cb: Callable[[int, bytes], None],
    ) -> None:
        """Unsubscribe a previously registered CAN RX callback."""
        with self._can_rx_lock:
            self._can_rx_listeners = [
                entry for entry in self._can_rx_listeners if entry[1] != cb
            ]

    def _dispatch_can_rx(
        self,
        frame: FrameRecord,
        *,
        from_capture: bool,
    ) -> None:
        if frame.is_remote_frame or frame.is_error_frame:
            return
        if not self._can_rx_listeners:
            if not from_capture and self._can_rx_capture_seen:
                with self._can_rx_lock:
                    if self._can_rx_capture_seen.get(id(frame)) is frame:
                        del self._can_rx_capture_seen[id(frame)]
            return
        arb_id = frame.arbitration_id
        with self._can_rx_lock:
            if not from_capture:
                if self._can_rx_capture_seen.get(id(frame)) is frame:
                    del self._can_rx_capture_seen[id(frame)]
                    return
            matching = tuple(
                cb
                for target_id, cb in self._can_rx_listeners
                if target_id is None or target_id == arb_id
            )
            if not matching:
                return
            if from_capture:
                self._can_rx_capture_seen[id(frame)] = frame
        payload = frame.data if type(frame.data) is bytes else bytes(frame.data)
        for cb in matching:
            try:
                cb(arb_id, payload)
            except Exception:
                self.log.exception("CAN RX listener failed for 0x%X", arb_id)

    def send_can_frame(
        self,
        arb_id: int,
        payload: bytes,
        *,
        command: str = "live_tuning",
        is_extended_id: bool = False,
    ) -> bool:
        """Submit a single 8-byte CAN frame onto an active ACK connection."""
        raw = bytes(payload)
        if len(raw) != 8:
            raise ValueError(f"CAN frame payload must be 8 bytes, got {len(raw)}")
        if isinstance(arb_id, bool) or not isinstance(arb_id, int):
            raise TypeError(f"arb_id must be an int, got {type(arb_id).__name__}")
        max_id = 0x1FFFFFFF if is_extended_id else 0x7FF
        if not (0 <= arb_id <= max_id):
            raise ValueError(
                f"CAN arbitration ID 0x{arb_id:X} out of range 0..0x{max_id:X}"
            )
        if self.player is not None or self.demo_source:
            return False
        if self.control_requests is None or not self.control_active:
            return False
        if self.worker is not None and not self.worker.is_alive():
            return False
        req_id = self._allocate_request_id()
        req = ControlRequest(
            command=str(command or "live_tuning"),
            can_id=int(arb_id),
            payload=raw,
            spacing=0.0,
            request_id=req_id,
            frame_index=0,
            final=True,
            is_extended_id=bool(is_extended_id),
        )
        for attempt in range(5):
            result = self._submit_control_batch((req,))
            if result == "accepted":
                return True
            if result != "busy" or attempt == 4:
                return False
            time.sleep(0.001)
        return False

    def add_bus_lifecycle_listener(
        self,
        cb: Callable[[str], None],
    ) -> None:
        """Subscribe to bus lifecycle events ('disconnected', 'ecu_reset', 'telemetry_context_changed')."""
        with self._bus_lifecycle_lock:
            if cb not in self._bus_lifecycle_listeners:
                self._bus_lifecycle_listeners.append(cb)

    def remove_bus_lifecycle_listener(
        self,
        cb: Callable[[str], None],
    ) -> None:
        """Unsubscribe a previously registered bus lifecycle callback."""
        with self._bus_lifecycle_lock:
            try:
                self._bus_lifecycle_listeners.remove(cb)
            except ValueError:
                pass

    def emit_bus_lifecycle(self, event: str) -> None:
        """Emit a bus lifecycle event to all registered listeners."""
        with self._bus_lifecycle_lock:
            listeners = tuple(self._bus_lifecycle_listeners)
        for cb in listeners:
            try:
                cb(event)
            except Exception:
                self.log.exception("bus lifecycle listener failed for %s", event)

    def _spawn_source_worker(
        self, *, target, args: tuple, port: ProducerPort, name: str
    ):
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

    def validate_live_can_transport(
        self,
        provider_id: str = "python-can",
        interface: str = "pcan",
        protocol: str = "",
    ) -> tuple[bool, str, str, str]:
        """Validate that (provider_id, interface, protocol) supports live raw CAN streaming."""
        norm_provider = (provider_id or "python-can").strip().lower() or "python-can"
        try:
            prov = self.transport_registry.get(norm_provider)
        except KeyError:
            return (
                False,
                f"Unknown transport provider: {provider_id!r}",
                norm_provider,
                "",
            )
        live_ifaces = prov.live_can_interfaces()
        default_iface = (
            live_ifaces[0]
            if live_ifaces
            else ("pcan" if norm_provider == "python-can" else "can")
        )
        norm_iface = (interface or default_iface).strip().lower() or default_iface
        norm_proto = (protocol or "").strip().lower()
        if not prov.capabilities.can_frames or not live_ifaces:
            return (
                False,
                f"Transport provider {norm_provider!r} does not support live CAN streaming",
                norm_provider,
                norm_iface,
            )
        if norm_provider != "python-can" and norm_iface not in live_ifaces:
            allowed = ", ".join(live_ifaces)
            return (
                False,
                f"Interface {norm_iface!r} on provider {norm_provider!r} does not support live CAN streaming (supported: {allowed})",
                norm_provider,
                norm_iface,
            )
        if (
            norm_provider != "python-can"
            and norm_proto not in ("", "can")
            and norm_proto not in live_ifaces
        ):
            allowed = ", ".join(live_ifaces)
            return (
                False,
                f"Protocol {norm_proto!r} on provider {norm_provider!r} does not support live CAN streaming (supported: {allowed})",
                norm_provider,
                norm_iface,
            )
        return True, "", norm_provider, norm_iface

    def start_pcan(
        self,
        channel: str,
        *,
        listen_only: bool = False,
        provider_id: str = "python-can",
        interface: str = "pcan",
        bitrate: int | None = None,
        reset_channel: bool | None = None,
        protocol: str = "",
        transport_options: dict | None = None,
        capture=None,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[], None] | None = None,
    ) -> bool:
        ok_transport, err_transport, norm_provider, norm_iface = (
            self.validate_live_can_transport(
                provider_id, interface, protocol=protocol
            )
        )
        if not ok_transport:
            if self.source_is_active():
                self.log.error("rejected transport switch: %s", err_transport)
                self._emit_notice(
                    kind="source",
                    severity="error",
                    detail=err_transport,
                )
            else:
                self.set_source_status("error", err_transport)
            return False
        self.stop_source(
            on_stop_recording=on_stop_recording,
            on_clear_player=on_clear_player,
        )
        stripped = channel.strip()
        if not stripped:
            label = (
                "PCAN"
                if norm_provider == "python-can" and norm_iface == "pcan"
                else f"{norm_provider}/{norm_iface}"
            )
            self.set_source_status("error", f"{label} channel is empty")
            return False
        if bitrate is not None and int(bitrate) > 0:
            self.bitrate = int(bitrate)
        if on_new_model is not None:
            on_new_model()
        else:
            self.new_model()
        eff_reset = (
            self.reset_channel if reset_channel is None else bool(reset_channel)
        )
        config = PcanConfiguration(
            channel=stripped,
            bitrate=self.bitrate,
            listen_only=listen_only,
            reset_channel=eff_reset,
            provider_id=norm_provider,
            interface=norm_iface,
            protocol=(protocol or norm_iface).strip().lower(),
            options=dict(transport_options or {}),
        )
        self.stop_event = threading.Event()
        self.control_requests = ControlMailbox(capacity=CONTROL_QUEUE_SIZE)
        self.control_active = not config.listen_only
        self.transport_provider = norm_provider
        self.transport_interface = norm_iface
        self.pcan_channel = config.channel
        self.pcan_listen_only = config.listen_only
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        port = self.allocate_source_port()
        use_legacy_pcan = norm_provider == "python-can" and norm_iface == "pcan"
        if use_legacy_pcan:
            target_fn = run_pcan
        else:
            reg = self.transport_registry

            def target_fn(*fn_args):
                return run_transport(*fn_args, registry=reg)

        worker_args = (
            config,
            self.stop_event,
            port,
            self.control_requests,
            self.source_capture() if capture is None else capture,
            self.source_gate,
        )
        self.worker = self._spawn_source_worker(
            target=target_fn,
            args=worker_args,
            port=port,
            name="pcan-reader" if use_legacy_pcan else f"{norm_provider}-reader",
        )
        self.set_source_status("connecting", f"opening {stripped}")
        self.worker.start()
        return True

    def start_transport(
        self,
        config: TransportConfig,
        *,
        capture=None,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[], None] | None = None,
    ) -> bool:
        """Start any CAN-capable TransportProvider using a session-only TransportConfig."""
        return self.start_pcan(
            config.channel,
            listen_only=config.listen_only,
            provider_id=config.provider_id,
            interface=config.interface,
            bitrate=config.bitrate if int(config.bitrate or 0) > 0 else None,
            reset_channel=config.reset_channel,
            protocol=config.protocol,
            transport_options=config.options,
            capture=capture,
            on_stop_recording=on_stop_recording,
            on_clear_player=on_clear_player,
            on_new_model=on_new_model,
        )

    def external_sensor_channels(self) -> tuple[ExternalChannelDef, ...]:
        """Return currently registered external sensor channel definitions."""
        return tuple(self._external_channel_defs.values())

    def active_external_sensors(self) -> tuple[str, ...]:
        """Return IDs of currently attached auxiliary external sensors."""
        return tuple(self._external_sensors.keys())

    def _rebuild_external_runtime(self) -> None:
        self.sync_workspace_runtime()
        self.data_epoch += 1

    def _register_external_channel_defs(
        self,
        channels: tuple[ExternalChannelDef, ...] | list[ExternalChannelDef],
        *,
        sensor_id: str | None = None,
    ) -> bool:
        changed = False
        for ch in channels:
            if sensor_id is not None:
                self._external_sensor_keys.setdefault(sensor_id, set()).add(ch.key)
            if self._external_channel_defs.get(ch.key) != ch:
                self._external_channel_defs[ch.key] = ch
                changed = True
        if changed:
            self._rebuild_external_runtime()
        return changed

    def attach_external_sensor(
        self,
        config: TransportConfig,
        *,
        sensor_id: str | None = None,
        connection: ExternalSensorConnection | None = None,
        start_thread: bool = True,
    ) -> str:
        """Attach an auxiliary wideband/GPS/UDP sensor onto the shared session timeline."""
        if sensor_id is not None:
            sid = sensor_id.strip()
            if not sid:
                raise ValueError("sensor_id cannot be empty")
        else:
            sid = f"ext-{self._external_sensor_seq + 1}"

        if sid in self._external_sensors:
            self.detach_external_sensor(sid)

        if connection is None:
            conn_obj = self.transport_registry.open(config)
            if not isinstance(conn_obj, ExternalSensorConnection):
                conn_obj.close()
                raise TypeError(
                    "attach_external_sensor requires an ExternalSensorConnection"
                )
            conn = conn_obj
        else:
            conn = connection
            if not conn.is_open:
                conn.open()

        self._external_sensor_seq += 1
        seq = self._external_sensor_seq
        stop_ev = threading.Event()
        worker: threading.Thread | None = None
        port: ProducerPort | None = None
        origin: Origin | None = None
        eff_iface = (conn.config.interface or config.interface or "").strip().lower()
        try:
            self._external_sensor_keys[sid] = set()
            if start_thread and eff_iface != "aem_xseries_can":
                origin = Origin("external", seq, self.generation)
                port = self.inbox.producer(origin)
                self._external_sensor_by_origin[origin] = sid

                def _poll_loop() -> None:
                    try:
                        while not stop_ev.is_set():
                            samples = conn.poll_samples(timeout_s=0.05)
                            for sample in samples:
                                port.post(sample)
                    except Exception as exc:
                        if not stop_ev.is_set():
                            self.log.warning("external sensor %s failed: %s", sid, exc)
                            try:
                                conn.close()
                            except Exception:
                                pass
                            port.post(
                                WorkerExited(
                                    at=self.clock.monotonic(),
                                    detail=str(exc),
                                )
                            )

                worker = self.thread_factory(
                    target=_poll_loop,
                    daemon=True,
                    name=f"ext-sensor-{sid}",
                )
                worker.start()
            self._register_external_channel_defs(conn.channel_defs(), sensor_id=sid)
        except Exception:
            if worker is not None:
                stop_ev.set()
            if origin is not None:
                self._external_sensor_by_origin.pop(origin, None)
            self._external_sensor_keys.pop(sid, None)
            try:
                conn.close()
            except Exception:
                pass
            raise

        self._external_sensors[sid] = (conn, stop_ev, worker, port, origin)
        return sid

    def detach_external_sensor(self, sensor_id: str) -> bool:
        entry = self._external_sensors.pop(sensor_id, None)
        if entry is None:
            return False
        conn, stop_ev, worker, port, origin = entry
        stop_ev.set()
        if port is not None:
            port.seal_frames()
        if origin is not None:
            self._external_sensor_by_origin.pop(origin, None)
        try:
            conn.close()
        except Exception:
            pass
        if (
            worker is not None
            and worker.is_alive()
            and worker is not threading.current_thread()
        ):
            worker.join(timeout=0.5)

        removed_keys = self._external_sensor_keys.pop(sensor_id, set())
        for ch in conn.channel_defs():
            removed_keys.add(ch.key)

        still_owned_keys: set[str] = set()
        rebuilt_defs: dict[str, ExternalChannelDef] = {}
        for other_sid, (other_conn, _ev, _th, _p, _orig) in self._external_sensors.items():
            for ch in other_conn.channel_defs():
                rebuilt_defs[ch.key] = ch
                still_owned_keys.add(ch.key)
            for k in self._external_sensor_keys.get(other_sid, ()):
                still_owned_keys.add(k)
                if k not in rebuilt_defs and k in self._external_channel_defs:
                    rebuilt_defs[k] = self._external_channel_defs[k]

        stale_keys = removed_keys - still_owned_keys
        if stale_keys:
            self.model.clear_external_values(stale_keys)
        if not self._external_sensors:
            self._external_channel_defs.clear()
            self.model.clear_external_values()
        else:
            self._external_channel_defs = rebuilt_defs
        self._rebuild_external_runtime()
        return True

    def stop_all_external_sensors(self) -> None:
        for sid in list(self._external_sensors.keys()):
            self.detach_external_sensor(sid)

    def protocol_channels(self) -> tuple[ProtocolParameter, ...]:
        """Return currently registered diagnostic protocol channel definitions."""
        return tuple(self._protocol_channel_defs.values())

    def active_protocol_sessions(self) -> tuple[str, ...]:
        """Return IDs of currently attached diagnostic protocol polling sessions."""
        return tuple(self._protocol_sessions.keys())

    @property
    def logger_xml_definition(self) -> LoggerXmlDefinition | None:
        return self._logger_xml_def

    def _register_protocol_channel_defs(
        self,
        channels: tuple[ProtocolParameter, ...] | list[ProtocolParameter],
        *,
        session_id: str | None = None,
    ) -> bool:
        changed = False
        for ch in channels:
            if session_id is not None:
                self._protocol_keys.setdefault(session_id, set()).add(ch.key)
                if ch.logparam:
                    self._protocol_logparams.setdefault(session_id, set()).add(
                        ch.logparam
                    )
            if self._protocol_channel_defs.get(ch.key) != ch:
                self._protocol_channel_defs[ch.key] = ch
                changed = True
        if changed:
            self._rebuild_external_runtime()
        return changed

    def _rebuild_protocol_channel_defs(self) -> None:
        merged: dict[str, ProtocolParameter] = dict(self._logger_xml_channel_defs)
        for tap_defs in self._static_protocol_channel_defs.values():
            merged.update(tap_defs)
        merged.update(self._replay_channel_defs)
        for other_sid, (other_sess, _ev, _th, _p, _orig) in self._protocol_sessions.items():
            for ch in other_sess.channel_defs():
                merged[ch.key] = ch
            for k in self._protocol_keys.get(other_sid, ()):
                if k not in merged and k in self._protocol_channel_defs:
                    merged[k] = self._protocol_channel_defs[k]
        self._protocol_channel_defs = merged

    def register_can_protocol_tap(
        self,
        tap_id: str,
        decoder_fn: Callable[[FrameRecord, float], ProtocolSample | None],
        channels: Sequence[ProtocolParameter] = (),
    ) -> None:
        """Register a passive live-CAN protocol decoder (e.g. DBC) and persist its catalog channels."""
        tid = str(tap_id).strip()
        if not tid:
            raise ValueError("tap_id cannot be empty")
        if not callable(decoder_fn):
            raise TypeError("decoder_fn must be callable")
        prev_defs = self._static_protocol_channel_defs.get(tid, {})
        prev_keys = set(self._protocol_keys.get(tid, ())) | set(prev_defs.keys())
        prev_lps = set(self._protocol_logparams.get(tid, ())) | {
            ch.logparam for ch in prev_defs.values() if ch.logparam
        }
        ch_tuple = tuple(channels)
        new_keys = {ch.key for ch in ch_tuple}
        new_lps = {ch.logparam for ch in ch_tuple if ch.logparam}
        self._can_protocol_taps[tid] = (decoder_fn, ch_tuple)
        self._static_protocol_channel_defs[tid] = {ch.key: ch for ch in ch_tuple}
        self._protocol_keys[tid] = new_keys
        self._protocol_logparams[tid] = new_lps

        dropped_keys = prev_keys - new_keys
        dropped_lps = prev_lps - new_lps
        if dropped_keys or dropped_lps:
            still_keys: set[str] = set()
            still_lps: set[str] = set()
            for other_sid, (other_sess, _ev, _th, _p, _orig) in self._protocol_sessions.items():
                for ch in other_sess.channel_defs():
                    still_keys.add(ch.key)
                    if ch.logparam:
                        still_lps.add(ch.logparam)
                still_keys.update(self._protocol_keys.get(other_sid, ()))
                still_lps.update(self._protocol_logparams.get(other_sid, ()))
            for other_tid, defs in self._static_protocol_channel_defs.items():
                if other_tid == tid:
                    continue
                for ch in defs.values():
                    still_keys.add(ch.key)
                    if ch.logparam:
                        still_lps.add(ch.logparam)
                still_keys.update(self._protocol_keys.get(other_tid, ()))
                still_lps.update(self._protocol_logparams.get(other_tid, ()))
            stale_keys = dropped_keys - still_keys
            stale_lps = dropped_lps - still_lps
            if stale_keys or stale_lps:
                self.model.clear_protocol_values(stale_keys, logparams=stale_lps)
                self.data_epoch += 1

        self._rebuild_protocol_channel_defs()
        self._rebuild_external_runtime()

    def unregister_can_protocol_tap(self, tap_id: str) -> bool:
        """Remove a passive live-CAN protocol tap, clearing its catalog channels and live values."""
        tid = str(tap_id).strip()
        existed = (
            tid in self._can_protocol_taps
            or tid in self._static_protocol_channel_defs
            or tid in self._protocol_keys
        )
        self._can_protocol_taps.pop(tid, None)
        removed_defs = self._static_protocol_channel_defs.pop(tid, {})
        removed_keys = self._protocol_keys.pop(tid, set())
        removed_lps = self._protocol_logparams.pop(tid, set())
        for ch in removed_defs.values():
            removed_keys.add(ch.key)
            if ch.logparam:
                removed_lps.add(ch.logparam)
        if not existed:
            return False

        still_keys: set[str] = set()
        still_lps: set[str] = set()
        for other_sid, (other_sess, _ev, _th, _p, _orig) in self._protocol_sessions.items():
            for ch in other_sess.channel_defs():
                still_keys.add(ch.key)
                if ch.logparam:
                    still_lps.add(ch.logparam)
            still_keys.update(self._protocol_keys.get(other_sid, ()))
            still_lps.update(self._protocol_logparams.get(other_sid, ()))
        for other_tid, defs in self._static_protocol_channel_defs.items():
            for ch in defs.values():
                still_keys.add(ch.key)
                if ch.logparam:
                    still_lps.add(ch.logparam)
            still_keys.update(self._protocol_keys.get(other_tid, ()))
            still_lps.update(self._protocol_logparams.get(other_tid, ()))

        stale_keys = removed_keys - still_keys
        stale_lps = removed_lps - still_lps
        replay_active = self.player is not None or bool(self._replay_channel_defs)
        if not self._protocol_sessions and not self._can_protocol_taps and not replay_active:
            self.model.clear_protocol_values()
        elif stale_keys or stale_lps:
            if replay_active:
                replay_keys = set(self._replay_channel_defs.keys())
                stale_keys = stale_keys - replay_keys
                stale_lps = stale_lps - replay_keys
            if stale_keys or stale_lps:
                self.model.clear_protocol_values(stale_keys, logparams=stale_lps)
        self._rebuild_protocol_channel_defs()
        self._rebuild_external_runtime()
        self.data_epoch += 1
        return True

    def load_logger_xml(
        self,
        source: str | Path | LoggerXmlDefinition,
        *,
        ecu_id: str | None = None,
        protocol_id: str = "SSM",
        protocol_prefix: str = "ssm",
    ) -> LoggerXmlDefinition:
        """Load a RomRaider ``logger_*.xml`` definition and expose parameters in ChannelCatalog."""
        if isinstance(source, LoggerXmlDefinition):
            defn = source
        else:
            defn = RomRaiderLoggerXmlProvider().load_file(
                source, protocol_id=protocol_id
            )
        self._logger_xml_def = defn
        params = defn.parameters_for_ecu(
            ecu_id=ecu_id,
            protocol_prefix=protocol_prefix,
            unit_system="metric",
        )
        self._logger_xml_channel_defs = {ch.key: ch for ch in params}
        self._rebuild_protocol_channel_defs()
        self._rebuild_external_runtime()
        return defn

    def attach_protocol_session(
        self,
        session: ProtocolSession,
        *,
        session_id: str | None = None,
        start_thread: bool = True,
        poll_interval_s: float = 0.05,
    ) -> str:
        """Attach an OBD-II / UDS / plugin protocol polling session onto the live timeline."""
        if session_id is not None:
            sid = session_id.strip()
            if not sid:
                raise ValueError("session_id cannot be empty")
        else:
            sid = f"proto-{self._protocol_seq + 1}"

        if sid in self._protocol_sessions:
            self.detach_protocol_session(sid)

        if not session.is_open:
            session.open()

        self._protocol_seq += 1
        seq = self._protocol_seq
        stop_ev = threading.Event()
        worker: threading.Thread | None = None
        port: ProducerPort | None = None
        origin: Origin | None = None
        interval = max(0.005, float(poll_interval_s))
        try:
            self._protocol_keys[sid] = set()
            self._protocol_logparams[sid] = set()
            self._register_protocol_channel_defs(
                session.channel_defs(), session_id=sid
            )
            if start_thread:
                origin = Origin("protocol", seq, self.generation)
                port = self.inbox.producer(origin)
                self._protocol_by_origin[origin] = sid

                def _poll_loop() -> None:
                    try:
                        while not stop_ev.is_set():
                            sample = session.poll_once(timeout_s=0.35)
                            if sample.values:
                                port.post(sample)
                            stop_ev.wait(interval)
                    except Exception as exc:
                        if not stop_ev.is_set():
                            self.log.warning(
                                "protocol session %s failed: %s", sid, exc
                            )
                            try:
                                session.close()
                            except Exception:
                                pass
                            port.post(
                                WorkerExited(
                                    at=self.clock.monotonic(),
                                    detail=str(exc),
                                )
                            )

                worker = self.thread_factory(
                    target=_poll_loop,
                    daemon=True,
                    name=f"proto-{sid}",
                )
            self._protocol_sessions[sid] = (session, stop_ev, worker, port, origin)
            if worker is not None:
                worker.start()
        except Exception:
            self._protocol_sessions.pop(sid, None)
            if worker is not None:
                stop_ev.set()
            if origin is not None:
                self._protocol_by_origin.pop(origin, None)
            self._protocol_keys.pop(sid, None)
            self._protocol_logparams.pop(sid, None)
            self._rebuild_protocol_channel_defs()
            self._rebuild_external_runtime()
            try:
                session.close()
            except Exception:
                pass
            raise

        return sid

    def detach_protocol_session(self, session_id: str) -> bool:
        entry = self._protocol_sessions.pop(session_id, None)
        if entry is None:
            return False
        session, stop_ev, worker, port, origin = entry
        stop_ev.set()
        if port is not None:
            port.seal_frames()
        if origin is not None:
            self._protocol_by_origin.pop(origin, None)
        try:
            session.close()
        except Exception:
            pass
        if (
            worker is not None
            and worker.is_alive()
            and worker is not threading.current_thread()
        ):
            worker.join(timeout=0.5)

        removed_keys = self._protocol_keys.pop(session_id, set())
        removed_lps = self._protocol_logparams.pop(session_id, set())
        for ch in session.channel_defs():
            removed_keys.add(ch.key)
            if ch.logparam:
                removed_lps.add(ch.logparam)

        still_keys: set[str] = set()
        still_lps: set[str] = set()
        for other_sid, (other_sess, _ev, _th, _p, _orig) in self._protocol_sessions.items():
            for ch in other_sess.channel_defs():
                still_keys.add(ch.key)
                if ch.logparam:
                    still_lps.add(ch.logparam)
            still_keys.update(self._protocol_keys.get(other_sid, ()))
            still_lps.update(self._protocol_logparams.get(other_sid, ()))

        for other_tid, defs in self._static_protocol_channel_defs.items():
            for ch in defs.values():
                still_keys.add(ch.key)
                if ch.logparam:
                    still_lps.add(ch.logparam)
            still_keys.update(self._protocol_keys.get(other_tid, ()))
            still_lps.update(self._protocol_logparams.get(other_tid, ()))

        stale_keys = removed_keys - still_keys
        stale_lps = removed_lps - still_lps
        replay_active = self.player is not None or bool(self._replay_channel_defs)
        if not self._protocol_sessions and not self._can_protocol_taps and not replay_active:
            self.model.clear_protocol_values()
        elif stale_keys or stale_lps:
            if replay_active:
                replay_keys = set(self._replay_channel_defs.keys())
                stale_keys = stale_keys - replay_keys
                stale_lps = stale_lps - replay_keys
            if stale_keys or stale_lps:
                self.model.clear_protocol_values(stale_keys, logparams=stale_lps)
        self._rebuild_protocol_channel_defs()
        self._rebuild_external_runtime()
        self.data_epoch += 1
        return True

    def stop_all_protocol_sessions(self) -> None:
        for sid in list(self._protocol_sessions.keys()):
            self.detach_protocol_session(sid)

    def ingest_protocol_sample(
        self,
        sample: ProtocolSample,
        *,
        channels: tuple[ProtocolParameter, ...] = (),
        session_id: str | None = None,
        now: float | None = None,
        record: bool = True,
    ) -> bool:
        """Merge one diagnostic protocol sample onto the live model, timeline, and tracker."""
        if self.player is not None or self.replay_loading is not None:
            return False
        ts = self.clock.monotonic() if now is None else float(now)
        if not sample.values and not sample.logparam_values:
            return False
        if channels:
            self._register_protocol_channel_defs(channels, session_id=session_id)
        updated = self.model.ingest_protocol_sample(
            sample.values,
            timestamp=sample.timestamp if getattr(sample, "timestamp", None) is not None else ts,
            received_monotonic=ts,
            logparam_values=sample.logparam_values,
        )
        if updated:
            self._record_live_sample(ts)
            if record and self.recorder is not None and self.source_state != "connected":
                self.record_snapshot(None, ts)
        return updated

    def ingest_external_sample(
        self,
        sample: ExternalSensorSample,
        *,
        channels: tuple[ExternalChannelDef, ...] = (),
        sensor_id: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Merge one external sensor sample onto the live model, timeline, and active recording."""
        ts = self.clock.monotonic() if now is None else float(now)
        normalized_values: dict[str, float] = {}
        for raw_key, raw_val in sample.values.items():
            try:
                ext_key = sanitize_external_key(raw_key)
            except ValueError:
                continue
            normalized_values[ext_key] = raw_val
        if not normalized_values:
            return False
        inferred = list(channels)
        for key in normalized_values:
            if sensor_id is not None:
                self._external_sensor_keys.setdefault(sensor_id, set()).add(key)
            if key not in self._external_channel_defs and all(
                c.key != key for c in inferred
            ):
                inferred.append(
                    ExternalChannelDef(
                        key=key,
                        label=make_external_label(key),
                        unit="",
                        digits=2,
                        group="External Sensors",
                    )
                )
        if inferred:
            self._register_external_channel_defs(inferred, sensor_id=sensor_id)
        updated = self.model.ingest_external_sample(
            normalized_values,
            source_id=getattr(sample, "source_id", "") or (sensor_id or ""),
            timestamp=sample.timestamp if getattr(sample, "timestamp", None) is not None else ts,
            received_monotonic=ts,
        )
        if updated:
            self._record_live_sample(ts)
        return updated

    def submit_raw_can_frames(
        self,
        frames: list[tuple[int, bytes, bool, bool, float]],
    ) -> tuple[bool, str, int | None]:
        """Queue validated raw CAN TX frames onto an active/ACK CAN connection."""
        if not frames:
            return False, "no frames to transmit", None
        if self.player is not None:
            return False, "CAN transmit is unavailable while replay is active", None
        if self.demo_source:
            return (
                False,
                "raw CAN transmit requires an active/ACK CAN connection (not demo)",
                None,
            )
        if (
            self.control_requests is None
            or self.worker is None
            or not self.worker.is_alive()
        ):
            return False, "CAN transmit requires an active CAN connection", None
        if not self.control_active:
            return (
                False,
                "CAN transmit requires an active/ACK connection (currently listen-only)",
                None,
            )
        req_id = self._allocate_request_id()
        batch = tuple(
            ControlRequest(
                command="raw_tx",
                can_id=int(can_id),
                payload=bytes(payload),
                spacing=max(0.0, float(spacing)),
                request_id=req_id,
                frame_index=idx,
                final=(idx == len(frames) - 1),
                is_extended_id=bool(is_ext),
                is_remote_frame=bool(is_rtr),
            )
            for idx, (can_id, payload, is_ext, is_rtr, spacing) in enumerate(frames)
        )
        result = self._submit_control_batch(batch)
        if result == "full":
            return False, "CAN transmit queue is full", None
        if result != "accepted":
            return False, f"CAN transmit queue rejected batch ({result})", None
        return True, f"queued {len(batch)} raw CAN frame(s)", req_id

    def start_demo(
        self,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[], None] | None = None,
    ) -> bool:
        """Start the built-in universal synthetic telemetry demo source."""
        self.stop_source(
            on_stop_recording=on_stop_recording,
            on_clear_player=on_clear_player,
        )
        if on_new_model is not None:
            on_new_model()
        else:
            self.new_model()
        self.demo_source = True
        self.stop_event = threading.Event()
        self.control_requests = ControlMailbox(capacity=CONTROL_QUEUE_SIZE)
        self.control_active = False
        self.source_gate = GateHolder(SourceGate(generation=self.generation))
        port = self.allocate_source_port()
        self.worker = self._spawn_source_worker(
            target=run_demo,
            args=(self.stop_event, port),
            port=port,
            name="telemetry-demo",
        )
        self.worker.start()
        return True

    def metric_value(
        self, key: str, now: float | None = None, *, convert_units: bool = True
    ):
        del now
        if key.startswith("fx:") and self.virtual_engine is not None:
            numeric = self.model.numeric_values()
            val = self.virtual_engine.evaluate(
                key,
                numeric.get,
            )
        elif key in RUN_METRICS:
            run = self.model.drive.acceleration.run(RUN_METRICS[key])
            val = None if run.last is None else run.last.seconds
        else:
            val = self.model.value(key)
        if (
            convert_units
            and isinstance(val, (int, float))
            and not isinstance(val, bool)
            and math.isfinite(val)
        ):
            conv = self._display_unit_conversion(key)
            if conv is not None:
                return conv.apply(float(val))
        return val

    def convert_display_value(self, key: str, base_value: float) -> float:
        """Convert a canonical base-unit scalar to active display units."""
        fval = float(base_value)
        if not math.isfinite(fval):
            return fval
        conv = self._display_unit_conversion(key)
        return conv.apply(fval) if conv is not None else fval

    def describe_metric(self, key: str) -> str:
        """Return human-readable channel description from presentation or catalog."""
        if self.presentation is not None:
            text = self.presentation.describe(key)
            if text:
                return text
        spec = self.catalog.get(key) if self.catalog is not None else None
        return spec.description if spec is not None and spec.description else ""

    def snapshot(self, now: float | None = None) -> ViewSnapshot:
        """Build an immutable view snapshot and advance paint-tick state."""
        current = self.clock.monotonic() if now is None else now
        raw_text = None
        if self.bus_recording.writer is not None:
            if (
                current - self._last_raw_status_at >= 0.25
                or self.raw_record_status in {"TRC: idle", "TRC: off"}
            ):
                self.raw_record_status = self.bus_recording.status()
                self._last_raw_status_at = current
            raw_text = self.raw_record_status

        stats = self.model.stats(current)
        age = stats.last_snapshot_age
        if self.source_state == "error":
            status = StatusBadge("ERROR", "red")
        elif self.source_state not in {"connected"}:
            status = StatusBadge(self.source_state.upper(), "muted")
        elif self.player is not None and not self.player.playing:
            status = StatusBadge("PAUSED", "amber")
        elif age is None:
            status = StatusBadge("WAITING FOR DATA", "amber")
        elif age > 0.5:
            status = StatusBadge(f"STALE {age:.1f}s", "red")
        elif (
            self.player is not None
            and getattr(self.player.timeline, "kind", "") == "CSV"
        ):
            status = StatusBadge("CSV REPLAY", "green")
        elif self.demo_source:
            status = StatusBadge("DEMO", "green")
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

        health = HealthCounters(
            tick=stats.completed_groups,
            groups=stats.completed_groups,
            mismatch=stats.schema_mismatches,
            errors=stats.error_frames,
            overrun="--",
            tx_abort="--",
            flags="ok" if status.role == "green" else "--",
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
                f"Samples: {stats.snapshot_hz:5.1f} Hz | "
                f"Frames: {stats.telemetry_frame_hz:6.1f} Hz"
            ),
            loss_text=(
                f"Errors: {stats.error_frames} | "
                f"Source drops: {self.source_drops}"
            ),
            raw_record_text=raw_text,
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

    def pump_step(
        self,
        budget: PumpBudget | None = None,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_open_replay: Callable[[object], None] | None = None,
        on_record_snapshot: Callable[[Any, float], None] | None = None,
        on_advance_replay: Callable[[float], bool] | None = None,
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
                break
            envelope = pulled.envelope
            processed += 1
            if envelope.origin.resource == "external":
                sid = self._external_sensor_by_origin.get(envelope.origin)
                if sid is None:
                    self._last_watermark = envelope.accepted_at
                    continue
                if isinstance(envelope.event, WorkerExited):
                    self.detach_external_sensor(sid)
                    self._last_watermark = envelope.accepted_at
                    continue
                if isinstance(envelope.event, ExternalSensorSample):
                    entry = self._external_sensors.get(sid)
                    extra_defs = entry[0].channel_defs() if entry is not None else ()
                    if self.ingest_external_sample(
                        envelope.event,
                        channels=extra_defs,
                        sensor_id=sid,
                        now=envelope.accepted_at,
                    ):
                        new_snapshot = True
                self._last_watermark = envelope.accepted_at
                continue
            if envelope.origin.resource == "protocol":
                sid = self._protocol_by_origin.get(envelope.origin)
                if sid is None:
                    self._last_watermark = envelope.accepted_at
                    continue
                if isinstance(envelope.event, WorkerExited):
                    detail = str(getattr(envelope.event, "detail", "") or "").strip()
                    self.detach_protocol_session(sid)
                    if detail:
                        self._emit_notice(
                            origin_sequence=envelope.sequence,
                            origin=envelope.origin,
                            kind="protocol",
                            severity="warning",
                            detail=f"Protocol session {sid} stopped: {detail}",
                        )
                    self._last_watermark = envelope.accepted_at
                    continue
                if isinstance(envelope.event, ProtocolSample):
                    entry = self._protocol_sessions.get(sid)
                    known_keys = self._protocol_keys.get(sid, set())
                    extra_defs = (
                        entry[0].channel_defs()
                        if (
                            entry is not None
                            and any(k not in known_keys for k in envelope.event.values)
                        )
                        else ()
                    )
                    if self.ingest_protocol_sample(
                        envelope.event,
                        channels=extra_defs,
                        session_id=sid,
                        now=envelope.accepted_at,
                    ):
                        new_snapshot = True
                self._last_watermark = envelope.accepted_at
                continue
            if envelope.origin.resource != "source":
                self._handle_worker_event(envelope)
                self._last_watermark = envelope.accepted_at
                continue
            if envelope.origin.generation != self.generation:
                if isinstance(envelope.event, WorkerExited):
                    self._pending_resources.discard(envelope.origin)
                    self._handle_retired_source_event(envelope)
                elif isinstance(envelope.event, (FrameRecord, SnapshotRecord)):
                    self.stale_discards += 1
                else:
                    self._handle_retired_source_event(envelope)
                continue
            event = envelope.event
            if isinstance(event, WorkerExited):
                self._pending_resources.discard(envelope.origin)
                if (
                    not self.demo_source
                    and self._disconnect_emitted_gen != self.generation
                ):
                    self._disconnect_emitted_gen = self.generation
                    self.emit_bus_lifecycle("disconnected")
            elif isinstance(event, SourceStatus):
                self.set_source_status(event.state, event.detail)
                if event.state == "connected":
                    if self._disconnect_emitted_gen == self.generation:
                        self._disconnect_emitted_gen = -1
                    open_at = event.at if event.at is not None else current
                    self.model.clock = FrameClock(open_at)
                if event.state in {"stopped", "error"}:
                    self.replay_loading = None
                    stop_recording_fn()
                    if (
                        not self.demo_source
                        and self._disconnect_emitted_gen != self.generation
                    ):
                        self._disconnect_emitted_gen = self.generation
                        self.emit_bus_lifecycle("disconnected")
            elif isinstance(event, EcuIdentity):
                pass
            elif isinstance(event, ControlStatus):
                sent = event.state == "sent"
                if sent and event.command == "live_tuning":
                    self.log.debug("control %s: %s", event.command, event.detail)
                else:
                    prefix = "Control" if sent else "Control error"
                    self.set_control_status(f"{prefix}: {event.detail}")
                    (self.log.info if sent else self.log.error)(
                        "control %s: %s",
                        event.command,
                        event.detail,
                    )
            elif isinstance(event, ReplayProgress):
                self.replay_loading = event
                if self._on_replay_bar is not None:
                    self._on_replay_bar()
            elif isinstance(event, ReplayLoaded):
                self.replay_loading = None
                open_replay_fn(event.timeline)
            elif isinstance(event, SnapshotRecord):
                snap_now = (
                    event.received_monotonic
                    if event.received_monotonic is not None
                    else envelope.accepted_at
                )
                if self.model.ingest_snapshot(event, now=snap_now):
                    new_snapshot = True
                    self._record_live_sample(snap_now)
                    record_snapshot_fn(event, snap_now)
            elif isinstance(event, FrameRecord):
                frame_now = (
                    event.received_monotonic
                    if event.received_monotonic is not None
                    else envelope.accepted_at
                )
                if self._external_sensors:
                    for sid, (conn, _ev, _th, _p, _orig) in tuple(
                        self._external_sensors.items()
                    ):
                        try:
                            ext_samples = conn.feed_can_frame(event, now=frame_now)
                        except Exception as exc:
                            self.log.warning(
                                "external sensor %s CAN tap error: %s", sid, exc
                            )
                            continue
                        for ext_sample in ext_samples:
                            if self.ingest_external_sample(
                                ext_sample,
                                channels=conn.channel_defs(),
                                sensor_id=sid,
                                now=frame_now,
                            ):
                                new_snapshot = True
                tap_updated = False
                if self._can_protocol_taps:
                    for tid, (tap_fn, _tap_channels) in tuple(
                        self._can_protocol_taps.items()
                    ):
                        try:
                            tap_sample = tap_fn(event, frame_now)
                        except Exception as exc:
                            self.log.warning("CAN protocol tap %s error: %s", tid, exc)
                            continue
                        if tap_sample is not None and self.ingest_protocol_sample(
                            tap_sample,
                            channels=(),
                            session_id=tid,
                            now=frame_now,
                            record=False,
                        ):
                            new_snapshot = True
                            tap_updated = True
                self._dispatch_can_rx(event, from_capture=False)
                decoded_updated = self.model.ingest_frame(event, now=frame_now)
                if decoded_updated:
                    new_snapshot = True
                    self._record_live_sample(frame_now)
                    record_snapshot_fn(event, frame_now)
                elif tap_updated and self.recorder is not None:
                    record_snapshot_fn(event, frame_now)
            self._last_watermark = envelope.accepted_at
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
        on_record_snapshot: Callable[[Any, float], None] | None = None,
        on_advance_replay: Callable[[float], bool] | None = None,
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
            now=now,
            consume_notices=False,
        )
        return result.new_snapshot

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
