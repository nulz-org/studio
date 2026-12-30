"""Inbox pumping, worker event dispatch, notices, and immutable ViewSnapshot projection."""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from nulz import analytics as dashboard_analytics
from nulz._controller_host import _ControllerHost
from nulz.controller_types import (
    HERO_HISTORY_LIMIT,
    HealthCounters,
    PumpBudget,
    PumpResult,
    RunSummary,
    StatusBadge,
    ViewSnapshot,
    schema_status,
)
from nulz.inbox import (
    DEFAULT_DRAIN_LIMIT,
    DEFAULT_POP_BATCH_SIZE,
    Envelope,
    Notice,
    NoticeKind,
    NoticeSeverity,
    Origin,
    WorkerExited,
    WriterFailed,
    WriterReady,
    WriterSaved,
)
from nulz.model import FrameClock, FrameRecord, SnapshotRecord
from nulz.replay import MAX_ITEMS_PER_STEP, ReplayLoaded, ReplayProgress
from nulz.sources import ControlStatus, EcuIdentity, SourceStatus
from nulz.transport import ExternalSensorSample

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from nulz.replay import Timeline


@dataclass(frozen=True, slots=True)
class _PumpCallbacks:
    stop_recording: Callable[[], None]
    open_replay: Callable[[Timeline], None]
    record_snapshot: Callable[[FrameRecord | SnapshotRecord | None, float], None]


