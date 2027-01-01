"""Static typing host contract shared by ``DashboardController`` mixins."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import logging
    import queue
    import threading
    from collections import deque
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from contextlib import AbstractContextManager
    from pathlib import Path

    from nulz import channels as dashboard_channels
    from nulz import csv_log as dashboard_csv
    from nulz import presentation as dashboard_presentation
    from nulz import settings as dashboard_settings
    from nulz import units as dashboard_units
    from nulz import virtuals as dashboard_virtuals
    from nulz._controller_catalog import _PluginChannelMeta
    from nulz._controller_protocol_live import (
        ConnectionMode,
        ProtocolSessionMeta,
        _ProtocolSessionSync,
    )
    from nulz._source_analytics import SourceSessionState
    from nulz.controller_types import Clock, PrimarySourceKind, PumpResult, SeekToken, _PendingSeek
    from nulz.diagnostics import DiagnosticTargetSpec
    from nulz.events import EventDetector, EventRecord, TimeSeriesBuffer
    from nulz.inbox import Envelope, Inbox, Notice, NoticeKind, NoticeSeverity, Origin, ProducerPort
    from nulz.model import (
        CanSnapshotCoalescer,
        FrameClock,
        FrameRecord,
        PendingCanSnapshot,
        SnapshotRecord,
        TelemetryModel,
    )
    from nulz.plugins.api_runtime import DemoSourceProvider
    from nulz.plugins.host import PluginHost
    from nulz.protocols import (
        LoggerXmlDefinition,
        ProtocolParameter,
        ProtocolRegistry,
        ProtocolSample,
        ProtocolSession,
    )
    from nulz.raw_bus import RawBusMonitor
    from nulz.raw_log import BusRecording
    from nulz.recording import FieldBinding, TelemetryMlgRecorder
    from nulz.replay import ReplayPlayer, ReplayProgress, Timeline
    from nulz.runtime import AsyncMlgWriter, AsyncSettingsWriter, MlgMarker, MlgRow
    from nulz.sources import ControlMailbox, GateHolder
    from nulz.telemetry.watch_manager import DynamicWatchManager
    from nulz.transport import (
        ExternalChannelDef,
        ExternalSensorConnection,
        ExternalSensorSample,
        TransportConnection,
        TransportRegistry,
    )


class _ControllerHost:
    """Type-checking base declaring shared ``DashboardController`` attributes and methods."""

    if TYPE_CHECKING:
        bitrate: int
        reset_channel: bool
        replay_speed: float
        replay_loop: bool
        clock: Clock
        log: logging.Logger
        thread_factory: Callable[..., threading.Thread]
        recorder_factory: Callable[..., TelemetryMlgRecorder]
        _on_source_status: Callable[[str, str], None] | None
        _on_control_status: Callable[[str], None] | None
        _on_record_status: Callable[[str], None] | None
        _on_raw_record_status: Callable[[str], None] | None
        _on_record_state: Callable[[bool], None] | None
        _on_replay_bar: Callable[[], None] | None
        _on_replay_controls: Callable[[], None] | None
        _on_replay_note: Callable[[str], None] | None
        _on_settings_error: Callable[[Path | None, str], None] | None
        _snapshot_listeners: list[Callable[[dict[str, float], float, bool], None]]

        settings_path: Path | None
        settings: dashboard_settings.Settings
        plugin_host: PluginHost
        presentation: dashboard_presentation.Presentation
        hero_catalog: dict[str, dashboard_presentation.Metric]
        hero_choices: tuple[dashboard_settings.HeroChoice, ...]
        _presentation_descriptions_sig: tuple[tuple[str, str], ...] | None

        inbox: Inbox
        generation: int
        _next_instance_id: int
        active_source_port: ProducerPort | None
        source_drops: int
        stale_discards: int
        _next_notice_id: int
        _notices: list[Notice]
        _last_watermark: float | None
        _pending_resources: set[Origin]
        _source_stop_callbacks: list[Callable[[], None]]
        closing: bool

        _timer_ranges: tuple[tuple[float, float], ...]
        model: TelemetryModel
        _can_coalescer: CanSnapshotCoalescer

        _settings_writer: AsyncSettingsWriter | None
        stop_event: threading.Event | None
        worker: threading.Thread | None
        _manual_source_active: bool
        _retiring_workers: list[threading.Thread]
        control_requests: ControlMailbox | queue.Queue[object] | None
        control_active: bool
        source_gate: GateHolder
        _request_id_lock: threading.Lock
        _next_request_id: int
        _can_rx_lock: threading.Lock
        _can_rx_listeners: list[tuple[int | None, Callable[[int, bytes], None], bool]]
        _pump_can_rx_listeners: list[tuple[int | None, Callable[[int, bytes], None], bool]]
        _can_rx_capture_seen: dict[int, FrameRecord]
        _bus_lifecycle_lock: threading.Lock
        _bus_lifecycle_listeners: list[Callable[[str], None]]
        _disconnect_emitted_gen: int
        _source_session: SourceSessionState | None
        source_state: str
        source_detail: str
        control_status: str
        _last_raw_status_at: float
        demo_source: bool
        demo_source_selection: str
        active_demo_provider: DemoSourceProvider | None
        active_demo_source_id: str | None
        active_demo_source_name: str
        active_demo_scenario: str | None

        transport_registry: TransportRegistry
        log_format_registry: object
        protocol_registry: ProtocolRegistry
        transport_provider: str
        transport_interface: str
        transport_options: dict[str, object]
        pcan_channel: str
        pcan_listen_only: bool

        _external_sensors: dict[
            str,
            tuple[
                ExternalSensorConnection,
                threading.Event,
                threading.Thread | None,
                ProducerPort | None,
                Origin | None,
            ],
        ]
        _external_sensor_by_origin: dict[Origin, str]
        _external_sensor_keys: dict[str, set[str]]
        _external_channel_defs: dict[str, ExternalChannelDef]
        _external_sensor_seq: int

        _protocol_sessions: dict[
            str,
            tuple[
                ProtocolSession,
                threading.Event,
                threading.Thread | None,
                ProducerPort | None,
                Origin | None,
            ],
        ]
        _protocol_by_origin: dict[Origin, str]
        _protocol_keys: dict[str, set[str]]
        _protocol_logparams: dict[str, set[str]]
        _logger_xml_channel_defs: dict[str, ProtocolParameter]
        _static_protocol_channel_defs: dict[str, dict[str, ProtocolParameter]]
        _can_protocol_taps: dict[
            str,
            tuple[
                Callable[[FrameRecord, float], ProtocolSample | None],
                tuple[ProtocolParameter, ...],
            ],
        ]
        _can_tap_frame_counts: dict[str, int]
        _can_tap_last_seen_monotonic: dict[str, float]
        _replay_channel_defs: dict[str, ProtocolParameter]
        _replay_logparam_aliases: dict[str, str]
        _protocol_channel_defs: dict[str, ProtocolParameter]
        _logger_xml_def: LoggerXmlDefinition | None
        _logger_xml_load_error: str
        _logger_xml_projection: tuple[str | None, str, str]
        _protocol_seq: int
        _bus_exclusive_lock: threading.Lock
        _bus_exclusive_owners: set[str]
        _protocol_sessions_lock: threading.Lock
        _protocol_owned_connections: dict[str, TransportConnection]
        _protocol_session_meta: dict[str, ProtocolSessionMeta]
        _protocol_session_sync: dict[str, _ProtocolSessionSync]
        _primary_protocol_session_id: str | None
        _primary_protocol_connecting_gen: int | None
        _primary_protocol_connect_worker: threading.Thread | None
        _primary_protocol_connect_stop: threading.Event | None
        _primary_protocol_connect_origin: Origin | None
        _primary_protocol_target_id: str
        _primary_protocol_target_name: str
        _primary_protocol_protocol_id: str
        _primary_protocol_transport_hint: str
        _last_protocol_target_id: str
        _protocol_watch_mutated_callbacks: list[Callable[[str], None]]
        watch_manager: DynamicWatchManager
        _last_watch_runtime_rev: int

        player: ReplayPlayer | None
        replay_loading: ReplayProgress | None
        replay_note: str
        _next_seek_serial: int
        _pending_seek: _PendingSeek | None
        _loop_start_cache: tuple[int, float, float, TelemetryModel] | None
        _replay_can_decoders_sig: tuple[object, ...] | None
        _replay_event_rules_sig: tuple[object, ...] | None
        _replay_log_format_sig: tuple[object, ...] | None
        data_epoch: int
        last_pump_result: PumpResult | None

        _next_recording_id: int
        _active_recording_id: int | None
        _pending_recording_analytics: dict[int, int | None]
        _active_recording_start_epoch: float
        _last_recording_elapsed: float
        _deferred_mlg_row: MlgRow | MlgMarker | None
        recorder: AsyncMlgWriter | TelemetryMlgRecorder | dashboard_csv.CsvLogRecorder | None
        recording_clock: FrameClock | None
        bus_recording: BusRecording
        raw_bus_monitor: RawBusMonitor
        record_status: str
        raw_record_status: str

        catalog: dashboard_channels.ChannelCatalog | None
        virtual_engine: dashboard_virtuals.VirtualEngine | None
        _mlg_bindings: tuple[FieldBinding, ...]
        history: TimeSeriesBuffer
        _live_time_origin: float | None
        _last_live_snapshot_mono: float | None
        _live_event_detector: EventDetector
        _event_rules_sig: tuple[object, ...]
        _live_events_owned_by_recording: bool
        live_events: list[EventRecord]
        _live_manual_markers: list[EventRecord]
        _live_markers_revision: int
        _live_marker_renames: dict[str, str]
        _live_mlg_path: Path | None
        _live_trc_path: Path | None
        _workspace_catalog_sig: object
        _plugin_channel_meta_cache: (
            tuple[
                PluginHost,
                tuple[object, ...],
                tuple[object, ...],
                tuple[object, ...],
                _PluginChannelMeta,
            ]
            | None
        )
        _preset_owner_map_cache: tuple[tuple[object, ...], dict[str, str]] | None
        _eval_numeric_cache: (
            tuple[
                TelemetryModel,
                int,
                dashboard_virtuals.VirtualEngine | None,
                dict[str, float],
            ]
            | None
        )

        last_ui_group: int
        hero_history: dict[str, deque[float]]

        def send_can_frame(
            self,
            arb_id: int,
            payload: bytes,
            *,
            command: str = "live_tuning",
            spacing_s: float = 0.0,
            is_extended_id: bool = False,
        ) -> bool: ...

        def send_can_batch(
            self,
            arb_id: int,
            payloads: Sequence[bytes],
            *,
            spacing_s: float = 0.0,
            command: str = "dynamic_watch",
            is_extended_id: bool = False,
        ) -> bool: ...

        def active_protocol_sessions(self) -> tuple[str, ...]: ...
        def active_can_protocol_taps(self) -> tuple[str, ...]: ...
        def can_protocol_tap_stats(self, tap_id: str) -> tuple[int, float | None]: ...
        def _init_can_protocol_taps_state(self) -> None: ...
        def _reset_can_tap_stats(self) -> None: ...

        def borrow_protocol_session(
            self,
            session_id: str,
            *,
            mutating: bool = False,
            request_stop: bool = True,
            timeout_s: float = 2.0,
        ) -> AbstractContextManager[ProtocolSession]: ...

        def base_catalog(
            self,
            *,
            include_replay: bool = True,
            include_live_sessions: bool = True,
        ) -> dashboard_channels.ChannelCatalog: ...

        def _active_watch_keys(self) -> frozenset[str]: ...
        def _recording_bindings(
            self,
        ) -> tuple[
            tuple[ExternalChannelDef, ...],
            tuple[ProtocolParameter, ...],
            tuple[FieldBinding, ...],
        ]: ...
        def _csv_recording_channels(
            self,
            base_cat: dashboard_channels.ChannelCatalog,
        ) -> tuple[str, ...]: ...
        def _feed_frame_to_protocol_taps(self, event: FrameRecord, frame_now: float) -> bool: ...
        def _clamp_live_snapshot_mono(self, now: float) -> float: ...
        def _emit_coalesced_can_snapshot(
            self,
            pending: PendingCanSnapshot,
            record_snapshot_fn: Callable[[FrameRecord | SnapshotRecord | None, float], None],
        ) -> None: ...
        def _flush_due_can_snapshot(
            self,
            now: float,
            record_snapshot_fn: Callable[[FrameRecord | SnapshotRecord | None, float], None],
        ) -> bool: ...
        def _flush_pending_can_snapshot_for_stop(self) -> None: ...

        def sync_workspace_runtime(self, *, refresh_plugin_metadata: bool = False) -> None: ...
        def set_primary_source(
            self,
            kind: PrimarySourceKind,
            identity: str = "",
            *,
            persist: bool = True,
        ) -> None: ...
        def apply_preset_demo_source(self, preset_id: str) -> None: ...
        def _preset_owner_map(self) -> dict[str, str]: ...
        def _rematch_replay_decoders_on_reload(self) -> None: ...
        def _clear_replay_plugin_signatures(self) -> None: ...
        def _refresh_replay_on_plugins_reloaded(self) -> None: ...
        def _on_plugin_unloading(self, plugin_id: str) -> None: ...
        def start_demo(
            self,
            *,
            source_id: str | None = None,
            on_stop_recording: Callable[[], None] | None = None,
            on_clear_player: Callable[[], None] | None = None,
            on_new_model: Callable[[], None] | None = None,
        ) -> bool: ...
        def ensure_timer_ranges(self, ranges: Iterable[tuple[float, float]]) -> bool: ...
        def store_settings(self, **changes: object) -> OSError | None: ...
        def set_source_status(self, state: str, detail: str) -> None: ...
        def set_control_status(self, text: str) -> None: ...
        def _set_record_status(self, text: str) -> None: ...
        def _set_raw_record_status(self, text: str) -> None: ...
        def _notify_record_state(self) -> None: ...
        def _set_replay_note(self, text: str) -> None: ...
        def new_model(self) -> None: ...
        def available_demo_sources(self) -> tuple[tuple[str, str, str], ...]: ...
        def set_demo_source_selection(self, source_id: str | None) -> str: ...
        def resolve_demo_source(
            self,
            source_id: str | None = None,
        ) -> tuple[DemoSourceProvider | None, str, str]: ...
        def allocate_source_port(self) -> ProducerPort: ...
        def _spawn_source_worker(
            self,
            *,
            target: Callable[..., object],
            args: tuple[object, ...],
            port: ProducerPort,
            name: str,
        ) -> threading.Thread: ...
        def source_is_active(self, *, has_player: bool | None = None) -> bool: ...
        def _retire_previous_worker(
            self,
            prev_worker: threading.Thread | None,
            *,
            was_demo: bool,
        ) -> None: ...
        def _init_protocol_live_state(self) -> None: ...
        @property
        def bus_exclusive_active(self) -> bool: ...
        def has_live_can_source(self) -> bool: ...
        def is_primary_protocol_connecting(self) -> bool: ...
        def has_primary_protocol_session(self) -> bool: ...
        def connection_mode(self) -> ConnectionMode: ...
        def effective_record_trc(self) -> bool: ...
        def protocol_session_meta(self, session_id: str) -> ProtocolSessionMeta | None: ...
        def primary_protocol_meta(self) -> ProtocolSessionMeta | None: ...
        def primary_protocol_session(self) -> ProtocolSession | None: ...
        def protocol_session_id_for(self, session: ProtocolSession | None) -> str | None: ...
        def live_polling_targets(self) -> tuple[DiagnosticTargetSpec, ...]: ...
        def is_protocol_session_borrowed(self, session_id: str | None) -> bool: ...
        def protocol_stale_threshold_s(self) -> float: ...
        def protocol_gap_threshold_s(self) -> float: ...
        def _stop_primary_protocol_session(self) -> bool: ...
        def _handle_protocol_live_envelope(self, envelope: Envelope) -> bool: ...
        def _register_protocol_channel_defs(
            self,
            channels: tuple[ProtocolParameter, ...] | list[ProtocolParameter],
            *,
            session_id: str | None = None,
        ) -> bool: ...
        def stop_source(
            self,
            *,
            on_stop_recording: Callable[[], None] | None = None,
            on_clear_player: Callable[[], None] | None = None,
        ) -> None: ...
        def stop_recording(self) -> None: ...
        def stop_all_protocol_sessions(self) -> None: ...
        def register_external_bus_hooks(
            self,
            owner_key: object,
            *,
            conflict_reason: Callable[[str, str], str | None],
            active_labels: Callable[[], Sequence[str]],
            close_and_wait: Callable[[float], bool],
        ) -> None: ...
        def unregister_external_bus_hooks(self, owner_key: object) -> None: ...
        def external_bus_conflict_reason(self, provider_id: str, channel: str) -> str | None: ...
        def active_external_bus_labels(self) -> list[str]: ...
        def close_external_bus_sessions(self, *, wait_timeout_s: float = 0.0) -> bool: ...
        def _check_external_bus_conflict_for_start(
            self,
            provider_id: str,
            channel: str,
            *,
            notice_kind: NoticeKind,
        ) -> bool: ...
        def detach_external_sensor(self, sensor_id: str) -> bool: ...
        def detach_protocol_session(self, session_id: str) -> bool: ...
        def _detach_protocol_session_internal(self, session_id: str) -> bool: ...
        def _rebuild_protocol_channel_defs(self, *, sync_offline_units: bool = True) -> None: ...
        def _rebuild_external_runtime(self) -> None: ...
        def _init_logger_xml_state(self) -> None: ...
        def _autoload_configured_logger_xml(self) -> None: ...
        def _refresh_logger_xml_units(self) -> None: ...
        def _sync_offline_logger_xml_units_if_needed(self) -> bool: ...
        def _reconcile_ready_session_logger_def(
            self,
            session: ProtocolSession,
            channel_defs: tuple[ProtocolParameter, ...],
            *,
            uses_controller_logger_def: bool = True,
        ) -> tuple[ProtocolParameter, ...]: ...
        def _has_active_initialized_protocol_session(self) -> bool: ...
        def _clear_stale_protocol_channels(
            self,
            removed_keys: set[str],
            removed_lps: set[str],
            *,
            exclude_tap_id: str | None = None,
            allow_full_clear: bool = True,
        ) -> None: ...
        def clear_logger_xml(self) -> bool: ...
        def _dispatch_can_rx(self, frame: FrameRecord, *, from_capture: bool) -> None: ...
        def _dispatch_pump_can_rx(self, frame: FrameRecord) -> None: ...
        def emit_bus_lifecycle(self, event: str) -> None: ...
        def ingest_external_sample(
            self,
            sample: ExternalSensorSample,
            *,
            channels: tuple[ExternalChannelDef, ...] = (),
            sensor_id: str | None = None,
            now: float | None = None,
        ) -> bool: ...
        def ingest_protocol_sample(  # noqa: PLR0913
            self,
            sample: ProtocolSample,
            *,
            channels: tuple[ProtocolParameter, ...] = (),
            session_id: str | None = None,
            now: float | None = None,
            record: bool = True,
            emit_snapshot: bool = True,
        ) -> bool: ...
        def _submit_mlg_row(self, row: MlgRow | MlgMarker, *, blocking: bool = False) -> bool: ...
        def _clear_active_recording_state(self) -> None: ...
        def _stash_async_recording_markers(self, recording_id: int, marker_count: int) -> None: ...
        def _finish_async_recording_analytics(
            self,
            recording_id: int,
            *,
            outcome: str,
            reason: str = "",
        ) -> None: ...
        def _fail_pending_recording_analytics(self, reason: str) -> None: ...
        def _release_recording_event_ownership(self) -> None: ...
        def record_snapshot(
            self,
            item: FrameRecord | SnapshotRecord | None,
            now: float,
        ) -> None: ...
        def _record_live_sample(self, now: float) -> None: ...
        def _current_numeric_values(self) -> dict[str, float]: ...
        def _notify_snapshot_listeners(
            self,
            values: dict[str, float],
            timestamp: float,
            *,
            is_seek: bool = False,
        ) -> None: ...
        def _display_unit_conversion(self, key: str) -> dashboard_units.UnitConversion | None: ...
        def events_signature(self) -> tuple[object, ...]: ...
        def metric_value(
            self,
            key: str,
            now: float | None = None,
            *,
            convert_units: bool = True,
        ) -> object: ...
        def open_replay(self, timeline: Timeline) -> None: ...
        def replay_seek(self, target: float, *, keep_recording: bool = False) -> None: ...
        def start_seek(
            self,
            target: float,
            *,
            keep_recording: bool = False,
            now: float | None = None,
        ) -> SeekToken | None: ...
        def _step_pending_seek(
            self,
            *,
            max_items: int,
            start_ns: int,
            max_ns: int,
            host_now: float,
        ) -> tuple[int, bool, bool]: ...
        def _advance_replay_budgeted(
            self,
            now: float,
            *,
            max_items: int,
            start_ns: int,
            max_ns: int,
        ) -> tuple[bool, int, bool]: ...
        @staticmethod
        def _budget_exhausted(start_ns: int, max_ns: int) -> bool: ...
        def _emit_notice(  # noqa: PLR0913
            self,
            *,
            origin_sequence: int | None = None,
            origin: Origin | None = None,
            retired: bool = False,
            kind: NoticeKind,
            severity: NoticeSeverity,
            detail: str,
            retained: Path | None = None,
        ) -> Notice: ...
        def drain_notices(self) -> tuple[Notice, ...]: ...
        def _sync_drop_stats(self) -> None: ...
        @property
        def close_ready(self) -> bool: ...
        def _plugin_channel_descriptions(self) -> dict[str, str]: ...
        def _plugin_channel_aliases(self) -> dict[str, str]: ...
        def _bind_plugin_settings_store(self) -> None: ...
        def _normalize_hero(self, keys: Sequence[str]) -> tuple[str, ...]: ...
        def _has_settings(self, data: Mapping[str, object]) -> bool: ...
