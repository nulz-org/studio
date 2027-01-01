"""Background synthetic telemetry demo runner (universal semantic + plugin providers)."""

from __future__ import annotations

import inspect
import logging
import math
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from nulz._analytics_errors import classify_source_error
from nulz._sources_control import SourceStatus, _cancel_queued_on_exit
from nulz.model import DemoGenerator, FrameRecord, SnapshotRecord
from nulz.raw_log import BusRecording

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.channels import ChannelCatalog
    from nulz.plugins.api_runtime import DemoSourceProvider

LOG = logging.getLogger(__name__)

_PROVIDER_LOCKS_GUARD = threading.Lock()
_PROVIDER_LOCKS: WeakKeyDictionary[object, threading.Lock] = WeakKeyDictionary()
_FALLBACK_PROVIDER_LOCK = threading.Lock()


def _provider_lock(provider: object) -> threading.Lock:
    with _PROVIDER_LOCKS_GUARD:
        try:
            lock = _PROVIDER_LOCKS.get(provider)
            if lock is None:
                lock = threading.Lock()
                _PROVIDER_LOCKS[provider] = lock
        except TypeError:
            return _FALLBACK_PROVIDER_LOCK
        return lock


def _invoke_provider_reset(provider: DemoSourceProvider, scenario: str | None) -> None:
    reset_fn = getattr(provider, "reset", None)
    if not callable(reset_fn):
        return
    try:
        sig = inspect.signature(reset_fn)
    except (TypeError, ValueError):
        reset_fn(scenario=scenario)
        return
    params = sig.parameters
    accepts_scenario = "scenario" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if accepts_scenario:
        reset_fn(scenario=scenario)
    else:
        reset_fn()


class _DemoFrameSink:
    """RX-only stamper, capture forwarder, and emitter for plugin demo providers."""

    def __init__(
        self,
        emit: Callable[[object], object],
        capture: object,
        *,
        mode: str,
    ) -> None:
        self._emit = emit
        self._mode = mode
        raw_post = getattr(emit, "post_frames", None)
        self._post_frames: Callable[[list[FrameRecord]], object] | None = (
            raw_post if callable(raw_post) else None
        )
        owner = getattr(capture, "__self__", None)
        self._direct_bus: BusRecording | None = (
            owner
            if isinstance(owner, BusRecording)
            and getattr(capture, "__func__", None) is BusRecording.capture
            else None
        )
        self._capture: Callable[..., object] | None = capture if callable(capture) else None
        self._accepts_stamp = bool(getattr(capture, "accepts_stamp", False))

    def _stamp_and_capture(self, frame: FrameRecord, elapsed: float, now: float) -> FrameRecord:
        if frame.timestamp is None or frame.received_monotonic is None:
            frame = replace(
                frame,
                timestamp=elapsed if frame.timestamp is None else frame.timestamp,
                received_monotonic=(
                    now if frame.received_monotonic is None else frame.received_monotonic
                ),
            )
        if self._direct_bus is not None:
            if self._direct_bus.clock is not None:
                frame = self._direct_bus.capture(frame, stamp=True)
        elif self._capture is not None:
            captured = (
                self._capture(frame, stamp=True) if self._accepts_stamp else self._capture(frame)
            )
            if isinstance(captured, FrameRecord):
                frame = captured
        return frame

    def emit_frames(self, produced: object, elapsed: float, now: float) -> None:
        if produced is None:
            return
        if isinstance(produced, FrameRecord):
            raw_frames: Sequence[object] = (produced,)
        elif isinstance(produced, Sequence) and not isinstance(produced, (bytes, bytearray, str)):
            raw_frames = produced
        else:
            raise TypeError(
                "frames-mode DemoSourceProvider.step() must return FrameRecord, "
                f"Sequence[FrameRecord], or None; got {type(produced).__name__}"
            )
        batch: list[FrameRecord] = []
        for item in raw_frames:
            if not isinstance(item, FrameRecord):
                raise TypeError(
                    "frames-mode DemoSourceProvider.step() yielded non-FrameRecord item "
                    f"{type(item).__name__}"
                )
            stamped = self._stamp_and_capture(item, elapsed, now)
            if self._post_frames is not None:
                batch.append(stamped)
            else:
                self._emit(stamped)
        if batch and self._post_frames is not None:
            self._post_frames(batch)

    def emit_step(self, produced: object, elapsed: float, now: float) -> None:
        if self._mode == "frames":
            self.emit_frames(produced, elapsed, now)
        else:
            _emit_provider_snapshot(produced, elapsed, now, emit=self._emit)


