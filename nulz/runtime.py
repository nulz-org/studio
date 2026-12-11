"""Asynchronous background workers for MLG recording, UDP feed, excerpt export, and settings."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path
import socket
import threading
import time
from typing import Callable, Literal

from tools.can_dashboard import excerpt as replay_excerpt
from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard.inbox import (
    FeedProgress,
    ProducerPort,
    WorkerExited,
    WriterFailed,
    WriterReady,
    WriterSaved,
)
from tools.can_dashboard.recording import FieldBinding, TelemetryMlgRecorder
from tools.can_dashboard.sources import GateHolder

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


@dataclass(frozen=True, slots=True)
class FeedPacket:
    feed_id: int
    generation: int
    verification_epoch: int
    datagram: bytes


@dataclass(frozen=True, slots=True)
class FeedGate:
    feed_id: int
    generation: int
    verification_epoch: int
    enabled: bool = True


class AsyncMlgWriter:
    """Single non-daemon background writer owning one TelemetryMlgRecorder."""

    def __init__(
        self,
        *,
        recording_id: int,
        output: Path,
        start_epoch: float,
        force: bool,
        schema_path: Path,
        bindings: tuple[FieldBinding, ...],
        port: ProducerPort,
        watch_session=None,
        external_channels: tuple = (),
        protocol_channels: tuple = (),
        backlog: int = DEFAULT_MLG_BACKLOG,
        recorder_factory=TelemetryMlgRecorder,
    ) -> None:
        self.recording_id = recording_id
        self.output = Path(output)
        self.start_epoch = start_epoch
        self.force = force
        self.schema_path = schema_path
        self.bindings = bindings
        self.port = port
        self.watch_session = watch_session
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

    def request_finish(self) -> None:
        with self._lock:
            self._finish_requested = True
            self._wakeup.notify()

    def request_abort(self, reason: str) -> None:
        with self._lock:
            self._abort_requested = True
            self._abort_reason = reason
            self._wakeup.notify()

    def _run(self) -> None:
        recorder = None
        try:
            rec_kwargs: dict[str, object] = {
                "force": self.force,
                "schema_path": self.schema_path,
                "watch_session": self.watch_session,
            }
            if self.external_channels:
                rec_kwargs["external_channels"] = self.external_channels
            if self.protocol_channels:
                rec_kwargs["protocol_channels"] = self.protocol_channels
            recorder = self._recorder_factory(
                self.output,
                self.start_epoch,
                **rec_kwargs,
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
            self.done.set()
            return

        try:
            while True:
                with self._lock:
                    while (
                        not self._rows
                        and not self._finish_requested
                        and not self._abort_requested
                    ):
                        self._wakeup.wait(timeout=0.1)
                    if self._abort_requested:
                        reason = self._abort_reason or "recording aborted"
                        self._closed = True
                        self._rows.clear()
                        retained = recorder.abort()
                        close_err = (
                            None
                            if recorder.close_error is None
                            else str(recorder.close_error)
                        )
                        self.port.post(
                            WriterFailed(
                                stage="backlog",
                                detail=reason,
                                output=self.output,
                                retained=retained,
                                close_error=close_err,
                                terminal=True,
                            ),
                            recording_id=self.recording_id,
                        )
                        return
                    if self._rows:
                        row = self._rows.popleft()
                    elif self._finish_requested:
                        self._closed = True
                        break
                    else:
                        continue
                try:
                    if isinstance(row, MlgMarker):
                        recorder.append_marker(row.message, row.elapsed)
                    else:
                        recorder.append_values(row.values, row.elapsed)
                except (OSError, ValueError) as error:
                    with self._lock:
                        self._closed = True
                        self._rows.clear()
                    retained = recorder.abort()
                    close_err = (
                        None
                        if recorder.close_error is None
                        else str(recorder.close_error)
                    )
                    self.port.post(
                        WriterFailed(
                            stage="append",
                            detail=str(error),
                            output=self.output,
                            retained=retained,
                            close_error=close_err,
                            terminal=True,
                        ),
                        recording_id=self.recording_id,
                    )
                    return

            try:
                summary = recorder.close()
            except (OSError, ValueError) as error:
                retained = recorder.abort()
                close_err = (
                    None
                    if recorder.close_error is None
                    else str(recorder.close_error)
                )
                self.port.post(
                    WriterFailed(
                        stage="finalize",
                        detail=str(error),
                        output=self.output,
                        retained=retained,
                        close_error=close_err,
                        terminal=True,
                    ),
                    recording_id=self.recording_id,
                )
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


class AsyncFeedWorker:
    """Background UDP live-feed worker with a single-slot newest-value mailbox."""

    def __init__(
        self,
        *,
        feed_id: int,
        host: str,
        port_number: int,
        port: ProducerPort,
        gate_holder: GateHolder,
        clock: Callable[[], float] = time.monotonic,
        socket_factory=None,
    ) -> None:
        self.feed_id = feed_id
        self.endpoint = (host, int(port_number))
        self.port = port
        self.gate_holder = gate_holder
        self._clock = clock
        self._socket_factory = socket_factory

        self._lock = threading.Lock()
        self._wakeup = threading.Condition(self._lock)
        self._pending: FeedPacket | None = None
        self._stop = False
        self._closed = False
        self._sent = 0
        self._errors = 0
        self._replaced = 0
        self._last_error: str | None = None
        self.done = threading.Event()

        self.thread = threading.Thread(
            target=self._run,
            name=f"udp-feed-{feed_id}",
            daemon=True,
        )
        self.thread.start()

    def try_offer(self, packet: FeedPacket) -> TryOffer:
        if not self._lock.acquire(blocking=False):
            return "busy"
        try:
            if self._closed or self._stop:
                return "closed"
            if self._pending is not None:
                self._replaced += 1
            self._pending = packet
            self._wakeup.notify()
            return "accepted"
        finally:
            self._lock.release()

    def request_stop(self) -> None:
        with self._lock:
            self._stop = True
            self._pending = None
            self._wakeup.notify()

    def _open_socket(self):
        if self._socket_factory is not None:
            return self._socket_factory(self.endpoint[0], self.endpoint[1])
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        return sock

    def _run(self) -> None:
        sock = None
        try:
            sock = self._open_socket()
            self.port.post(WriterReady(None))
            in_error_episode = False
            while True:
                with self._lock:
                    while self._pending is None and not self._stop:
                        self._wakeup.wait(timeout=0.1)
                    if self._stop:
                        self._closed = True
                        break
                    packet = self._pending
                    self._pending = None
                    replaced = self._replaced
                gate: FeedGate = self.gate_holder.value
                if (
                    not gate.enabled
                    or gate.feed_id != packet.feed_id
                    or gate.generation != packet.generation
                    or gate.verification_epoch != packet.verification_epoch
                ):
                    continue
                try:
                    sock.sendto(packet.datagram, self.endpoint)
                except OSError as error:
                    self._errors += 1
                    self._last_error = str(error)
                    if not in_error_episode:
                        in_error_episode = True
                        self.port.post(
                            WriterFailed(
                                stage="send",
                                detail=str(error),
                                terminal=False,
                            )
                        )
                    self.port.post(
                        FeedProgress(
                            sent=self._sent,
                            errors=self._errors,
                            replaced=replaced,
                            last_error=self._last_error,
                        )
                    )
                else:
                    self._sent += 1
                    in_error_episode = False
                    self.port.post(
                        FeedProgress(
                            sent=self._sent,
                            errors=self._errors,
                            replaced=replaced,
                            last_error=self._last_error,
                        )
                    )
        except OSError as error:
            self._last_error = str(error)
            self.port.post(
                WriterFailed(
                    stage="open",
                    detail=str(error),
                    terminal=True,
                )
            )
        finally:
            with self._lock:
                self._closed = True
                replaced = self._replaced
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            self.port.post(
                FeedProgress(
                    sent=self._sent,
                    errors=self._errors,
                    replaced=replaced,
                    last_error=self._last_error,
                )
            )
            self.port.post(WorkerExited(self._clock()))
            self.done.set()


def start_excerpt_worker(
    *,
    timeline,
    start: float,
    stop: float,
    output: Path,
    force: bool,
    port: ProducerPort,
    virtuals: tuple = (),
    schema_path: Path | None = None,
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
                schema_path=schema_path,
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

    def __init__(self, port: ProducerPort, *, clock: Callable[[], float] = time.monotonic) -> None:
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
    target,
    args: tuple,
    port: ProducerPort,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Run a source worker and always emit WorkerExited last on its port."""
    detail = None
    try:
        target(*args)
    except Exception as error:
        detail = f"{type(error).__name__}: {error}"
        raise
    finally:
        port.post(WorkerExited(clock(), detail=detail))
