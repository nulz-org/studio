"""Asynchronous background workers for MLG recording, excerpt export, and settings."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from nulz import excerpt as replay_excerpt
from nulz import settings as dashboard_settings
from nulz._analytics_errors import classify_source_error
from nulz.inbox import (
    ProducerPort,
    WorkerExited,
    WriterFailed,
    WriterReady,
    WriterSaved,
    WriterStage,
)
from nulz.recording import FieldBinding, TelemetryMlgRecorder

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.channels import ChannelCatalog
    from nulz.virtuals import VirtualParam


class _ExcerptTimeline(Protocol):
    @property
    def path(self) -> Path: ...

    @property
    def kind(self) -> str: ...


TryOffer = Literal["accepted", "busy", "full", "closed"]
DEFAULT_MLG_BACKLOG = 16_384


@dataclass(frozen=True, slots=True)
class MlgRow:
    recording_id: int
    elapsed: float
    values: tuple[int | float, ...]


@dataclass(frozen=True, slots=True)
class MlgMarker:
    recording_id: int
    elapsed: float
    message: str


class AsyncMlgWriter:
    """Single non-daemon background writer owning one TelemetryMlgRecorder."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        recording_id: int,
        output: Path,
        start_epoch: float,
        force: bool,
        bindings: tuple[FieldBinding, ...],
        port: ProducerPort,
        external_channels: tuple[object, ...] = (),
        protocol_channels: tuple[object, ...] = (),
        backlog: int = DEFAULT_MLG_BACKLOG,
        recorder_factory: Callable[..., TelemetryMlgRecorder] = TelemetryMlgRecorder,
    ) -> None:
        self.recording_id = recording_id
        self.output = Path(output)
        self.start_epoch = start_epoch
        self.force = force
        self.bindings = bindings
        self.port = port
        self.external_channels = tuple(external_channels)
        self.protocol_channels = tuple(protocol_channels)
        self._backlog = backlog
        self._recorder_factory = recorder_factory

        self._lock = threading.Lock()
        self._wakeup = threading.Condition(self._lock)
        self._rows: deque[MlgRow | MlgMarker] = deque()
        self._finish_requested = False
        self._abort_requested = False
        self._abort_reason: str | None = None
        self._closed = False
        self.done = threading.Event()

        self.thread = threading.Thread(
            target=self._run,
            name=f"mlg-writer-{recording_id}",
            daemon=False,
        )
        self.thread.start()

    def try_put(self, row: MlgRow | MlgMarker) -> TryOffer:
        if not self._lock.acquire(blocking=False):
            return "busy"
        try:
            if self._closed or self._finish_requested or self._abort_requested:
                return "closed"
            if len(self._rows) >= self._backlog:
                return "full"
            self._rows.append(row)
            self._wakeup.notify()
            return "accepted"
        finally:
            self._lock.release()

    def try_put_marker(self, marker: MlgMarker) -> TryOffer:
        return self.try_put(marker)

    def put_blocking(self, row: MlgRow | MlgMarker) -> Literal["accepted", "full", "closed"]:
        """Acquire the queue lock (never held across disk I/O) and enqueue one item."""
        with self._lock:
            if self._closed or self._finish_requested or self._abort_requested:
                return "closed"
            if len(self._rows) >= self._backlog:
                return "full"
            self._rows.append(row)
            self._wakeup.notify()
            return "accepted"

    def finish_with_items(self, items: Sequence[MlgRow | MlgMarker]) -> None:
        """Atomically enqueue trailing items and request clean writer finalization."""
        with self._lock:
            if self._closed or self._finish_requested or self._abort_requested:
                return
            for item in items:
                if item.recording_id != self.recording_id:
                    continue
                if len(self._rows) >= self._backlog:
                    self._abort_requested = True
                    self._abort_reason = "MLG backlog exhausted; capture is incomplete"
                    self._wakeup.notify()
                    return
                self._rows.append(item)
            self._finish_requested = True
            self._wakeup.notify()

    def request_finish(self) -> None:
        self.finish_with_items(())

    def request_abort(self, reason: str) -> None:
        with self._lock:
            self._abort_requested = True
            self._abort_reason = reason
            self._wakeup.notify()

    def _open_recorder(self) -> TelemetryMlgRecorder | None:
        try:
            if self.external_channels and self.protocol_channels:
                recorder = self._recorder_factory(
                    self.output,
                    self.start_epoch,
                    force=self.force,
                    bindings=self.bindings,
                    external_channels=self.external_channels,
                    protocol_channels=self.protocol_channels,
                )
            elif self.external_channels:
                recorder = self._recorder_factory(
                    self.output,
                    self.start_epoch,
                    force=self.force,
                    bindings=self.bindings,
                    external_channels=self.external_channels,
                )
            elif self.protocol_channels:
                recorder = self._recorder_factory(
                    self.output,
                    self.start_epoch,
                    force=self.force,
                    bindings=self.bindings,
                    protocol_channels=self.protocol_channels,
                )
            else:
                recorder = self._recorder_factory(
                    self.output,
                    self.start_epoch,
                    force=self.force,
                    bindings=self.bindings,
                )
            self.port.post(WriterReady(self.output), recording_id=self.recording_id)
        except (OSError, ValueError) as error:
            with self._lock:
                self._closed = True
                self._rows.clear()
            self.port.post(
                WriterFailed(
                    stage="open",
                    detail=str(error),
                    output=self.output,
                    retained=None,
                    terminal=True,
                ),
                recording_id=self.recording_id,
            )
            return None
        return recorder

    def _abort_recorder(
        self,
        recorder: TelemetryMlgRecorder,
        *,
        stage: WriterStage,
        detail: str,
    ) -> None:
        retained = recorder.abort()
        close_err = None if recorder.close_error is None else str(recorder.close_error)
        self.port.post(
            WriterFailed(
                stage=stage,
                detail=detail,
                output=self.output,
                retained=retained,
                close_error=close_err,
                terminal=True,
            ),
            recording_id=self.recording_id,
        )

    def _next_item(
        self,
    ) -> tuple[Literal["item", "finish", "abort"], MlgRow | MlgMarker | str | None]:
        with self._lock:
            while not self._rows and not self._finish_requested and not self._abort_requested:
                self._wakeup.wait(timeout=0.1)
            if self._abort_requested:
                reason = self._abort_reason or "recording aborted"
                self._closed = True
                self._rows.clear()
                return ("abort", reason)
            if self._rows:
                return ("item", self._rows.popleft())
            self._closed = True
            return ("finish", None)

    def _drain_loop(self, recorder: TelemetryMlgRecorder) -> bool:
        while True:
            action, payload = self._next_item()
            if action == "abort":
                detail = payload if isinstance(payload, str) else "recording aborted"
                self._abort_recorder(recorder, stage="backlog", detail=detail)
                return False
            if action == "finish":
                return True
            try:
                if isinstance(payload, MlgMarker):
                    recorder.append_marker(payload.message, payload.elapsed)
                elif isinstance(payload, MlgRow):
                    recorder.append_values(payload.values, payload.elapsed)
            except (OSError, ValueError) as error:
                with self._lock:
                    self._closed = True
                    self._rows.clear()
                self._abort_recorder(recorder, stage="append", detail=str(error))
                return False

    def _run(self) -> None:
        recorder = self._open_recorder()
        if recorder is None:
            self.done.set()
            return

        try:
            if not self._drain_loop(recorder):
                return
            try:
                summary = recorder.close()
            except (OSError, ValueError) as error:
                self._abort_recorder(recorder, stage="finalize", detail=str(error))
                return

            self.port.post(
                WriterSaved(
                    output=summary.output,
                    records=summary.event_records,
                    bridge_records=summary.bridge_records,
                    empty=summary.event_records == 0,
                    output_existed=summary.output_existed,
                ),
                recording_id=self.recording_id,
            )
        finally:
            with self._lock:
                self._closed = True
            self.done.set()