def _emit_provider_snapshot(
    produced: object,
    elapsed: float,
    now: float,
    *,
    emit: Callable[[object], object],
) -> None:
    if produced is None:
        return
    if isinstance(produced, SnapshotRecord):
        snap = (
            replace(produced, received_monotonic=now)
            if produced.received_monotonic is None
            else produced
        )
        emit(snap)
        return
    if isinstance(produced, Mapping):
        emit(
            SnapshotRecord(
                timestamp=elapsed,
                values=dict(produced),
                received_monotonic=now,
                decoded=True,
            )
        )
        return
    raise TypeError(
        "snapshots-mode DemoSourceProvider.step() must return SnapshotRecord, "
        f"Mapping[str, Any], or None; got {type(produced).__name__}"
    )


def _plugin_demo_loop(  # noqa: PLR0913
    provider: DemoSourceProvider,
    stop_event: threading.Event,
    sink: _DemoFrameSink,
    *,
    step: float,
    started: float,
    prov_lock: threading.Lock,
) -> tuple[str | None, Exception | None]:
    source_id = str(getattr(provider, "source_id", "plugin") or "plugin").strip()
    display_name = str(getattr(provider, "display_name", source_id) or source_id).strip()
    deadline = started
    prev_elapsed: float | None = None
    while not stop_event.is_set():
        now = time.monotonic()
        if now < deadline:
            stop_event.wait(deadline - now)
            continue
        elapsed = max(0.0, now - started)
        dt = 0.0 if prev_elapsed is None else max(0.0, elapsed - prev_elapsed)
        prev_elapsed = elapsed
        try:
            with prov_lock:
                if stop_event.is_set():
                    break
                produced = provider.step(elapsed, dt)
            sink.emit_step(produced, elapsed, now)
        except Exception as exc:
            LOG.warning("DemoSourceProvider %r step failed: %s", source_id, exc, exc_info=True)
            return f"demo source {display_name} failed: {exc}", exc
        deadline += step
        if now - deadline > 0.25:
            deadline = now + step
    return None, None


def _resolve_provider_step(
    provider: DemoSourceProvider,
    interval_seconds: float | None,
) -> float:
    raw_interval = (
        interval_seconds
        if interval_seconds is not None
        else getattr(provider, "interval_seconds", None)
    )
    if raw_interval is None:
        return 0.02
    if isinstance(raw_interval, bool):
        raise TypeError("interval_seconds must be a positive finite number")
    raw_step = float(raw_interval)
    if not math.isfinite(raw_step) or raw_step <= 0.0:
        raise ValueError(f"interval_seconds must be finite and positive, got {raw_interval!r}")
    return max(0.005, raw_step)