class _ControllerPumpMixin(_ControllerHost):
    """Bounded inbox event pumping, worker completion handling, notices, and ViewSnapshot."""

    def drain_notices(self) -> tuple[Notice, ...]:
        if not self._notices:
            return ()
        notices = tuple(self._notices)
        self._notices.clear()
        return notices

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
            severity: NoticeSeverity = "error" if event.state == "error" else "info"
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
        elif isinstance(event, WorkerExited) and event.detail is not None and event.detail:
            self._emit_notice(
                origin_sequence=envelope.sequence,
                origin=envelope.origin,
                retired=True,
                kind="source",
                severity="info",
                detail=event.detail,
            )

    def _protocol_stale_badge(self, age: float) -> StatusBadge:
        if self.is_protocol_session_borrowed(self._primary_protocol_session_id):
            return StatusBadge("LIVE", "green")
        if age > self.protocol_stale_threshold_s():
            return StatusBadge(f"STALE {age:.1f}s", "red")
        return StatusBadge("LIVE", "green")

    def _compute_status_badge(self, age: float | None) -> StatusBadge:
        if self.source_state == "error":
            badge = StatusBadge("ERROR", "red")
        elif self.source_state != "connected":
            badge = StatusBadge(self.source_state.upper(), "muted")
        elif self.player is not None and not self.player.playing:
            badge = StatusBadge("PAUSED", "amber")
        elif age is None:
            badge = StatusBadge("WAITING FOR DATA", "amber")
        elif self.has_primary_protocol_session():
            badge = self._protocol_stale_badge(age)
        elif age > 0.5:
            badge = StatusBadge(f"STALE {age:.1f}s", "red")
        elif self.player is not None and getattr(self.player.timeline, "kind", "") == "CSV":
            badge = StatusBadge("CSV REPLAY", "green")
        elif self.demo_source:
            badge = StatusBadge("DEMO", "green")
        else:
            badge = StatusBadge("LIVE", "green")
        return badge

    def snapshot(self, now: float | None = None) -> ViewSnapshot:
        """Build an immutable view snapshot and advance paint-tick state."""
        current = self.clock.monotonic() if now is None else now
        raw_text: str | None = None
        if self.bus_recording.writer is not None:
            if current - self._last_raw_status_at >= 0.25 or self.raw_record_status in {
                "TRC: idle",
                "TRC: off",
            }:
                self.raw_record_status = self.bus_recording.status()
                self._last_raw_status_at = current
            raw_text = self.raw_record_status

        stats = self.model.stats(current)
        status = self._compute_status_badge(stats.last_snapshot_age)

        new_group = stats.completed_groups != self.last_ui_group
        self.last_ui_group = stats.completed_groups
        hero_series: list[tuple[str, tuple[float, ...]]] = []
        for key in self.settings.hero:
            history = self.hero_history.get(key)
            if history is None:
                history = deque(maxlen=HERO_HISTORY_LIMIT)
                self.hero_history[key] = history
            if new_group:
                value = self.metric_value(key, now=current)
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                ):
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
                f"Samples: {stats.snapshot_hz:5.1f} Hz | Frames: {stats.telemetry_frame_hz:6.1f} Hz"
            ),
            loss_text=f"Errors: {stats.error_frames} | Source drops: {self.source_drops}",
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

    def _clear_active_recording_state(self) -> None:
        self.recorder = None
        self.recording_clock = None
        self._active_recording_id = None
        self._deferred_mlg_row = None
        self._notify_record_state()

    def _stash_async_recording_markers(self, recording_id: int, marker_count: int) -> None:
        if recording_id in self._pending_recording_analytics:
            self._pending_recording_analytics[recording_id] = marker_count

    def _finish_async_recording_analytics(
        self,
        recording_id: int,
        *,
        outcome: str,
        reason: str = "",
    ) -> None:
        if recording_id not in self._pending_recording_analytics:
            return
        stored = self._pending_recording_analytics.pop(recording_id)
        markers = len(self._live_manual_markers) if stored is None else stored
        dashboard_analytics.track_recording_stopped(
            marker_count=markers, outcome=outcome, reason=reason
        )

    def _fail_pending_recording_analytics(self, reason: str) -> None:
        for recording_id in list(self._pending_recording_analytics):
            self._finish_async_recording_analytics(recording_id, outcome="failed", reason=reason)

    def _handle_mlg_saved(self, envelope: Envelope, event: WriterSaved, *, active: bool) -> None:
        origin = envelope.origin
        self._pending_resources.discard(origin)
        if active:
            self._clear_active_recording_state()
        self._finish_async_recording_analytics(origin.instance_id, outcome="ok")
        if event.records and event.output is not None:
            status = f"MLG: saved {event.output.name}, {event.records} snapshots"
            self.log.info("recording saved: %s, %d snapshots", event.output, event.records)
        else:
            if active or (self.recorder is None and origin.instance_id == self._next_recording_id):
                self._release_recording_event_ownership()
            detail = "existing file unchanged" if event.output_existed else "file not created"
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

    def _handle_mlg_failed(self, envelope: Envelope, event: WriterFailed, *, active: bool) -> None:
        origin = envelope.origin
        if event.terminal:
            self._pending_resources.discard(origin)
        if active:
            self.bus_recording.stop()
            self._clear_active_recording_state()
        if event.terminal:
            self._finish_async_recording_analytics(
                origin.instance_id,
                outcome="failed",
                reason=f"writer_{event.stage}",
            )
        if event.retained is None:
            if active or (self.recorder is None and origin.instance_id == self._next_recording_id):
                self._release_recording_event_ownership()
            status = f"MLG error: {event.detail}"
            self.log.error("recording failed without retained data: %s", event.detail)
        else:
            status = f"MLG incomplete: {event.retained}"
            self.log.error("incomplete recording retained at %s: %s", event.retained, event.detail)
        if event.close_error is not None:
            self.log.error("recording stream close failed: %s", event.close_error)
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

    def _handle_mlg_worker_event(self, envelope: Envelope) -> None:
        event = envelope.event
        active = envelope.origin.instance_id == self._active_recording_id
        if isinstance(event, WriterReady):
            return
        if isinstance(event, WriterSaved):
            self._handle_mlg_saved(envelope, event, active=active)
        elif isinstance(event, WriterFailed):
            self._handle_mlg_failed(envelope, event, active=active)

    def _handle_trc_worker_event(self, envelope: Envelope) -> None:
        origin = envelope.origin
        event = envelope.event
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

    def _handle_excerpt_worker_event(self, envelope: Envelope) -> None:
        origin = envelope.origin
        event = envelope.event
        if isinstance(event, WriterSaved):
            self._pending_resources.discard(origin)
            name = event.output.name if event.output is not None else ""
            self._set_replay_note(f"saved {name}")
            self.log.info("loop saved to %s, %d records", event.output, event.records)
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

    def _handle_worker_event(self, envelope: Envelope) -> None:
        resource = envelope.origin.resource
        if resource == "mlg":
            self._handle_mlg_worker_event(envelope)
        elif resource == "trc":
            self._handle_trc_worker_event(envelope)
        elif resource == "excerpt":
            self._handle_excerpt_worker_event(envelope)
        elif resource == "settings":
            event = envelope.event
            if isinstance(event, WriterFailed):
                self._emit_notice(
                    origin_sequence=envelope.sequence,
                    origin=envelope.origin,
                    retired=False,
                    kind="settings",
                    severity="warning",
                    detail=event.detail,
                )
                if self._on_settings_error is not None:
                    self._on_settings_error(event.output, event.detail)
            elif isinstance(event, WorkerExited):
                self._pending_resources.discard(envelope.origin)

    def _pump_external_envelope(self, envelope: Envelope) -> bool:
        sid = self._external_sensor_by_origin.get(envelope.origin)
        if sid is None:
            return False
        if isinstance(envelope.event, WorkerExited):
            self.detach_external_sensor(sid)
            return False
        if isinstance(envelope.event, ExternalSensorSample):
            entry = self._external_sensors.get(sid)
            extra_defs = entry[0].channel_defs() if entry is not None else ()
            return self.ingest_external_sample(
                envelope.event,
                channels=extra_defs,
                sensor_id=sid,
                now=envelope.accepted_at,
            )
        return False

    def _pump_protocol_envelope(self, envelope: Envelope) -> bool:
        return self._handle_protocol_live_envelope(envelope)

    def _feed_frame_to_external_sensors(self, event: FrameRecord, frame_now: float) -> bool:
        updated = False
        for sid, (conn, _ev, _th, _p, _orig) in tuple(self._external_sensors.items()):
            try:
                ext_samples = conn.feed_can_frame(event, now=frame_now)
            except Exception as exc:  # noqa: BLE001
                self.log.warning("external sensor %s CAN tap error: %s", sid, exc)
                continue
            for ext_sample in ext_samples:
                if self.ingest_external_sample(
                    ext_sample,
                    channels=conn.channel_defs(),
                    sensor_id=sid,
                    now=frame_now,
                ):
                    updated = True
        return updated

    def _pump_frame_event(
        self,
        event: FrameRecord,
        frame_now: float,
        record_snapshot_fn: Callable[[FrameRecord | SnapshotRecord | None, float], None],
    ) -> bool:
        new_snapshot = False
        due = self._can_coalescer.before_frame(event, frame_now)
        if due is not None:
            self._emit_coalesced_can_snapshot(due, record_snapshot_fn)
            new_snapshot = True
        if self._external_sensors and self._feed_frame_to_external_sensors(event, frame_now):
            new_snapshot = True
        tap_updated = (
            self._feed_frame_to_protocol_taps(event, frame_now)
            if self._can_protocol_taps
            else False
        )
        self._dispatch_can_rx(event, from_capture=False)
        self._dispatch_pump_can_rx(event)
        decoded_updated = self.model.ingest_frame(event, now=frame_now, record_snapshot=False)
        if decoded_updated or tap_updated:
            self._can_coalescer.record_frame(event, frame_now, decoded=bool(decoded_updated))
        return new_snapshot

    def _pump_source_status(
        self,
        event: SourceStatus,
        current: float,
        stop_recording_fn: Callable[[], None],
    ) -> None:
        self.set_source_status(event.state, event.detail)
        if event.state == "connected":
            if self._disconnect_emitted_gen == self.generation:
                self._disconnect_emitted_gen = -1
            if not self.demo_source:
                self.set_primary_source("can_decoder", "", persist=True)
            open_at = event.at if event.at is not None else current
            self.model.clock = FrameClock(open_at)
            dashboard_analytics.track(
                "source_connected",
                {
                    "transport": "demo" if self.demo_source else self.transport_provider,
                    "protocol": "demo" if self.demo_source else self.transport_interface,
                    "listen_only": bool(self.pcan_listen_only),
                    "channel_count": len(self.catalog) if self.catalog is not None else 0,
                },
            )
        if event.state == "error" and event.detail:
            dashboard_analytics.track(
                "source_connect_failed",
                {
                    "transport": "demo" if self.demo_source else self.transport_provider,
                    "protocol": "demo" if self.demo_source else self.transport_interface,
                    "error_kind": "source_error",
                },
            )
            self._emit_notice(
                kind="source",
                severity="error",
                detail=event.detail,
            )
        if event.state in {"stopped", "error"}:
            self.replay_loading = None
            stop_recording_fn()
            if not self.demo_source and self._disconnect_emitted_gen != self.generation:
                self._disconnect_emitted_gen = self.generation
                self.emit_bus_lifecycle("disconnected")

    def _pump_source_control_event(
        self,
        envelope: Envelope,
        current: float,
        callbacks: _PumpCallbacks,
    ) -> bool:
        event = envelope.event
        handled = True
        if isinstance(event, WorkerExited):
            self._pending_resources.discard(envelope.origin)
            if not self.demo_source and self._disconnect_emitted_gen != self.generation:
                self._disconnect_emitted_gen = self.generation
                self.emit_bus_lifecycle("disconnected")
        elif isinstance(event, SourceStatus):
            self._pump_source_status(event, current, callbacks.stop_recording)
        elif isinstance(event, EcuIdentity):
            pass
        elif isinstance(event, ControlStatus):
            sent = event.state == "sent"
            if sent and event.command in {"live_tuning", "dynamic_watch", "plugin_can"}:
                self.log.debug("control %s: %s", event.command, event.detail)
            else:
                prefix = "Control" if sent else "Control error"
                self.set_control_status(f"{prefix}: {event.detail}")
                (self.log.info if sent else self.log.error)(
                    "control %s: %s", event.command, event.detail
                )
        elif isinstance(event, ReplayProgress):
            self.replay_loading = event
            if self._on_replay_bar is not None:
                self._on_replay_bar()
        elif isinstance(event, ReplayLoaded):
            self.replay_loading = None
            callbacks.open_replay(cast("Timeline", event.timeline))
        else:
            handled = False
        return handled

    def _pump_source_envelope(
        self,
        envelope: Envelope,
        current: float,
        callbacks: _PumpCallbacks,
    ) -> bool:
        if envelope.origin.generation != self.generation:
            if isinstance(envelope.event, WorkerExited):
                self._pending_resources.discard(envelope.origin)
                self._handle_retired_source_event(envelope)
            elif isinstance(envelope.event, (FrameRecord, SnapshotRecord)):
                self.stale_discards += 1
            else:
                self._handle_retired_source_event(envelope)
            return False

        event = envelope.event
        if isinstance(event, FrameRecord):
            rx = event.received_monotonic
            frame_now = envelope.accepted_at if rx is None else rx
            return self._pump_frame_event(event, frame_now, callbacks.record_snapshot)
        if self._pump_source_control_event(envelope, current, callbacks):
            return False
        if isinstance(event, SnapshotRecord):
            rx = event.received_monotonic
            snap_now = envelope.accepted_at if rx is None else rx
            flushed = self._flush_due_can_snapshot(snap_now, callbacks.record_snapshot)
            if self.model.ingest_snapshot(event, now=snap_now):
                self._record_live_sample(snap_now)
                callbacks.record_snapshot(event, snap_now)
                return True
            return flushed
        return False

    def _has_deferred_mlg_row(self) -> bool:
        return self._deferred_mlg_row is not None

    def _dispatch_envelope(
        self,
        envelope: Envelope,
        current: float,
        callbacks: _PumpCallbacks,
    ) -> bool:
        res = envelope.origin.resource
        if res == "external":
            flushed = self._flush_due_can_snapshot(envelope.accepted_at, callbacks.record_snapshot)
            return self._pump_external_envelope(envelope) or flushed
        if res == "protocol":
            flushed = self._flush_due_can_snapshot(envelope.accepted_at, callbacks.record_snapshot)
            return self._pump_protocol_envelope(envelope) or flushed
        if res != "source":
            self._handle_worker_event(envelope)
            return False
        return self._pump_source_envelope(envelope, current, callbacks)

    def _dispatch_envelope_batch(
        self,
        envelopes: tuple[Envelope, ...],
        start_ns: int,
        effective: PumpBudget,
        current: float,
        callbacks: _PumpCallbacks,
    ) -> tuple[bool, int, bool]:
        new_snapshot = False
        count = 0
        for idx, envelope in enumerate(envelopes):
            if idx > 0 and self._budget_exhausted(start_ns, effective.max_ns):
                self.inbox.requeue_front(envelopes[idx:])
                return new_snapshot, count, True
            count += 1
            try:
                new_snapshot = self._dispatch_envelope(envelope, current, callbacks) or new_snapshot
            except BaseException:
                self.inbox.requeue_front(envelopes[idx + 1 :])
                raise
            self._last_watermark = envelope.accepted_at
            if self._has_deferred_mlg_row():
                self.inbox.requeue_front(envelopes[idx + 1 :])
                return new_snapshot, count, True
        return new_snapshot, count, False

    def _drain_inbox_slice(
        self,
        effective: PumpBudget,
        start_ns: int,
        current: float,
        callbacks: _PumpCallbacks,
    ) -> tuple[bool, int, bool]:
        new_snapshot = False
        processed = 0
        inbox_more = False
        while processed < effective.max_events:
            if processed > 0 and self._budget_exhausted(start_ns, effective.max_ns):
                inbox_more = True
                break
            pulled = self.inbox.try_pop_batch(
                min(DEFAULT_POP_BATCH_SIZE, effective.max_events - processed)
            )
            if pulled.kind != "item":
                if pulled.kind == "busy":
                    inbox_more = True
                else:
                    self._last_watermark = pulled.observed_at
                break
            snap, count, stopped = self._dispatch_envelope_batch(
                pulled.envelopes, start_ns, effective, current, callbacks
            )
            new_snapshot = snap or new_snapshot
            processed += count
            if stopped:
                inbox_more = True
                break
        else:
            inbox_more = effective.max_events > 0
        if not inbox_more and self._flush_due_can_snapshot(current, callbacks.record_snapshot):
            new_snapshot = True
        return new_snapshot, processed, inbox_more

    def pump_step(  # noqa: PLR0913
        self,
        budget: PumpBudget | None = None,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_open_replay: Callable[[Timeline], None] | None = None,
        on_record_snapshot: Callable[[FrameRecord | SnapshotRecord | None, float], None]
        | None = None,
        on_advance_replay: Callable[[float], bool] | None = None,
        now: float | None = None,
        consume_notices: bool = True,
    ) -> PumpResult:
        """Process one bounded slice of inbox events and replay work."""
        effective = PumpBudget() if budget is None else budget
        start_ns = time.perf_counter_ns()
        current = self.clock.monotonic() if now is None else now
        callbacks = _PumpCallbacks(
            stop_recording=self.stop_recording if on_stop_recording is None else on_stop_recording,
            open_replay=self.open_replay if on_open_replay is None else on_open_replay,
            record_snapshot=(
                self.record_snapshot if on_record_snapshot is None else on_record_snapshot
            ),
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

        new_snapshot, processed, inbox_more = self._drain_inbox_slice(
            effective, start_ns, current, callbacks
        )

        self._sync_drop_stats()
        if hasattr(self, "watch_manager"):
            self.watch_manager.drain_pending_model_purge()
            if self.watch_manager.revision != getattr(self, "_last_watch_runtime_rev", -1):
                self.sync_workspace_runtime()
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
        elif self.player is not None and not self._has_deferred_mlg_row():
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
                or self._has_deferred_mlg_row()
                or self._pending_seek is not None
            ),
            close_ready=self.close_ready,
            consumed_events=processed,
            consumed_replay_items=consumed_replay,
        )
        self.last_pump_result = result
        return result

    def pump(  # noqa: PLR0913
        self,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_open_replay: Callable[[Timeline], None] | None = None,
        on_record_snapshot: Callable[[FrameRecord | SnapshotRecord | None, float], None]
        | None = None,
        on_advance_replay: Callable[[float], bool] | None = None,
        now: float | None = None,
        max_events: int = DEFAULT_DRAIN_LIMIT,
    ) -> bool:
        result = self.pump_step(
            PumpBudget(max_events=max_events, max_replay_items=MAX_ITEMS_PER_STEP, max_ns=0),
            on_stop_recording=on_stop_recording,
            on_open_replay=on_open_replay,
            on_record_snapshot=on_record_snapshot,
            on_advance_replay=on_advance_replay,
            now=now,
            consume_notices=False,
        )
        return result.new_snapshot
