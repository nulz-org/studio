"""MLG/TRC recording, manual markers, snapshot listeners, and time-series window mixin."""

from __future__ import annotations

import math
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import analytics as dashboard_analytics
from nulz import csv_log as dashboard_csv
from nulz import events as dashboard_events
from nulz import units as dashboard_units
from nulz._controller_host import _ControllerHost
from nulz.events import ChannelStats, EventRecord, SeriesWindow, SparklineData
from nulz.inbox import Origin, WriterFailed, WriterSaved
from nulz.model import FrameClock, FrameRecord, SnapshotRecord
from nulz.recording import TelemetryMlgRecorder, capture_row_values
from nulz.runtime import AsyncMlgWriter, MlgMarker, MlgRow

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.controller_types import RecordingPreflight
    from nulz.raw_log import RawLogWriter


class _ControllerRecordingMixin(_ControllerHost):
    """Recording lifecycle, manual markers, and history query methods for DashboardController."""

    def preflight_recording(self, output: Path, *, interactive: bool) -> RecordingPreflight:
        """Check destination conflicts before opening a recording."""
        target = Path(output)
        record_trc = self.effective_record_trc()
        raw_output = target.with_suffix(".trc")
        if record_trc and (raw_output == target or raw_output.exists()):
            self._set_record_status(f"Recording error: raw destination unavailable: {raw_output}")
            return "error"
        if target.exists():
            if not interactive:
                self._set_record_status(f"MLG error: {target.name} already exists")
                return "error"
            return "confirm_overwrite"
        return "ready"

    def _reset_recording_markers(self, mlg_path: Path, trc_path: Path | None) -> None:
        self._live_mlg_path = mlg_path
        self._live_trc_path = trc_path
        self._live_event_detector.reset()
        self._live_events_owned_by_recording = True
        self.live_events = []
        self._live_manual_markers = []
        self._live_markers_revision += 1
        self._live_marker_renames = {}

    def _release_recording_event_ownership(self) -> None:
        self._live_events_owned_by_recording = False
        self.live_events.clear()
        self._live_event_detector.reset()

    def start_csv_recording(
        self,
        output: Path,
        *,
        delimiter: str = ",",
        unit_system: str | None = None,
        channels: tuple[str, ...] | list[str] | None = None,
        force: bool = False,
    ) -> bool:
        """Start streaming live telemetry into a CSV log file."""
        if self.recorder is not None:
            return False
        target = Path(output)
        eff_units = self.settings.unit_system if unit_system is None else str(unit_system)
        base_cat = self.base_catalog()
        eff_channels = self._csv_recording_channels(base_cat) if channels is None else channels
        try:
            recorder = dashboard_csv.CsvLogRecorder(
                target,
                catalog=base_cat,
                channels=eff_channels,
                delimiter=delimiter,
                unit_system=eff_units,
                channel_units=self.settings.channel_units,
                force=force,
            )
        except (OSError, ValueError) as error:
            self._set_record_status(f"CSV error: {error}")
            return False
        self._next_recording_id += 1
        recording_id = self._next_recording_id
        started_mono = self.bus_recording.monotonic_now(self.clock)
        self.recorder = recorder
        self._active_recording_id = recording_id
        self._active_recording_start_epoch = self.clock.wall_time()
        self._last_recording_elapsed = 0.0
        self._deferred_mlg_row = None
        self._can_coalescer.reset_cadence_anchor()
        self._reset_recording_markers(target, None)
        self.recording_clock = FrameClock(started_mono)
        self._set_raw_record_status("TRC: off")
        self._notify_record_state()
        self._set_record_status(f"CSV: recording {target.name}")
        dashboard_analytics.track("recording_started", {"format": "csv", "paired_trc": False})
        self.log.info("recording CSV to %s", target)
        return True

    def _start_trc_capture(
        self,
        recording_id: int,
        raw_output: Path,
        start_epoch: float,
        started_mono: float,
    ) -> None:
        trc_origin = Origin("trc", recording_id, self.generation)
        trc_port = self.inbox.producer(trc_origin)
        self._pending_resources.add(trc_origin)

        def _on_trc_complete(writer: RawLogWriter) -> None:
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

    def start_recording(self, output: Path, *, force: bool = False) -> bool:
        if self.recorder is not None:
            return False
        if self.is_primary_protocol_connecting():
            self._set_record_status("Waiting for ECU connection before recording")
            return False
        target = Path(output)
        if target.suffix.lower() in (".csv", ".tsv"):
            delim = "\t" if target.suffix.lower() == ".tsv" else ","
            return self.start_csv_recording(target, delimiter=delim, force=force)
        record_trc = self.effective_record_trc()
        raw_output = target.with_suffix(".trc")
        if record_trc and (raw_output == target or raw_output.exists()):
            self._set_record_status(f"Recording error: raw destination unavailable: {raw_output}")
            return False
        self._next_recording_id += 1
        recording_id = self._next_recording_id
        start_epoch = self.clock.wall_time()
        started_mono = self.bus_recording.monotonic_now(self.clock)
        ext_channels, proto_channels, bindings = self._recording_bindings()
        self._mlg_bindings = bindings

        mlg_origin = Origin("mlg", recording_id, self.generation)
        mlg_port = self.inbox.producer(mlg_origin)
        self._pending_resources.add(mlg_origin)
        self.recorder = AsyncMlgWriter(
            recording_id=recording_id,
            output=target,
            start_epoch=start_epoch,
            force=force,
            bindings=bindings,
            port=mlg_port,
            external_channels=ext_channels,
            protocol_channels=proto_channels,
            recorder_factory=self.recorder_factory,
        )
        self._active_recording_id = recording_id
        self._active_recording_start_epoch = start_epoch
        self._last_recording_elapsed = 0.0
        self._deferred_mlg_row = None
        self._can_coalescer.reset_cadence_anchor()
        self._reset_recording_markers(target, raw_output if record_trc else None)

        if record_trc:
            self._start_trc_capture(recording_id, raw_output, start_epoch, started_mono)
        else:
            self.recording_clock = FrameClock(started_mono)
            self._set_raw_record_status("TRC: off")
        self._notify_record_state()
        self._set_record_status(f"MLG: recording {target.name}")
        self._pending_recording_analytics[recording_id] = None
        dashboard_analytics.track("recording_started", {"format": "mlg", "paired_trc": record_trc})
        self.log.info("recording to %s", target)
        return True

    def stop_recording(self) -> None:
        if self._deferred_mlg_row is not None:
            self._submit_mlg_row(self._deferred_mlg_row, blocking=True)
        if self.recorder is not None:
            self._flush_pending_can_snapshot_for_stop()
        self.bus_recording.stop()
        if self.recorder is None:
            return
        recorder = self.recorder
        marker_count = len(self._live_manual_markers)
        tail = (self._deferred_mlg_row,) if self._deferred_mlg_row is not None else ()
        self._clear_active_recording_state()
        if isinstance(recorder, AsyncMlgWriter):
            self._stash_async_recording_markers(recorder.recording_id, marker_count)
            recorder.finish_with_items(tail)
            return
        try:
            summary = recorder.close()
        except (OSError, ValueError) as error:
            self.recording_failed(recorder, error)
            dashboard_analytics.track_recording_stopped(
                marker_count=marker_count, outcome="failed", reason="close_error"
            )
            return
        if isinstance(summary, dashboard_csv.CsvRecordingSummary):
            self._finalize_csv_summary(summary)
        elif summary.event_records:
            self._set_record_status(
                f"MLG: saved {summary.output.name}, {summary.event_records} snapshots"
            )
            self.log.info(
                "recording saved: %s, %d snapshots", summary.output, summary.event_records
            )
        else:
            self._release_recording_event_ownership()
            detail = "existing file unchanged" if summary.output_existed else "file not created"
            self._set_record_status(f"MLG: no complete snapshots, {detail}")
        dashboard_analytics.track_recording_stopped(marker_count=marker_count, outcome="ok")

    def _finalize_csv_summary(self, summary: dashboard_csv.CsvRecordingSummary) -> None:
        if summary.records:
            if self._live_manual_markers and self._live_mlg_path is not None:
                try:
                    dashboard_events.save_sidecar(
                        self._live_mlg_path,
                        self._live_manual_markers,
                        self._live_marker_renames,
                    )
                except OSError:
                    self.log.exception("failed to save CSV event sidecar")
            self._set_record_status(f"CSV: saved {summary.output.name}, {summary.records} rows")
            self.log.info("CSV recording saved: %s, %d rows", summary.output, summary.records)
        else:
            self._release_recording_event_ownership()
            self._set_record_status(f"CSV: no rows captured, {summary.output.name} not written")
            self.log.info("CSV recording discarded (0 rows): %s", summary.output)

    def recording_failed(
        self,
        recorder: TelemetryMlgRecorder | dashboard_csv.CsvLogRecorder,
        error: Exception,
    ) -> None:
        retained = recorder.abort()
        if retained is None:
            self._release_recording_event_ownership()
            self._set_record_status(f"MLG error: {error}")
            self.log.error("recording failed without retained data: %s", error)
        else:
            self._set_record_status(f"MLG incomplete: {retained}")
            self.log.error("incomplete recording retained at %s: %s", retained, error)
        if recorder.close_error is not None:
            self.log.error("recording stream close failed: %s", recorder.close_error)

    def _submit_mlg_row(self, row: MlgRow | MlgMarker, *, blocking: bool = False) -> bool:
        if blocking:
            self._deferred_mlg_row = None
        recorder = self.recorder
        if not isinstance(recorder, AsyncMlgWriter) or recorder.recording_id != row.recording_id:
            return True
        outcome = recorder.put_blocking(row) if blocking else recorder.try_put(row)
        if outcome == "accepted":
            return True
        if outcome == "busy":
            self._deferred_mlg_row = row
            return False
        if outcome == "full":
            recorder.request_abort("MLG backlog exhausted; capture is incomplete")
        self._stash_async_recording_markers(recorder.recording_id, len(self._live_manual_markers))
        self.bus_recording.stop()
        if not self.live_events:
            self._release_recording_event_ownership()
        self._clear_active_recording_state()
        return True

    @staticmethod
    def _resolve_snapshot_elapsed(clock: object, now: float) -> float | None:
        if isinstance(clock, FrameClock):
            if not math.isfinite(now) or now < clock.started:
                return None
            return float(now) - float(clock.started)
        elapsed_fn = getattr(clock, "elapsed", None)
        if callable(elapsed_fn):
            res = elapsed_fn(None, now)
            return float(res) if isinstance(res, (int, float)) else None
        started = getattr(clock, "started", None)
        if isinstance(started, (int, float)):
            if not math.isfinite(now) or now < started:
                return None
            return float(now) - float(started)
        return None

    def _resolve_recording_elapsed(
        self,
        item: FrameRecord | SnapshotRecord | None,
        now: float,
    ) -> float | None:
        clock = self.recording_clock
        if clock is None:
            return None
        if item is None or isinstance(item, SnapshotRecord):
            return self._resolve_snapshot_elapsed(clock, now)
        started = getattr(clock, "started", None)
        if isinstance(started, (int, float)) and item.recording_started == started:
            return item.recording_elapsed
        return clock.elapsed(item, now)

    def _abort_sync_recording(
        self,
        recorder: TelemetryMlgRecorder | dashboard_csv.CsvLogRecorder,
        error: Exception,
    ) -> None:
        marker_count = len(self._live_manual_markers)
        self.bus_recording.stop()
        self._clear_active_recording_state()
        self.recording_failed(recorder, error)
        dashboard_analytics.track_recording_stopped(
            marker_count=marker_count, outcome="failed", reason="write_error"
        )

    def record_snapshot(
        self,
        item: FrameRecord | SnapshotRecord | None,
        now: float,
    ) -> None:
        if self.recorder is None or self.recording_clock is None:
            return
        elapsed = self._resolve_recording_elapsed(item, now)
        if elapsed is None:
            return
        elapsed = max(self._last_recording_elapsed, float(elapsed))
        self._last_recording_elapsed = elapsed
        detected = self._live_event_detector.observe(elapsed, self.model)
        if detected:
            self.live_events.extend(detected)
            if len(self.live_events) > 2000:
                del self.live_events[:-2000]
        if isinstance(self.recorder, AsyncMlgWriter):
            values = capture_row_values(
                self.recorder.bindings,
                self._active_recording_start_epoch,
                self.model,
                elapsed,
            )
            row = MlgRow(recording_id=self.recorder.recording_id, elapsed=elapsed, values=values)
            self._submit_mlg_row(row)
            return
        try:
            self.recorder.append(self.model, elapsed)
        except (OSError, ValueError) as error:
            self._abort_sync_recording(self.recorder, error)

    def _write_sync_marker(
        self,
        recorder: TelemetryMlgRecorder | dashboard_csv.CsvLogRecorder,
        text: str,
        elapsed: float,
    ) -> bool:
        try:
            recorder.append_marker(text, elapsed)
        except (OSError, ValueError, dashboard_csv.LogFormatError) as error:
            self._abort_sync_recording(recorder, error)
            return False
        return True

    def mark_now(
        self,
        label: str | None = None,
        *,
        now: float | None = None,
    ) -> EventRecord | None:
        """Insert a manual recording marker into the active MLG stream."""
        if self.recorder is None or self.player is not None:
            return None
        current = self.bus_recording.monotonic_now(self.clock) if now is None else now
        if self.recording_clock is not None:
            elapsed = max(self._last_recording_elapsed, 0.0, current - self.recording_clock.started)
        else:
            elapsed = self._last_recording_elapsed
        self._last_recording_elapsed = elapsed
        manual_index = 1 + len(self._live_manual_markers)
        text = (str(label).strip() if label is not None else "") or f"Marker {manual_index}"
        is_csv_rec = isinstance(self.recorder, dashboard_csv.CsvLogRecorder)
        record = EventRecord(
            time=elapsed,
            kind="Manual",
            label=text,
            source="sidecar" if is_csv_rec else "mlg",
            original_label=text,
        )
        if isinstance(self.recorder, AsyncMlgWriter):
            marker = MlgMarker(
                recording_id=self.recorder.recording_id,
                elapsed=elapsed,
                message=text,
            )
            self._submit_mlg_row(marker)
        elif not self._write_sync_marker(self.recorder, text, elapsed):
            return None
        self._live_manual_markers.append(record)
        self._live_markers_revision += 1
        self.live_events.append(record)
        if (
            isinstance(self.recorder, dashboard_csv.CsvLogRecorder)
            and self._live_mlg_path is not None
            and self.recorder.records > 0
        ):
            try:
                dashboard_events.save_sidecar(
                    self._live_mlg_path,
                    self._live_manual_markers,
                    self._live_marker_renames,
                )
            except OSError:
                self.log.exception("failed to update CSV event sidecar")
        return record

    def events(self) -> tuple[EventRecord, ...]:
        """Return events for the active replay or the current/most-recent live capture."""
        if self.player is not None:
            return self.player.timeline.events
        return tuple(self.live_events)

    def events_signature(self) -> tuple[object, ...]:
        """Return a lightweight signature changing whenever ``events()`` changes."""
        if self.player is not None:
            tl = self.player.timeline
            return ("replay", id(tl), tl.events_revision)
        last = self.live_events[-1] if self.live_events else None
        return ("live", len(self.live_events), last, self._live_markers_revision)

    def add_replay_marker(
        self,
        time_s: float | None = None,
        label: str | None = None,
    ) -> EventRecord | None:
        """Add a manual sidecar marker on the active replay timeline."""
        if self.player is None:
            return None
        target_t = self.player.position if time_s is None else float(time_s)
        record = self.player.timeline.add_marker(target_t, label)
        if self._on_replay_controls is not None:
            self._on_replay_controls()
        return record

    def remove_replay_marker(
        self,
        *,
        time_s: float | None = None,
        label: str | None = None,
    ) -> EventRecord | None:
        """Remove a matching manual sidecar marker on the active replay timeline."""
        if self.player is None:
            return None
        removed = self.player.timeline.remove_marker(time_s=time_s, label=label)
        if removed is not None and self._on_replay_controls is not None:
            self._on_replay_controls()
        return removed

    def clear_replay_markers(self) -> int:
        """Remove all manual sidecar markers on the active replay timeline."""
        if self.player is None:
            return 0
        count = self.player.timeline.clear_sidecar_markers()
        if count and self._on_replay_controls is not None:
            self._on_replay_controls()
        return count

    def _persist_live_marker_rename(self) -> None:
        target_path = self._live_mlg_path or self._live_trc_path
        if target_path is None or not target_path.parent.exists():
            return
        is_empty_active_csv = (
            isinstance(self.recorder, dashboard_csv.CsvLogRecorder) and self.recorder.records == 0
        )
        sidecar_markers = tuple(m for m in self._live_manual_markers if m.source == "sidecar")
        if not is_empty_active_csv and (self.recorder is not None or target_path.exists()):
            try:
                dashboard_events.save_sidecar(
                    target_path,
                    sidecar_markers,
                    self._live_marker_renames,
                )
            except OSError as error:
                self.log.warning("failed to persist renamed marker sidecar: %s", error)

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
                is_sidecar = item.source == "sidecar"
                updated = EventRecord(
                    time=item.time,
                    kind="Manual",
                    label=cleaned,
                    source=item.source,
                    original_label=cleaned if is_sidecar else item.original_label,
                )
                self.live_events[idx] = updated
                break
        if updated is None:
            return None
        for idx, item in enumerate(self._live_manual_markers):
            if abs(item.time - event.time) <= 1e-6 and item.rename_key == event.rename_key:
                self._live_manual_markers[idx] = updated
                break
        self._live_markers_revision += 1
        if updated.source == "sidecar":
            self._live_marker_renames.pop(event.rename_key, None)
        else:
            self._live_marker_renames[event.rename_key] = cleaned
        self._persist_live_marker_rename()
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
        base = self.model.numeric_values()
        if self.virtual_engine is not None and self.virtual_engine.keys:
            cached = self._eval_numeric_cache
            if (
                cached is not None
                and cached[0] is self.model
                and cached[1] is base
                and cached[2] is self.virtual_engine
            ):
                return cached[3]
            evaluated = self.virtual_engine.evaluate_all(base.get)
            numeric = base | {
                vkey: val
                for vkey, val in evaluated.items()
                if val is not None and math.isfinite(val)
            }
            self._eval_numeric_cache = (self.model, base, self.virtual_engine, numeric)
            return numeric
        return base

    def _notify_snapshot_listeners(
        self,
        values: dict[str, float],
        timestamp: float,
        *,
        is_seek: bool = False,
    ) -> None:
        for listener in tuple(self._snapshot_listeners):
            listener(values, timestamp, is_seek)

    def _record_live_sample(self, now: float) -> None:
        if self.player is not None or not hasattr(self.model, "numeric_values"):
            return
        live_now = self._clamp_live_snapshot_mono(now)
        if self._live_time_origin is None:
            self._live_time_origin = live_now
        sample_time = max(0.0, live_now - self._live_time_origin)
        if self.recorder is None and not self._live_events_owned_by_recording:
            detected = self._live_event_detector.observe(sample_time, self.model)
            if detected:
                self.live_events.extend(detected)
                if len(self.live_events) > 2000:
                    del self.live_events[:-2000]
        last_hist = self.history.latest_time
        need_history = (
            last_hist is None or sample_time < last_hist or (sample_time - last_hist) >= 0.030
        )
        if not need_history and not self._snapshot_listeners:
            return
        numeric = self._current_numeric_values()
        if need_history:
            self.history.append(sample_time, numeric)
        if self._snapshot_listeners:
            self._notify_snapshot_listeners(numeric, sample_time, is_seek=False)

    def _display_unit_conversion(self, key: str) -> dashboard_units.UnitConversion | None:
        cat = self.catalog
        if cat is None:
            return None
        spec = cat.get(key)
        if spec is None or not spec.numeric:
            return None
        base_u = spec.base_unit or spec.unit
        disp_u = spec.unit
        if not base_u or not disp_u or base_u == disp_u:
            return None
        return dashboard_units.conversion_between(base_u, disp_u)

    def _convert_series_window(self, win: SeriesWindow) -> SeriesWindow:
        convs = {
            key: conv.apply
            for key in win.series
            if (conv := self._display_unit_conversion(key)) is not None
        }
        return dashboard_events.convert_series_window(win, convs) if convs else win

    def _resolve_window_bounds(
        self,
        t_start: float | None,
        t_end: float | None,
        window_seconds: float,
        *,
        clamp_lo: bool = True,
    ) -> tuple[float, float]:
        if self.player is not None:
            hi = self.player.position if t_end is None else float(t_end)
        else:
            latest = self.history.latest_time
            hi = (0.0 if latest is None else latest) if t_end is None else float(t_end)
        if t_start is not None:
            lo = float(t_start)
        elif clamp_lo:
            lo = max(0.0, hi - window_seconds)
        else:
            lo = hi - window_seconds
        return lo, hi

    def series_window(  # noqa: PLR0913
        self,
        channel_keys: Sequence[str],
        t_start: float | None = None,
        t_end: float | None = None,
        *,
        window_seconds: float = 30.0,
        max_points: int | None = None,
        convert_units: bool = True,
    ) -> SeriesWindow:
        """Query a time-aligned window of channels from replay or live history."""
        keys = tuple(channel_keys)
        lo, hi = self._resolve_window_bounds(t_start, t_end, window_seconds)
        if self.player is not None:
            series = self.player.timeline.series
            if series is None:
                return SeriesWindow(
                    times=(),
                    series=dict.fromkeys(keys, ()),
                    gaps=(),
                    t_start=lo,
                    t_end=hi,
                )
            win = series.query(
                keys,
                lo,
                hi,
                virtual_engine=self.virtual_engine,
                max_points=max_points,
            )
            return self._convert_series_window(win) if convert_units else win
        win = self.history.query(keys, lo, hi, max_points=max_points)
        return self._convert_series_window(win) if convert_units else win

    def sparkline_series(
        self,
        channel_keys: Sequence[str],
        t_start: float | None = None,
        t_end: float | None = None,
        *,
        window_seconds: float = 30.0,
        max_points: int = 48,
    ) -> dict[str, tuple[float | None, ...]]:
        """Return peak-preserving decimated sparkline tuples for ``channel_keys``."""
        keys = tuple(channel_keys)
        lo, hi = self._resolve_window_bounds(t_start, t_end, window_seconds)
        if self.player is not None:
            series = self.player.timeline.series
            if series is None:
                return dict.fromkeys(keys, ())
            raw = series.sparklines(
                keys,
                lo,
                hi,
                virtual_engine=self.virtual_engine,
                max_points=max_points,
            )
        else:
            raw = self.history.sparklines(keys, lo, hi, max_points=max_points)
        out: dict[str, tuple[float | None, ...]] = {}
        for key, vals in raw.items():
            conv = self._display_unit_conversion(key)
            out[key] = (
                vals if conv is None else tuple(None if v is None else conv.apply(v) for v in vals)
            )
        return out

    def sparkline_windows(
        self,
        channel_keys: Sequence[str],
        t_start: float | None = None,
        t_end: float | None = None,
        *,
        window_seconds: float = 30.0,
        max_points: int = 64,
    ) -> dict[str, SparklineData]:
        """Return world-time-anchored ``SparklineData`` windows for ``channel_keys``."""
        keys = tuple(channel_keys)
        lo, hi = self._resolve_window_bounds(t_start, t_end, window_seconds, clamp_lo=False)
        if self.player is not None:
            series = self.player.timeline.series
            if series is None:
                return dict.fromkeys(keys, SparklineData((), (), lo, hi))
            raw = series.sparkline_windows(
                keys,
                lo,
                hi,
                virtual_engine=self.virtual_engine,
                max_points=max_points,
            )
        else:
            raw = self.history.sparkline_windows(keys, lo, hi, max_points=max_points)
        out: dict[str, SparklineData] = {}
        for key, data in raw.items():
            conv = self._display_unit_conversion(key)
            if conv is None or not data.values:
                out[key] = data
            else:
                out[key] = SparklineData(
                    times=data.times,
                    values=dashboard_events.convert_series_values(data.values, conv.apply),
                    t_start=data.t_start,
                    t_end=data.t_end,
                )
        return out

    def range_stats(
        self,
        channel_keys: Sequence[str],
        t_start: float | None = None,
        t_end: float | None = None,
        *,
        window_seconds: float = 30.0,
    ) -> dict[str, ChannelStats]:
        """Compute Min/Max/Mean statistics for channels over the active window."""
        keys = tuple(channel_keys)
        lo, hi = self._resolve_window_bounds(t_start, t_end, window_seconds)
        if self.player is not None:
            series = self.player.timeline.series
            if series is None:
                return dict.fromkeys(keys, ChannelStats(None, None, None, 0))
            raw = series.stats(keys, lo, hi, virtual_engine=self.virtual_engine)
        else:
            raw = self.history.stats(keys, lo, hi)
        out: dict[str, ChannelStats] = {}
        for key, st in raw.items():
            conv = self._display_unit_conversion(key)
            if conv is None or st.count <= 0:
                out[key] = st
            else:
                c_min = None if st.minimum is None else conv.apply(st.minimum)
                c_max = None if st.maximum is None else conv.apply(st.maximum)
                if c_min is not None and c_max is not None and c_min > c_max:
                    c_min, c_max = c_max, c_min
                c_mean = None if st.mean is None else conv.apply(st.mean)
                out[key] = ChannelStats(c_min, c_max, c_mean, st.count)
        return out
