"""Replay loading, budgeted seek/advance, transport controls, and loop export mixin."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from nulz import _source_analytics as source_analytics
from nulz import analytics as dashboard_analytics
from nulz import settings as dashboard_settings
from nulz._controller_host import _ControllerHost
from nulz._replay_loaders import build_analysis
from nulz._replay_timelines import CsvTimeline, FrameTimeline, RecordTimeline
from nulz.controller_types import (
    DEFAULT_REPLAY_BUDGET,
    SeekToken,
    _PendingSeek,
    format_replay_time,
    same_identities,
)
from nulz.inbox import Origin
from nulz.model import FrameRecord, SnapshotRecord, TelemetryModel
from nulz.replay import (
    MAX_ITEMS_PER_STEP,
    AdvancePlan,
    ReplayPlayer,
    ReplayProgress,
    Timeline,
    load_replay,
    next_speed,
)
from nulz.runtime import start_excerpt_worker

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from nulz import channels as dashboard_channels
    from nulz import virtuals as dashboard_virtuals
    from nulz._controller_catalog import _ControllerCatalogMixin
    from nulz.plugins.api import EventRuleRegistry
    from nulz.protocols import ProtocolParameter


@dataclass(frozen=True, slots=True)
class _ReplayBudget:
    limit: int
    start_ns: int
    max_ns: int


def _run_replay_loader(  # noqa: PLR0913, PLR0917
    path: Path | str,
    emit: Callable[[object], object],
    stop_event: threading.Event | None,
    candidate_catalogs: tuple[dashboard_channels.ChannelCatalog, ...] | None = None,
    can_decoders: object = None,
    rule_registry: EventRuleRegistry | None = None,
) -> None:
    load_replay(
        path,
        emit,
        stop_event,
        candidate_catalogs=candidate_catalogs,
        can_decoders=can_decoders,
        rule_registry=rule_registry,
        emit_progress=True,
    )


def _rematch_frame_timeline_decoders(
    timeline: FrameTimeline,
    can_decoders: object,
) -> tuple[str, ...]:
    total = len(timeline)
    if total <= 0 or can_decoders is None:
        return ()
    probe_model = TelemetryModel(can_decoders=can_decoders)
    stride = 1 if total <= 5000 else max(1, total // 5000)
    times = timeline.times
    for idx in range(0, total, stride):
        t = times[idx]
        probe_model.ingest_frame(timeline.item(idx, t), now=t)
    return probe_model.active_decoder_ids()


class _ControllerReplayMixin(_ControllerHost):
    """Replay timeline, budgeted seek, transport, and excerpt export methods for controller."""

    def start_replay(
        self,
        path: Path,
        *,
        on_stop_recording: Callable[[], None] | None = None,
        on_clear_player: Callable[[], None] | None = None,
        on_new_model: Callable[[], None] | None = None,
    ) -> bool:
        self.stop_source(
            on_stop_recording=on_stop_recording,
            on_clear_player=on_clear_player,
        )
        self.stop_all_protocol_sessions()
        if on_new_model is not None:
            on_new_model()
        else:
            self.new_model()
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
                port,
                self.stop_event,
                cast("_ControllerCatalogMixin", self)._replay_candidate_catalogs(),  # noqa: SLF001
                self.plugin_host.can_decoders,
                self.plugin_host.event_rules,
            ),
            port=port,
            name="replay-loader",
        )
        self.set_source_status("connecting", f"loading {replay_path.name}")
        self._source_session = source_analytics.SourceSessionState(
            generation=self.generation, kind="replay", transport="replay", protocol="replay"
        )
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
            snap_model = self.model.clone()
        except Exception:  # noqa: BLE001
            self._loop_start_cache = None
            return
        self._loop_start_cache = (
            id(player.timeline),
            round(float(target), 6),
            float(host_now),
            snap_model,
        )

    def _try_instant_loop_wrap(self, target: float, host_now: float) -> bool:
        """Restore a cached warmed model for ``target`` in <1 ms to eliminate loop-start stutter."""
        player = self.player
        cache = self._loop_start_cache
        if player is None or cache is None:
            return False
        tl_id, cached_target, cached_host, cached_model = cache
        if tl_id != id(player.timeline) or abs(cached_target - round(float(target), 6)) > 1e-6:
            return False
        try:
            cloned = cached_model.clone()
        except Exception:  # noqa: BLE001
            return False
        dt = float(host_now) - float(cached_host)
        if cloned._last_snapshot_monotonic is not None:  # noqa: SLF001
            cloned._last_snapshot_monotonic = float(cloned._last_snapshot_monotonic) + dt  # noqa: SLF001
        cloned._snapshot_times = deque(t + dt for t in cloned._snapshot_times)  # noqa: SLF001
        cloned._frame_times = deque(t + dt for t in cloned._frame_times)  # noqa: SLF001
        cloned._decoder_last_seen_monotonic = {  # noqa: SLF001
            k: v + dt
            for k, v in cloned._decoder_last_seen_monotonic.items()  # noqa: SLF001
        }
        self.model = cloned
        self._eval_numeric_cache = None
        self.data_epoch += 1
        self.last_ui_group = 0
        self.source_drops = 0
        player.apply_seek(target, host_now)
        for history in self.hero_history.values():
            history.clear()
        if self._snapshot_listeners:
            self._notify_snapshot_listeners(self._current_numeric_values(), target, is_seek=True)
        if self._on_replay_controls is not None:
            self._on_replay_controls()
        return True

    def open_replay(self, timeline: Timeline) -> None:
        self.replay_loading = None
        self._pending_seek = None
        self._loop_start_cache = None
        extra_defs = tuple(getattr(timeline, "channel_defs", ()) or ())
        replay_specs = tuple(getattr(timeline, "channel_specs", ()) or ())
        self._replay_channel_defs = {ch.key: cast("ProtocolParameter", ch) for ch in extra_defs}
        self._replay_logparam_aliases = dict(timeline.logparam_to_key)
        cast("_ControllerCatalogMixin", self)._replay_channel_specs = replay_specs  # noqa: SLF001
        timeline.ensure_timer_ranges(self._timer_ranges)
        self.history.clear()
        self.player = ReplayPlayer(timeline, self.replay_speed, loop=self.replay_loop)
        self._capture_replay_plugin_signatures(timeline)
        self._rebuild_protocol_channel_defs()
        self._rebuild_external_runtime()
        self._set_replay_note("")
        self.replay_seek(0.0, keep_recording=True)
        host_now = self.clock.monotonic()
        if not self.replay_seeking:
            self._cache_loop_start(0.0, host_now)
        self.player.play(host_now)
        tail = timeline.incomplete_tail
        tail_line = getattr(tail, "line_number", None)
        tail_note = "" if tail_line is None else f", incomplete last row {tail_line} excluded"
        self.set_source_status(
            "connected",
            f"replay {timeline.path.name}, {timeline.kind}, "
            f"{format_replay_time(timeline.duration)}{tail_note}",
        )
        self._source_session = source_analytics.SourceSessionState(
            self.generation, "replay", "replay", "replay", connected=True
        )
        dashboard_analytics.track(
            "replay_opened",
            {
                "format": str(timeline.kind),
                "channel_count": len(replay_specs) if replay_specs else len(extra_defs),
                "duration_sec": round(timeline.duration),
            },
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
    def _process_model_item(
        target_model: TelemetryModel,
        item: FrameRecord | SnapshotRecord,
        now: float,
    ) -> bool:
        if isinstance(item, SnapshotRecord):
            return target_model.ingest_snapshot(item, now=now)
        return target_model.ingest_frame(item, now=now)

    def process_item(self, item: FrameRecord | SnapshotRecord, now: float) -> bool:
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
        candidate = TelemetryModel(
            can_decoders=self.plugin_host.can_decoders,
            acceleration_ranges=timeline.timer_ranges,
        )
        cast("_ControllerCatalogMixin", self)._sync_model_speed_channel(candidate)  # noqa: SLF001
        obs_index, candidate.drive = timeline.checkpoint_before(warmup_first)
        phase: Literal["observe", "warmup"] = "observe" if obs_index < warmup_first else "warmup"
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

    def _run_pending_seek_slice(
        self,
        pending: _PendingSeek,
        player: ReplayPlayer,
        *,
        max_items: int,
        start_ns: int,
        max_ns: int,
    ) -> int:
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
            elif pending.warmup_index < pending.warmup_last:
                idx = pending.warmup_index
                item_now = min(
                    pending.anchor_host,
                    pending.anchor_host + (timeline.times[idx] - pending.target) / player.speed,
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
        return consumed

    def _commit_pending_seek(
        self,
        pending: _PendingSeek,
        player: ReplayPlayer,
        host_now: float,
    ) -> bool:
        if (
            self._pending_seek is not pending
            or pending.token.generation != self.generation
            or self.player is not player
            or player.timeline is not pending.timeline
        ):
            return False
        self.model = pending.candidate_model
        self._eval_numeric_cache = None
        self.sync_workspace_runtime()
        self.data_epoch += 1
        self.last_ui_group = 0
        self.source_drops = 0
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
        return True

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

        consumed = self._run_pending_seek_slice(
            pending,
            player,
            max_items=max_items,
            start_ns=start_ns,
            max_ns=max_ns,
        )
        if pending.phase == "warmup" and pending.warmup_index >= pending.warmup_last:
            return consumed, False, self._commit_pending_seek(pending, player, host_now)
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

    def _handle_replay_loop_end(
        self,
        player: ReplayPlayer,
        now: float,
        *,
        remaining: int,
        start_ns: int,
        max_ns: int,
    ) -> tuple[int, bool]:
        if not player.loop:
            player.pause()
            if self._on_replay_controls is not None:
                self._on_replay_controls()
            return 0, False
        loop_start = player.region()[0]
        if (
            remaining > 0
            and not self._budget_exhausted(start_ns, max_ns)
            and self._try_instant_loop_wrap(loop_start, now)
        ):
            return 0, False
        self.start_seek(loop_start, now=now)
        if remaining > 0 and not self._budget_exhausted(start_ns, max_ns):
            stepped, seek_more, _committed = self._step_pending_seek(
                max_items=remaining,
                start_ns=start_ns,
                max_ns=max_ns,
                host_now=now,
            )
            return stepped, seek_more
        return 0, True

    def _consume_replay_items(
        self,
        player: ReplayPlayer,
        plan: AdvancePlan,
        now: float,
        budget: _ReplayBudget,
    ) -> tuple[bool, int, int]:
        timeline = player.timeline
        consumed_end = plan.first
        consumed = 0
        new_snapshot = False
        for index in range(plan.first, plan.due_end):
            if consumed >= budget.limit:
                break
            if consumed > 0 and self._budget_exhausted(budget.start_ns, budget.max_ns):
                break
            item_now = player.host_time(timeline.times[index], now)
            item = timeline.item(index, item_now)
            if isinstance(item, FrameRecord):
                item = self.bus_recording.capture(item)
            if self.process_item(item, item_now):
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
        return new_snapshot, consumed, consumed_end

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
        if not player.playing or (plan.first == plan.due_end and not plan.at_stop):
            return False, 0, False

        budget = _ReplayBudget(
            limit=max(1, min(max_items, MAX_ITEMS_PER_STEP)),
            start_ns=start_ns,
            max_ns=max_ns,
        )
        is_frame = isinstance(timeline, FrameTimeline)
        prev_active = self.model.active_decoder_ids() if is_frame else ()
        new_snapshot, consumed, consumed_end = self._consume_replay_items(player, plan, now, budget)

        ended = player.commit_advance(plan, consumed_end, now)
        more_work = self._deferred_mlg_row is not None or (
            consumed_end < plan.due_end
            and (
                consumed_end == plan.first
                or timeline.times[consumed_end] <= timeline.times[consumed_end - 1]
            )
        )
        if ended:
            stepped, loop_more = self._handle_replay_loop_end(
                player,
                now,
                remaining=budget.limit - consumed,
                start_ns=start_ns,
                max_ns=max_ns,
            )
            consumed += stepped
            more_work = loop_more or self._deferred_mlg_row is not None
        if is_frame and self.model.active_decoder_ids() != prev_active:
            self.sync_workspace_runtime()
        return new_snapshot, consumed, more_work

    def _log_format_signature_for_path(self, path: Path) -> tuple[object, ...] | None:
        reg = getattr(self.plugin_host, "log_formats", None)
        if reg is None:
            return None
        suffix = path.suffix.lower()
        all_fn = getattr(reg, "all", None)
        if callable(all_fn):
            return tuple(
                p
                for p in all_fn()
                if suffix in {str(ext).lower() for ext in getattr(p, "extensions", ())}
            )
        for_path_fn = getattr(reg, "for_path", None)
        if callable(for_path_fn):
            provider = for_path_fn(path)
            if provider is not None:
                return (provider,)
        return ()

    def _capture_replay_plugin_signatures(self, timeline: Timeline) -> None:
        self._replay_can_decoders_sig = tuple(self.plugin_host.can_decoders.providers())
        self._replay_event_rules_sig = tuple(self.plugin_host.event_rules.providers())
        self._replay_log_format_sig = self._log_format_signature_for_path(timeline.path)

    def _clear_replay_plugin_signatures(self) -> None:
        self._replay_can_decoders_sig = None
        self._replay_event_rules_sig = None
        self._replay_log_format_sig = None

    def _rematch_replay_decoders_on_reload(self) -> None:
        player = self.player
        if player is not None and isinstance(player.timeline, FrameTimeline):
            player.timeline.matched_decoder_ids = _rematch_frame_timeline_decoders(
                player.timeline,
                self.plugin_host.can_decoders,
            )

    def _rebuild_timeline_analysis(self, timeline: Timeline) -> None:
        timeline.auto_events, timeline.series = build_analysis(
            timeline,
            can_decoders=self.plugin_host.can_decoders,
            rule_registry=self.plugin_host.event_rules,
        )
        timeline.rebuild_events()

    def _refresh_frame_timeline_on_reload(
        self,
        player: ReplayPlayer,
        timeline: FrameTimeline,
        *,
        can_changed: bool,
        rules_changed: bool,
        pending_target: float | None,
    ) -> bool:
        updated_analysis = False
        if can_changed or rules_changed:
            self._rebuild_timeline_analysis(timeline)
            updated_analysis = True
        else:
            self._rematch_replay_decoders_on_reload()
        if can_changed or pending_target is not None:
            target = pending_target if pending_target is not None else player.position
            self.replay_seek(target, keep_recording=True)
        elif updated_analysis:
            self.data_epoch += 1
        return updated_analysis

    def _refresh_replay_on_plugins_reloaded(self) -> None:
        """Refresh decoder caches and open ReplayPlayer after plugin registries change."""
        self._loop_start_cache = None
        pending_target = self._pending_seek.target if self._pending_seek is not None else None
        self._pending_seek = None

        player = self.player
        if player is None:
            self.model.clear_decoder_caches()
            return
        timeline = player.timeline
        can_sig = tuple(self.plugin_host.can_decoders.providers())
        rules_sig = tuple(self.plugin_host.event_rules.providers())
        fmt_sig = self._log_format_signature_for_path(timeline.path)

        prev_can_sig = getattr(self, "_replay_can_decoders_sig", None)
        prev_rules_sig = getattr(self, "_replay_event_rules_sig", None)
        prev_fmt_sig = getattr(self, "_replay_log_format_sig", None)

        can_changed = prev_can_sig is None or not same_identities(prev_can_sig, can_sig)
        rules_changed = prev_rules_sig is None or not same_identities(prev_rules_sig, rules_sig)
        fmt_changed = prev_fmt_sig is not None and (
            fmt_sig is None or not same_identities(prev_fmt_sig, fmt_sig)
        )

        self._replay_can_decoders_sig = can_sig
        self._replay_event_rules_sig = rules_sig
        self._replay_log_format_sig = fmt_sig

        updated_analysis = False
        if isinstance(timeline, FrameTimeline):
            self.model.clear_decoder_caches(only_unregistered=not can_changed)
            updated_analysis = self._refresh_frame_timeline_on_reload(
                player,
                timeline,
                can_changed=can_changed,
                rules_changed=rules_changed,
                pending_target=pending_target,
            )
        else:
            self.model.clear_decoder_caches()
            if isinstance(timeline, (RecordTimeline, CsvTimeline)):
                if rules_changed:
                    self._rebuild_timeline_analysis(timeline)
                    self.data_epoch += 1
                    updated_analysis = True
                if pending_target is not None:
                    self.replay_seek(pending_target, keep_recording=True)

        if fmt_changed:
            self._set_replay_note(
                "Log format plugins changed; reopen replay to re-parse the source file."
            )
        if (updated_analysis or fmt_changed) and self._on_replay_bar is not None:
            self._on_replay_bar()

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
            if player.loop_in is not None:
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
        virtuals: Iterable[dashboard_virtuals.VirtualParam] | None = None,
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
            active_virtuals: tuple[dashboard_virtuals.VirtualParam, ...] = tuple(workspace.virtuals)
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
            catalog=self.base_catalog(),
        )
        return True

    def reset_acceleration(self, names: Iterable[str] | None = None) -> None:
        self.model.reset_acceleration(names)
