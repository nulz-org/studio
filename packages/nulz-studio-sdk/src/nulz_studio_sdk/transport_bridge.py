"""Host-side stdio JSON-lines Transport Bridge v1 server and subprocess driver."""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import sys
import threading
import time
from typing import IO, TYPE_CHECKING, Any

from nulz_studio_sdk._transport_bridge_dispatch import (
    _UNSET,
    BridgeRpcDispatcher,
    resolve_bridge_capabilities,
)
from nulz_studio_sdk.transport_bridge_protocol import (
    DEFAULT_MAX_LINE_BYTES,
    TRANSPORT_BRIDGE_VERSION,
    VALID_BRIDGE_OPS,
    VALID_BUS_MODES,
    VALID_ERROR_CODES,
    VALID_EVENT_NAMES,
    VALID_OUTCOME_KINDS,
    BridgeBusMode,
    BridgeCapabilities,
    BridgeErrorCode,
    BridgeEvent,
    BridgeLogRecord,
    BridgeOutcomeKind,
    BridgeProgressEvent,
    BridgeProtocolError,
    BridgeRawStderrLine,
    BridgeResultEvent,
    BridgeRpcReply,
    BridgeRpcRequest,
    BridgeSessionResult,
    BridgeStageEvent,
    BridgeStderrEntry,
    classify_bridge_outcome,
    decode_b64,
    encode_b64,
    encode_cancel,
    encode_hello,
    encode_json_line,
    load_transport_bridge_v1_vectors,
    parse_child_stdout_message,
    parse_hello_message,
    parse_stderr_line,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nulz_studio_sdk.transport import TransportConnection

_logger = logging.getLogger(__name__)


def _readline_bounded(stream: IO[bytes], max_line_bytes: int) -> tuple[bytes, bool]:
    """Read one line up to ``max_line_bytes`` without unbounded memory buffering.

    Returns ``(raw_line, overflowed)``. On EOF returns ``(b"", False)``. A line of
    exactly ``max_line_bytes`` payload bytes followed by ``\\n`` or ``\\r\\n`` is
    accepted. When a line exceeds ``max_line_bytes``, drains the remainder of that
    line until ``\\n`` or EOF and returns ``(prefix, True)``.
    """
    chunk = stream.readline(max_line_bytes + 2)
    if not chunk:
        return b"", False
    if chunk.endswith(b"\n"):
        body = chunk[:-2] if chunk.endswith(b"\r\n") else chunk[:-1]
        if len(body) <= max_line_bytes:
            return chunk, False
        return body[:max_line_bytes], True
    if len(chunk) <= max_line_bytes:
        return chunk, False
    # Drain remaining bytes of the oversized line without buffering them.
    while True:
        discard = stream.readline(65_536)
        if not discard or discard.endswith(b"\n"):
            break
    return chunk[:max_line_bytes], True


class TransportBridgeServer:
    """Host-side stdio JSON-lines Transport Bridge v1 server.

    Drives an external tool across an OS process boundary over ``stdin``/``stdout``/``stderr``
    using the host's ``TransportConnection`` while enforcing adapter mode isolation,
    single-reply-per-``rpc.id`` semantics under ``cancel``, monotonic ``point_of_no_return``
    latching, structured/raw ``stderr`` handling, and guaranteed bulk/Vprog host rollback.
    """

    def __init__(  # noqa: PLR0913
        self,
        connection: TransportConnection,
        *,
        bus_mode: BridgeBusMode | None = None,
        pad_byte: Any = _UNSET,  # noqa: ANN401
        vbatt: bool | None = None,
        prog_voltage: bool | None = None,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
        io_lock: threading.RLock | None = None,
        on_event: Callable[[BridgeEvent], None] | None = None,
        on_log: Callable[[BridgeLogRecord], None] | None = None,
        on_raw_stderr: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if isinstance(max_line_bytes, bool) or max_line_bytes < 256:
            raise ValueError(f"max_line_bytes must be an int >= 256, got {max_line_bytes!r}")
        self._dispatcher = BridgeRpcDispatcher(
            connection,
            bus_mode=bus_mode,
            pad_byte=pad_byte,
            vbatt=vbatt,
            prog_voltage=prog_voltage,
            io_lock=io_lock,
            clock=clock,
            sleep=sleep,
        )
        self._max_line_bytes = int(max_line_bytes)
        self._on_event = on_event
        self._on_log = on_log
        self._on_raw_stderr = on_raw_stderr

        self._run_lock = threading.Lock()
        self._stdin_lock = threading.Lock()
        self._running: bool = False
        self._has_run: bool = False
        self._active_stdin: IO[bytes] | None = None
        self._stdin_closed: bool = False
        self._ponr_reached: bool = False
        self._cancel_requested: bool = False
        self._cancel_sent: bool = False

    @property
    def connection(self) -> TransportConnection:
        return self._dispatcher.connection

    @property
    def capabilities(self) -> BridgeCapabilities:
        return self._dispatcher.capabilities

    @property
    def io_lock(self) -> threading.RLock:
        return self._dispatcher.io_lock

    @property
    def is_running(self) -> bool:
        with self._stdin_lock:
            return self._running

    @property
    def point_of_no_return(self) -> bool:
        with self._stdin_lock:
            return self._ponr_reached

    @property
    def cancel_requested(self) -> bool:
        with self._stdin_lock:
            return self._cancel_requested

    @property
    def cancel_sent(self) -> bool:
        with self._stdin_lock:
            return self._cancel_sent

    @property
    def bulk_active(self) -> bool:
        return self._dispatcher.bulk_active

    @property
    def prog_voltage_active(self) -> bool:
        return self._dispatcher.prog_voltage_active

    def dispatch_rpc(self, request: BridgeRpcRequest) -> BridgeRpcReply:
        """Directly dispatch one ``BridgeRpcRequest`` through the underlying adapter."""
        return self._dispatcher.dispatch(request)

    def rollback(self) -> tuple[str, ...]:
        """Roll back any active bulk ISO-TP session and programming voltage state."""
        return self._dispatcher.rollback()

    def _write_stdin_locked(self, payload: Mapping[str, Any]) -> bool:
        stream = self._active_stdin
        if stream is None or self._stdin_closed:
            return False
        raw = encode_json_line(payload)
        try:
            stream.write(raw)
            stream.flush()
        except (BrokenPipeError, OSError, ValueError):
            self._stdin_closed = True
            return False
        return True

    def request_cancel(self) -> bool:
        """Request graceful cancellation before Point of No Return.

        Returns ``True`` if cancellation was accepted (or already requested) and
        ``False`` if ``stage.point_of_no_return`` has already been latched.
        """
        with self._stdin_lock:
            if self._ponr_reached:
                return False
            self._cancel_requested = True
            if (
                self._active_stdin is not None
                and not self._cancel_sent
                and not self._stdin_closed
                and self._write_stdin_locked(encode_cancel())
            ):
                self._cancel_sent = True
            return True

    def _drain_stderr(
        self,
        stream: IO[bytes],
        stderr_logs: list[BridgeLogRecord],
        stderr_raw_lines: list[str],
        stderr_entries: list[BridgeStderrEntry],
    ) -> None:
        while True:
            raw_line, overflowed = _readline_bounded(stream, self._max_line_bytes)
            if not raw_line:
                break
            if overflowed:
                text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n") + " [truncated]"
                entry: BridgeStderrEntry = BridgeRawStderrLine(text=text)
            else:
                entry = parse_stderr_line(raw_line)
            stderr_entries.append(entry)
            if isinstance(entry, BridgeLogRecord):
                stderr_logs.append(entry)
                if self._on_log is not None:
                    with contextlib.suppress(Exception):
                        self._on_log(entry)
            else:
                stderr_raw_lines.append(entry.text)
                if self._on_raw_stderr is not None:
                    with contextlib.suppress(Exception):
                        self._on_raw_stderr(entry.text)

    def _handle_event(
        self,
        event: BridgeEvent,
        events: list[BridgeEvent],
    ) -> BridgeResultEvent | None:
        events.append(event)
        if isinstance(event, BridgeStageEvent) and event.point_of_no_return:
            with self._stdin_lock:
                self._ponr_reached = True
        if self._on_event is not None:
            with contextlib.suppress(Exception):
                self._on_event(event)
        return event if isinstance(event, BridgeResultEvent) else None

    def _process_stdout_line(
        self,
        raw_line: bytes,
        *,
        overflowed: bool,
        seen_rpc_ids: set[int],
        events: list[BridgeEvent],
        protocol_errors: list[str],
    ) -> tuple[int, BridgeResultEvent | None]:
        if overflowed:
            protocol_errors.append(f"stdout line exceeded max_line_bytes ({self._max_line_bytes})")
            return 0, None
        try:
            msg = parse_child_stdout_message(raw_line, max_line_bytes=self._max_line_bytes)
        except BridgeProtocolError as exc:
            if exc.rpc_id is not None and exc.rpc_id not in seen_rpc_ids:
                seen_rpc_ids.add(exc.rpc_id)
                err_reply = BridgeRpcReply.failure(exc.rpc_id, exc.error_code, str(exc))
                with self._stdin_lock:
                    self._write_stdin_locked(err_reply.to_wire_dict())
                return 1, None
            protocol_errors.append(str(exc))
            return 0, None

        if isinstance(msg, BridgeRpcRequest):
            if msg.id in seen_rpc_ids:
                protocol_errors.append(f"duplicate rpc.id {msg.id}; suppressing second reply")
                return 0, None
            seen_rpc_ids.add(msg.id)
            reply = self._dispatcher.dispatch(msg)
            with self._stdin_lock:
                self._write_stdin_locked(reply.to_wire_dict())
            return 1, None

        return 0, self._handle_event(msg, events)

    def _begin_session_streams(self, child_stdin: IO[bytes]) -> None:
        with self._stdin_lock:
            if self._has_run:
                self._ponr_reached = False
                self._cancel_requested = False
                self._cancel_sent = False
            self._running = True
            self._has_run = True
            self._active_stdin = child_stdin
            self._stdin_closed = False

    def _send_startup_messages(self) -> None:
        with self._stdin_lock:
            self._write_stdin_locked(encode_hello(self._dispatcher.capabilities))
            if (
                self._cancel_requested
                and not self._ponr_reached
                and not self._cancel_sent
                and self._write_stdin_locked(encode_cancel())
            ):
                self._cancel_sent = True

    def _serve_attached_streams(
        self,
        child_stdin: IO[bytes],
        child_stdout: IO[bytes],
        child_stderr: IO[bytes] | None,
        *,
        close_stdin_on_eof: bool,
        get_returncode: Callable[[], int],
    ) -> BridgeSessionResult:
        events: list[BridgeEvent] = []
        stderr_logs: list[BridgeLogRecord] = []
        stderr_raw_lines: list[str] = []
        stderr_entries: list[BridgeStderrEntry] = []
        protocol_errors: list[str] = []
        seen_rpc_ids: set[int] = set()
        last_result: BridgeResultEvent | None = None
        rpc_count = 0
        returncode = 0
        stderr_thread: threading.Thread | None = None

        self._begin_session_streams(child_stdin)
        try:
            if child_stderr is not None:
                stderr_thread = threading.Thread(
                    target=self._drain_stderr,
                    args=(child_stderr, stderr_logs, stderr_raw_lines, stderr_entries),
                    name="nulz-bridge-stderr",
                    daemon=True,
                )
                stderr_thread.start()

            self._send_startup_messages()

            while True:
                raw_line, overflowed = _readline_bounded(child_stdout, self._max_line_bytes)
                if not raw_line:
                    break
                delta_rpc, maybe_result = self._process_stdout_line(
                    raw_line,
                    overflowed=overflowed,
                    seen_rpc_ids=seen_rpc_ids,
                    events=events,
                    protocol_errors=protocol_errors,
                )
                rpc_count += delta_rpc
                if maybe_result is not None:
                    last_result = maybe_result
        finally:
            with self._stdin_lock:
                self._stdin_closed = True
                self._active_stdin = None
                self._running = False
            if close_stdin_on_eof:
                with contextlib.suppress(Exception):
                    child_stdin.close()
            try:
                returncode = int(get_returncode())
            finally:
                if stderr_thread is not None:
                    stderr_thread.join(timeout=5.0)
                for rb_err in self._dispatcher.rollback():
                    _logger.warning("TransportBridgeServer rollback warning: %s", rb_err)

        with self._stdin_lock:
            ponr = self._ponr_reached
            cancel_req = self._cancel_requested
            cancel_sent = self._cancel_sent

        outcome_kind = classify_bridge_outcome(
            returncode=returncode,
            result=last_result,
            protocol_errors=protocol_errors,
            cancel_sent=cancel_sent,
        )
        ecu_modified = last_result.ecu_modified if last_result is not None else None
        return BridgeSessionResult(
            returncode=returncode,
            outcome_kind=outcome_kind,
            result=last_result,
            ecu_modified=ecu_modified,
            point_of_no_return=ponr,
            cancel_requested=cancel_req,
            cancel_sent=cancel_sent,
            events=tuple(events),
            stderr_logs=tuple(stderr_logs),
            stderr_raw_lines=tuple(stderr_raw_lines),
            stderr_entries=tuple(stderr_entries),
            protocol_errors=tuple(protocol_errors),
            rpc_count=rpc_count,
        )

    def serve_streams(
        self,
        child_stdin: IO[bytes],
        child_stdout: IO[bytes],
        child_stderr: IO[bytes] | None = None,
        *,
        returncode: int = 0,
        close_stdin_on_eof: bool = False,
    ) -> BridgeSessionResult:
        """Serve the transport bridge protocol over pre-opened binary streams."""
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("TransportBridgeServer session is already active")
        try:
            return self._serve_attached_streams(
                child_stdin,
                child_stdout,
                child_stderr,
                close_stdin_on_eof=close_stdin_on_eof,
                get_returncode=lambda: returncode,
            )
        finally:
            self._run_lock.release()

    @staticmethod
    def _reap_subprocess(proc: subprocess.Popen[bytes], terminate_timeout_s: float) -> int:
        timeout = max(0.1, float(terminate_timeout_s))
        try:
            return int(proc.wait(timeout=timeout))
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.terminate()
            try:
                return int(proc.wait(timeout=timeout))
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    proc.kill()
                return int(proc.wait())

    def run_subprocess(
        self,
        command: Sequence[str | os.PathLike[str]],
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        terminate_timeout_s: float = 5.0,
    ) -> BridgeSessionResult:
        """Spawn ``command`` with attached stdio pipes and serve bridge v1 until exit."""
        cmd = [os.fspath(part) for part in command]
        if not cmd:
            raise ValueError("command must contain at least one executable argument")
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("TransportBridgeServer session is already active")
        proc: subprocess.Popen[bytes] | None = None
        try:
            cwd_str = None if cwd is None else os.fspath(cwd)
            env_dict = None if env is None else dict(env)
            if sys.platform == "win32":
                proc = subprocess.Popen(  # noqa: S603
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd_str,
                    env=env_dict,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
                )
            else:
                proc = subprocess.Popen(  # noqa: S603
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd_str,
                    env=env_dict,
                    start_new_session=True,
                )
            if proc.stdin is None or proc.stdout is None or proc.stderr is None:
                raise RuntimeError("subprocess stdio pipes were not created")
            child_proc = proc
            return self._serve_attached_streams(
                proc.stdin,
                proc.stdout,
                proc.stderr,
                close_stdin_on_eof=True,
                get_returncode=lambda: self._reap_subprocess(child_proc, terminate_timeout_s),
            )
        finally:
            if proc is not None:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        with contextlib.suppress(Exception):
                            stream.close()
                if proc.poll() is None:
                    with contextlib.suppress(OSError):
                        self._reap_subprocess(proc, terminate_timeout_s)
            self._dispatcher.rollback()
            self._run_lock.release()


__all__ = [
    "DEFAULT_MAX_LINE_BYTES",
    "TRANSPORT_BRIDGE_VERSION",
    "VALID_BRIDGE_OPS",
    "VALID_BUS_MODES",
    "VALID_ERROR_CODES",
    "VALID_EVENT_NAMES",
    "VALID_OUTCOME_KINDS",
    "BridgeBusMode",
    "BridgeCapabilities",
    "BridgeErrorCode",
    "BridgeEvent",
    "BridgeLogRecord",
    "BridgeOutcomeKind",
    "BridgeProgressEvent",
    "BridgeProtocolError",
    "BridgeRawStderrLine",
    "BridgeResultEvent",
    "BridgeRpcDispatcher",
    "BridgeRpcReply",
    "BridgeRpcRequest",
    "BridgeSessionResult",
    "BridgeStageEvent",
    "BridgeStderrEntry",
    "TransportBridgeServer",
    "classify_bridge_outcome",
    "decode_b64",
    "encode_b64",
    "encode_cancel",
    "encode_hello",
    "encode_json_line",
    "load_transport_bridge_v1_vectors",
    "parse_child_stdout_message",
    "parse_hello_message",
    "parse_stderr_line",
    "resolve_bridge_capabilities",
]