def start_excerpt_worker(  # noqa: PLR0913
    *,
    timeline: _ExcerptTimeline,
    start: float,
    stop: float,
    output: Path,
    force: bool,
    port: ProducerPort,
    virtuals: Sequence[VirtualParam] = (),
    catalog: ChannelCatalog | None = None,
) -> threading.Thread:
    """Run replay excerpt export (MLG, TRC, candump, or CSV) on a non-daemon thread."""

    def _run() -> None:
        target = Path(output)
        try:
            saved = replay_excerpt.save_excerpt(
                timeline,
                start,
                stop,
                target,
                force=force,
                virtuals=virtuals,
                catalog=catalog,
            )
        except (replay_excerpt.ExcerptError, OSError, ValueError) as error:
            port.post(
                WriterFailed(
                    stage="publish",
                    detail=str(error),
                    output=target,
                    terminal=True,
                )
            )
            return
        port.post(
            WriterSaved(
                output=target,
                records=saved.records,
            )
        )

    thread = threading.Thread(
        target=_run,
        name=f"excerpt-export-{port.origin.instance_id}",
        daemon=False,
    )
    thread.start()
    return thread


class AsyncSettingsWriter:
    """Serialized background writer for atomic settings.json persistence.

    Runs a short-lived non-daemon thread while writes are queued so in-flight
    saves survive interpreter shutdown without leaving an idle thread running.
    """

    def __init__(
        self,
        port: ProducerPort,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.port = port
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: tuple[Path, dashboard_settings.Settings] | None = None
        self._thread: threading.Thread | None = None
        self._stop = False
        self._closed = False
        self._idle = threading.Event()
        self._idle.set()
        self.done = threading.Event()

    def submit(self, path: Path, settings: dashboard_settings.Settings) -> bool:
        with self._lock:
            if self._closed or self._stop:
                return False
            self._pending = (Path(path), settings)
            self._idle.clear()
            if self._thread is None:
                thread = threading.Thread(
                    target=self._run,
                    name="settings-writer",
                    daemon=False,
                )
                self._thread = thread
                thread.start()
            return True

    def wait_idle(self, timeout: float = 2.0) -> bool:
        return self._idle.wait(timeout)

    def request_close(self) -> None:
        emit_exit = False
        with self._lock:
            self._stop = True
            if self._thread is None and not self._closed:
                self._closed = True
                self._idle.set()
                emit_exit = True
        if emit_exit:
            self.port.post(WorkerExited(self._clock()))
            self.done.set()

    def _run(self) -> None:
        emit_exit = False
        try:
            while True:
                with self._lock:
                    item = self._pending
                    if item is None:
                        self._thread = None
                        self._idle.set()
                        if self._stop and not self._closed:
                            self._closed = True
                            emit_exit = True
                        return
                    self._pending = None
                path, settings = item
                try:
                    dashboard_settings.save(path, settings)
                except OSError as error:
                    self.port.post(
                        WriterFailed(
                            stage="publish",
                            detail=str(error),
                            output=path,
                            terminal=False,
                        )
                    )
                else:
                    self.port.post(WriterSaved(output=path, records=1))
        finally:
            if emit_exit:
                self.port.post(WorkerExited(self._clock()))
                self.done.set()


def run_source_with_exit(
    target: Callable[..., object],
    args: tuple[object, ...],
    port: ProducerPort,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Run a source worker and always emit WorkerExited last on its port."""
    detail = None
    error_kind = ""
    try:
        target(*args)
    except Exception as error:
        detail = f"{type(error).__name__}: {error}"
        error_kind = classify_source_error(error, detail=detail)
        raise
    finally:
        port.post(WorkerExited(clock(), detail=detail, error_kind=error_kind))
