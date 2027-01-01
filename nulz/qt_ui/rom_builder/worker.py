"""Background threading.Thread worker for Custom ROM Builder inspect/plan/build."""

from __future__ import annotations

import contextlib
import threading
import warnings
from typing import TYPE_CHECKING, Literal

from nulz_studio_sdk.rom_builder import (
    RomBuilderCancelledError,
    RomBuilderError,
    RomBuilderProgress,
    RomBuilderProvider,
    RomBuilderRegistry,
    RomBuilderRequest,
)
from PySide6.QtCore import QObject, Qt, Signal

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz_studio_sdk.rom_overlays import RomImageResolution

    from nulz.rom.defs import RomDefinition


class _BuilderWorkerSignals(QObject):
    """Unparented signal bridge delivering background worker events via QueuedConnection."""

    inspect_finished = Signal(int, object, object, str)
    plan_finished = Signal(int, object, str)
    build_progress = Signal(int, object)
    build_finished = Signal(int, object, object, str)
    active_sync = Signal()
    worker_exited = Signal()


def _safe_emit(sig: object, *args: object) -> None:
    emit = getattr(sig, "emit", None)
    if callable(emit):
        with contextlib.suppress(RuntimeError):
            emit(*args)


class RomBuilderWorker:
    """Thread-safe background executor for ``RomBuilderRegistry`` operations.

    Uses an unparented ``QObject`` bridge with ``Qt.ConnectionType.QueuedConnection``
    and deferred ``deleteLater()`` so closing the dialog while a daemon thread is
    still executing never triggers a Shiboken6 C++ use-after-free or leaks signals.
    """

    def __init__(
        self,
        *,
        on_build_active_changed: Callable[[bool], None] | None = None,
    ) -> None:
        self._signals = _BuilderWorkerSignals()
        self._lock = threading.Lock()
        self._closed = False
        self._signals_cleaned = False
        self._defer_signal_delete = False
        self._running_workers = 0
        self._live_threads = 0
        self._building = False
        self._reported_active = False
        self._inspect_seq = 0
        self._plan_seq = 0
        self._build_seq = 0
        self._build_cancel_event: threading.Event | None = None
        self._on_build_active_changed = on_build_active_changed
        if on_build_active_changed is not None:
            self._signals.active_sync.connect(
                self._sync_active_on_gui_thread,
                Qt.ConnectionType.QueuedConnection,
            )

    @property
    def signals(self) -> _BuilderWorkerSignals:
        return self._signals

    @property
    def inspect_seq(self) -> int:
        with self._lock:
            return self._inspect_seq

    @property
    def plan_seq(self) -> int:
        with self._lock:
            return self._plan_seq

    @property
    def build_seq(self) -> int:
        with self._lock:
            return self._build_seq

    @property
    def is_building(self) -> bool:
        with self._lock:
            return self._building

    @property
    def has_running_workers(self) -> bool:
        with self._lock:
            return self._running_workers > 0

    @property
    def has_deferred_cleanup(self) -> bool:
        with self._lock:
            return self._defer_signal_delete

    def invalidate_plans(self) -> int:
        """Advance ``plan_seq`` so any in-flight plan response is treated as stale."""
        with self._lock:
            self._plan_seq += 1
            return self._plan_seq

    def cancel_build(self) -> None:
        """Signal cooperative cancellation to the currently running build thread."""
        with self._lock:
            ev = self._build_cancel_event
        if ev is not None:
            ev.set()

    def _sync_active_on_gui_thread(self) -> None:
        cb = self._on_build_active_changed
        if cb is None:
            return
        with self._lock:
            now_active = self._running_workers > 0 or (
                self._defer_signal_delete and self._live_threads > 0
            )
        if now_active != self._reported_active:
            self._reported_active = now_active
            with contextlib.suppress(Exception):
                cb(now_active)

    def _try_begin_op(
        self,
        kind: Literal["inspect", "plan", "build"],
    ) -> tuple[bool, int, threading.Event | None]:
        cancel_ev: threading.Event | None = None
        with self._lock:
            if self._closed:
                seq = (
                    self._inspect_seq
                    if kind == "inspect"
                    else (self._plan_seq if kind == "plan" else self._build_seq)
                )
                return False, seq, None
            self._running_workers += 1
            self._live_threads += 1
            if kind == "inspect":
                self._inspect_seq += 1
                seq = self._inspect_seq
            elif kind == "plan":
                self._plan_seq += 1
                seq = self._plan_seq
            else:
                self._build_seq += 1
                seq = self._build_seq
                self._building = True
                cancel_ev = threading.Event()
                self._build_cancel_event = cancel_ev
        self._sync_active_on_gui_thread()
        return True, seq, cancel_ev

    def _end_op(
        self,
        signals: _BuilderWorkerSignals,
        *,
        cancel_ev: threading.Event | None = None,
    ) -> None:
        should_sync = False
        with self._lock:
            self._running_workers = max(0, self._running_workers - 1)
            if cancel_ev is not None and self._build_cancel_event is cancel_ev:
                self._building = False
                self._build_cancel_event = None
            if not self._closed and self._on_build_active_changed is not None:
                should_sync = True
        if should_sync:
            _safe_emit(signals.active_sync)

    def _release_thread(self, signals: _BuilderWorkerSignals) -> None:
        should_emit_exit = False
        with self._lock:
            self._live_threads = max(0, self._live_threads - 1)
            if self._live_threads == 0 and self._defer_signal_delete:
                should_emit_exit = True
        if should_emit_exit:
            _safe_emit(signals.worker_exited)

    def start_inspect(
        self,
        registry: RomBuilderRegistry,
        image: bytes,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: RomDefinition | None = None,
        provider_id: str | None = None,
    ) -> int:
        """Run ``registry.inspect_with_provider`` in a daemon thread."""
        started, seq, _ = self._try_begin_op("inspect")
        if not started:
            return seq
        signals = self._signals
        payload = bytes(image)

        def _run() -> None:
            provider: RomBuilderProvider | None = None
            inspection: object = None
            err_msg = ""
            try:
                matched = registry.inspect_with_provider(
                    payload,
                    resolution=resolution,
                    base_definition=base_definition,
                    provider_id=provider_id,
                )
                if matched is not None:
                    provider, inspection = matched
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
            finally:
                try:
                    self._end_op(signals)
                    _safe_emit(signals.inspect_finished, seq, provider, inspection, err_msg)
                finally:
                    self._release_thread(signals)

        threading.Thread(
            target=_run,
            name=f"nulz-rom-builder-inspect-{seq}",
            daemon=True,
        ).start()
        return seq

    def start_plan(  # noqa: PLR0913
        self,
        registry: RomBuilderRegistry,
        provider_id: str,
        image: bytes,
        request: RomBuilderRequest,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: RomDefinition | None = None,
    ) -> int:
        """Run ``registry.plan`` in a daemon thread with monotonic ``plan_seq``."""
        started, seq, _ = self._try_begin_op("plan")
        if not started:
            return seq
        signals = self._signals
        payload = bytes(image)

        def _run() -> None:
            plan: object = None
            err_msg = ""
            try:
                plan = registry.plan(
                    provider_id,
                    payload,
                    request,
                    resolution=resolution,
                    base_definition=base_definition,
                )
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
            finally:
                try:
                    self._end_op(signals)
                    _safe_emit(signals.plan_finished, seq, plan, err_msg)
                finally:
                    self._release_thread(signals)

        threading.Thread(
            target=_run,
            name=f"nulz-rom-builder-plan-{seq}",
            daemon=True,
        ).start()
        return seq

    def start_build(  # noqa: PLR0913
        self,
        registry: RomBuilderRegistry,
        provider_id: str,
        image: bytes,
        request: RomBuilderRequest,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: RomDefinition | None = None,
    ) -> int:
        """Run ``registry.build`` in a daemon thread with cooperative cancellation."""
        started, seq, cancel_ev = self._try_begin_op("build")
        if not started or cancel_ev is None:
            return seq
        signals = self._signals
        payload = bytes(image)

        def _on_progress(prog: RomBuilderProgress) -> None:
            if cancel_ev.is_set():
                return
            _safe_emit(signals.build_progress, seq, prog)

        def _is_cancelled() -> bool:
            return cancel_ev.is_set()

        def _run() -> None:
            result: object = None
            builder_err: RomBuilderError | None = None
            err_msg = ""
            try:
                built = registry.build(
                    provider_id,
                    payload,
                    request,
                    resolution=resolution,
                    base_definition=base_definition,
                    on_progress=_on_progress,
                    is_cancelled=_is_cancelled,
                )
                if cancel_ev.is_set():
                    builder_err = RomBuilderCancelledError()
                    err_msg = str(builder_err)
                else:
                    result = built
            except RomBuilderError as exc:
                builder_err = exc
                err_msg = str(exc)
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
            finally:
                try:
                    self._end_op(signals, cancel_ev=cancel_ev)
                    _safe_emit(signals.build_finished, seq, result, builder_err, err_msg)
                finally:
                    self._release_thread(signals)

        threading.Thread(
            target=_run,
            name=f"nulz-rom-builder-build-{seq}",
            daemon=True,
        ).start()
        return seq

    def _disconnect_bridge_signals(self, sigs: _BuilderWorkerSignals) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            for sig in (
                sigs.inspect_finished,
                sigs.plan_finished,
                sigs.build_progress,
                sigs.build_finished,
            ):
                with contextlib.suppress(RuntimeError, TypeError):
                    sig.disconnect()
            if self._on_build_active_changed is not None:
                with contextlib.suppress(RuntimeError, TypeError):
                    sigs.active_sync.disconnect(self._sync_active_on_gui_thread)

    def _notify_inactive_if_reported(self) -> None:
        if self._on_build_active_changed is not None and self._reported_active:
            self._reported_active = False
            with contextlib.suppress(Exception):
                self._on_build_active_changed(False)  # noqa: FBT003

    def cleanup(self) -> None:
        """Disconnect GUI receivers and delete or defer deletion of the unparented bridge."""
        with self._lock:
            if self._signals_cleaned:
                return
            self._closed = True
            self._signals_cleaned = True
            self._inspect_seq += 1
            self._plan_seq += 1
            self._build_seq += 1
            cancel_ev = self._build_cancel_event
            running = self._live_threads > 0
            if running:
                self._defer_signal_delete = True
            sigs = self._signals

        if cancel_ev is not None:
            cancel_ev.set()

        self._disconnect_bridge_signals(sigs)

        if not running:
            self._notify_inactive_if_reported()
            with contextlib.suppress(RuntimeError):
                sigs.deleteLater()
            return

        def _on_deferred_worker_exit() -> None:
            with self._lock:
                self._defer_signal_delete = False
            with contextlib.suppress(RuntimeError, TypeError):
                sigs.worker_exited.disconnect(_on_deferred_worker_exit)
            self._notify_inactive_if_reported()
            with contextlib.suppress(RuntimeError):
                sigs.deleteLater()

        with contextlib.suppress(RuntimeError):
            sigs.worker_exited.connect(
                _on_deferred_worker_exit,
                Qt.ConnectionType.QueuedConnection,
            )
        # Re-check in case all threads exited right before connecting worker_exited.
        with self._lock:
            exited_now = self._live_threads == 0 and self._defer_signal_delete
        if exited_now:
            _on_deferred_worker_exit()