def _run_plugin_demo(  # noqa: PLR0913
    provider: DemoSourceProvider,
    stop_event: threading.Event,
    emit: Callable[[object], object],
    *,
    interval_seconds: float | None,
    control_requests: object,
    capture: object,
    scenario: str | None,
) -> None:
    source_id = str(getattr(provider, "source_id", "plugin") or "plugin").strip()
    display_name = str(getattr(provider, "display_name", source_id) or source_id).strip()
    mode = str(getattr(provider, "mode", "snapshots") or "snapshots").strip().lower()
    if mode not in ("frames", "snapshots"):
        msg = f"demo source {display_name!r} has unsupported mode {mode!r}"
        _cancel_queued_on_exit(control_requests, emit, msg)
        emit(SourceStatus("error", msg, at=time.monotonic(), error_kind="invalid_config"))
        return

    try:
        step = _resolve_provider_step(provider, interval_seconds)
        eff_scenario = (
            scenario if scenario is not None else getattr(provider, "default_scenario", None)
        )
    except Exception as exc:
        LOG.warning(
            "DemoSourceProvider %r configuration invalid: %s", source_id, exc, exc_info=True
        )
        msg = f"demo source {display_name} configuration failed: {exc}"
        _cancel_queued_on_exit(control_requests, emit, msg)
        emit(
            SourceStatus(
                "error",
                msg,
                at=time.monotonic(),
                error_kind=classify_source_error(exc, detail=msg, stage="demo_init"),
            )
        )
        return

    prov_lock = _provider_lock(provider)
    try:
        with prov_lock:
            if stop_event.is_set():
                _cancel_queued_on_exit(control_requests, emit, "demo source stopped")
                emit(SourceStatus("stopped", "demo source stopped", at=time.monotonic()))
                return
            _invoke_provider_reset(provider, eff_scenario)
    except Exception as exc:
        LOG.warning("DemoSourceProvider %r reset failed: %s", source_id, exc, exc_info=True)
        msg = f"demo source {display_name} initialization failed: {exc}"
        _cancel_queued_on_exit(control_requests, emit, msg)
        emit(
            SourceStatus(
                "error",
                msg,
                at=time.monotonic(),
                error_kind=classify_source_error(exc, detail=msg, stage="demo_init"),
            )
        )
        return

    started = time.monotonic()
    scenario_suffix = (
        f", scenario={eff_scenario}" if eff_scenario is not None and eff_scenario else ""
    )
    emit(SourceStatus("connected", f"demo: {display_name} ({mode}{scenario_suffix})", at=started))
    terminal_error, terminal_exc = _plugin_demo_loop(
        provider,
        stop_event,
        _DemoFrameSink(emit, capture, mode=mode),
        step=step,
        started=started,
        prov_lock=prov_lock,
    )
    if terminal_error is not None:
        _cancel_queued_on_exit(control_requests, emit, terminal_error)
        emit(
            SourceStatus(
                "error",
                terminal_error,
                at=time.monotonic(),
                error_kind=classify_source_error(
                    terminal_exc, detail=terminal_error, stage="demo_step"
                ),
            )
        )
    else:
        _cancel_queued_on_exit(control_requests, emit, "demo source stopped")
        emit(SourceStatus("stopped", "demo source stopped", at=time.monotonic()))


def run_demo(  # noqa: PLR0913
    stop_event: threading.Event,
    emit: Callable[[object], object],
    *,
    interval_seconds: float | None = None,
    control_requests: object = None,
    provider: DemoSourceProvider | None = None,
    catalog: ChannelCatalog | None = None,
    catalog_getter: Callable[[], ChannelCatalog | None] | None = None,
    capture: object = None,
    scenario: str | None = None,
) -> None:
    """Emit RX-only synthetic telemetry from a ``DemoSourceProvider`` or ``DemoGenerator``."""
    if provider is not None:
        _run_plugin_demo(
            provider,
            stop_event,
            emit,
            interval_seconds=interval_seconds,
            control_requests=control_requests,
            capture=capture,
            scenario=scenario,
        )
        return

    del catalog, catalog_getter
    generator = DemoGenerator()
    step = max(0.005, float(0.02 if interval_seconds is None else interval_seconds))
    started = time.monotonic()
    emit(SourceStatus("connected", "deterministic demo source", at=started))
    deadline = started
    while not stop_event.is_set():
        now = time.monotonic()
        if now < deadline:
            stop_event.wait(deadline - now)
            continue
        elapsed = max(0.0, now - started)
        snapshot = SnapshotRecord(
            timestamp=elapsed,
            values=generator.sample(elapsed),
            received_monotonic=now,
            decoded=True,
        )
        emit(snapshot)
        deadline += step
        if now - deadline > 0.25:
            deadline = now + step
    _cancel_queued_on_exit(control_requests, emit, "demo source stopped")
    emit(SourceStatus("stopped", "demo source stopped", at=time.monotonic()))


__all__ = ["run_demo"]
