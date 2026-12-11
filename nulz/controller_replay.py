"""Replay loading, budgeted seek/advance, transport controls, and loop export mixin."""

from __future__ import annotations

from collections import deque
import copy
from pathlib import Path
import threading
import time
from typing import Callable, Literal

from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard.controller_types import (
    DEFAULT_REPLAY_BUDGET,
    SeekToken,
    _PendingSeek,
    format_replay_time,
)
from tools.can_dashboard.inbox import Origin
from tools.can_dashboard.model import DashboardModel, FrameRecord, SnapshotRecord
from tools.can_dashboard.replay import (
    AdvancePlan,
    MAX_ITEMS_PER_STEP,
    ReplayPlayer,
    ReplayProgress,
    load_replay,
    next_speed,
)


def _run_replay_loader(path, can_id, schema_path, emit, stop_event, catalog=None):
    load_replay(
        path,
        can_id,
        schema_path,
        emit,
        stop_event,
        catalog=catalog,
        emit_progress=True,
    )
from tools.can_dashboard.runtime import start_excerpt_worker


class _ControllerReplayMixin:
    """Replay timeline, budgeted seek, transport, and excerpt export methods for DashboardController."""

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
        self.stop_all_protocol_sessions()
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
        self.replay_loading = ReplayProgress(
            filename=replay_path.name,
            stage="reading",
            fraction=0.0,
            detail=f"Opening {replay_path.name}...",
            started_at=self.clock.monotonic(),
        )
        self.worker = self._spawn_source_worker(
            target=_run_replay_loader,
            args=(
                replay_path,
                can_id,
                self.schema,
                port,
                self.stop_event,
                self.base_catalog(),
            ),
            port=port,
            name="replay-loader",
        )
        self.set_source_status("connecting", f"loading {replay_path.name}")
        if self._on_replay_bar is not None:
            self._on_replay_bar()
        self.worker.start()
        return True

    def cancel_replay_load(self) -> bool:
        """Cancel an in-flight background replay load, if one is active."""
        if self.replay_loading is None:
            return False
        self.stop_source()
        return True

    def _cache_loop_start(self, target: float, host_now: float) -> None:
        player = self.player
        if player is None:
            self._loop_start_cache = None
            return
        try:
            snap_model = copy.deepcopy(self.model)
        except Exception:
            self._loop_start_cache = None
            return
        self._loop_start_cache = (id(player.timeline), round(float(target), 6), float(host_now), snap_model)

    def _try_instant_loop_wrap(self, target: float, host_now: float) -> bool:
        """Restore a cached warmed model for ``target`` in <1 ms to eliminate loop-start stutter."""
        player = self.player
        cache = getattr(self, "_loop_start_cache", None)
        if player is None or cache is None:
            return False
        tl_id, cached_target, cached_host, cached_model = cache
        if tl_id != id(player.timeline) or abs(cached_target - round(float(target), 6)) > 1e-6:
            return False
        try:
            cloned = copy.deepcopy(cached_model)
        except Exception:
            return False
        dt = float(host_now) - float(cached_host)
        if cloned.last_snapshot_monotonic is not None:
            cloned.last_snapshot_monotonic = float(cloned.last_snapshot_monotonic) + dt
        if hasattr(cloned, "_snapshot_times"):
            cloned._snapshot_times = deque(t + dt for t in cloned._snapshot_times)
        if hasattr(cloned, "_telemetry_frame_times"):
            cloned._telemetry_frame_times = deque(t + dt for t in cloned._telemetry_frame_times)
        self.model = cloned
        self.data_epoch += 1
        self.last_ui_group = 0
        self.source_drops = 0
        self._last_schema_verified = bool(getattr(self.model, "schema_verified", False))
        self._verification_epoch += 1
        self._publish_feed_gate()
        player.apply_seek(target, host_now)
        for history in self.hero_history.values():
            history.clear()
        if self._snapshot_listeners:
            self._notify_snapshot_listeners(
                self._current_numeric_values(), target, is_seek=True
            )
        if self._on_replay_controls is not None:
            self._on_replay_controls()
        return True

    def open_replay(self, timeline) -> None:
        self.replay_loading = None
        self._pending_seek = None
        self._loop_start_cache = None
        extra_defs = tuple(getattr(timeline, "channel_defs", ()) or ())
        self._replay_channel_defs = {ch.key: ch for ch in extra_defs}
        self._replay_logparam_aliases = dict(getattr(timeline, "logparam_to_key", {}) or {})
        self._rebuild_protocol_channel_defs()
        self._rebuild_external_runtime()
        timeline.ensure_timer_ranges(self._timer_ranges)
        self.history.clear()
        self.player = ReplayPlayer(
            timeline,
            self.replay_speed,
            loop=self.replay_loop,
        )
        self._set_replay_note("")
        self.replay_seek(0.0, keep_recording=True)
        host_now = self.clock.monotonic()
        if self._pending_seek is None:
            self._cache_loop_start(0.0, host_now)
        self.player.play(host_now)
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
        """Start a budgeted, token-fenced seek without mutating the live model."""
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
            timeline.can_id,
            self.tick_divisor,
            self.schema,
            timer_ranges=timeline._timer_ranges,
        )
        if getattr(timeline, "watch_session", None) is not None:
            candidate.set_watch_session(timeline.watch_session)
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
            self.sync_workspace_runtime()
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
            if abs(pending.target - player.region()[0]) <= 1e-6:
                self._cache_loop_start(pending.target, host_now)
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
                loop_start = player.region()[0]
                remaining = limit - consumed
                if remaining > 0 and not self._budget_exhausted(start_ns, max_ns) and self._try_instant_loop_wrap(loop_start, now):
                    more_work = False
                else:
                    self.start_seek(loop_start, now=now)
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
            self.replay_seek(player.region()[0])
        if self._on_replay_controls is not None:
            self._on_replay_controls()

    def toggle_loop_in(self) -> bool:
        player = self.player
        if player is None or self._pending_seek is not None:
            return False
        if player.loop_in is None:
            player.set_loop_in()
            self._cache_loop_start(player.loop_in, self.clock.monotonic())
        else:
            player.loop_in = None
            self._loop_start_cache = None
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
            schema_path=self.schema,
        )
        return True

    def reset_acceleration(self, names=None) -> None:
        self.model.drive.acceleration.reset_results(names)
