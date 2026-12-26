"""Thread-safe newline-delimited JSON-RPC 2.0 client over subprocess stdio."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from nulz.agent.cli_discovery import terminate_process_tree
from nulz.agent.engine import EngineError

if TYPE_CHECKING:
    import subprocess

_logger = logging.getLogger(__name__)

NotificationHandler = Callable[[str, dict[str, Any]], None]
ServerRequestHandler = Callable[[str, dict[str, Any]], Any]


class StdioJsonRpcClient:
    """Bidirectional NDJSON JSON-RPC 2.0 client for CLI app-server and ACP subprocesses."""

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        *,
        on_notification: NotificationHandler | None = None,
        on_server_request: ServerRequestHandler | None = None,
        name: str = "cli-rpc",
    ) -> None:
        self.proc = proc
        self._on_notification = on_notification
        self._on_server_request = on_server_request
        self._name = name
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int | str, Future[Any]] = {}
        self._stderr_lines: deque[str] = deque(maxlen=200)
        self._last_activity = time.monotonic()
        self._closed = False
        self._eof_event = threading.Event()

        self._stdout_thread = threading.Thread(
            target=self._read_stdout,
            daemon=True,
            name=f"{name}-stdout",
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr,
            daemon=True,
            name=f"{name}-stderr",
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    @property
    def alive(self) -> bool:
        return not self._closed and self.proc.poll() is None

    @property
    def last_activity(self) -> float:
        return self._last_activity

    def touch_activity(self) -> None:
        self._last_activity = time.monotonic()

    def stderr_tail(self, limit: int = 20) -> str:
        lines = list(self._stderr_lines)[-limit:]
        return "\n".join(lines).strip()

    def set_handlers(
        self,
        *,
        on_notification: NotificationHandler | None = None,
        on_server_request: ServerRequestHandler | None = None,
    ) -> None:
        self._on_notification = on_notification
        self._on_server_request = on_server_request

    def _send_raw(self, payload: dict[str, Any]) -> None:
        if self._closed or self.proc.stdin is None or self.proc.poll() is not None:
            raise EngineError(f"{self._name} subprocess is not running.")
        line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        with self._write_lock:
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
            except OSError as error:
                raise EngineError(f"Failed writing to {self._name}: {error}") from error

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send_raw(msg)

    def request_async(
        self,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[int, Future[Any]]:
        with self._pending_lock:
            req_id = self._next_id
            self._next_id += 1
            fut: Future[Any] = Future()
            self._pending[req_id] = fut
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send_raw(msg)
        except Exception as error:  # noqa: BLE001
            with self._pending_lock:
                self._pending.pop(req_id, None)
            fut.set_exception(error)
        return req_id, fut

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 30.0,
    ) -> Any:  # noqa: ANN401
        req_id, fut = self.request_async(method, params)
        try:
            return fut.result(timeout=timeout_s)
        except FutureTimeoutError as error:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise EngineError(
                f"{self._name} timed out after {timeout_s:.1f}s waiting for {method!r}."
            ) from error

    def wait_with_idle_watchdog(
        self,
        future: Future[Any],
        *,
        idle_timeout_s: float = 300.0,
        is_waiting_for_user: Callable[[], bool] = lambda: False,
        cancel_event: threading.Event | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> Any:  # noqa: ANN401
        """Wait for ``future`` while enforcing an idle watchdog that pauses during user prompts."""
        self.touch_activity()
        while True:
            if future.done():
                return future.result()
            if (cancel_event is not None and cancel_event.is_set()) or (
                is_cancelled is not None and is_cancelled()
            ):
                raise EngineError("Cancelled by operator")
            if is_waiting_for_user():
                self.touch_activity()
            elif time.monotonic() - self._last_activity > idle_timeout_s:
                raise EngineError(
                    f"{self._name} idle timeout after {idle_timeout_s:.0f}s without activity."
                )
            try:
                return future.result(timeout=0.1)
            except FutureTimeoutError:
                continue

    def _read_stdout(self) -> None:
        stream = self.proc.stdout
        if stream is None:
            self._fail_all("stdout unavailable")
            return
        try:
            for raw_line in stream:
                self.touch_activity()
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                self._dispatch(msg)
        finally:
            self._eof_event.set()
            tail = self.stderr_tail(10)
            detail = f"{self._name} exited (code={self.proc.poll()})"
            if tail:
                detail += f": {tail}"
            self._fail_all(detail)

    def _read_stderr(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        for raw_line in stream:
            line = raw_line.decode("utf-8", errors="replace").rstrip()
            if line:
                self._stderr_lines.append(line)

    def _dispatch(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        method = msg.get("method")

        if method is None and has_id:
            req_id = msg["id"]
            with self._pending_lock:
                fut = self._pending.pop(req_id, None)
            if fut is not None and not fut.done():
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    err_msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    fut.set_exception(EngineError(str(err_msg)))
                else:
                    fut.set_result(msg.get("result"))
            return

        if isinstance(method, str) and has_id:
            req_id = msg["id"]
            raw_params = msg.get("params")
            params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
            threading.Thread(
                target=self._handle_server_request,
                args=(req_id, method, params),
                daemon=True,
                name=f"{self._name}-srvreq",
            ).start()
            return

        if isinstance(method, str):
            raw_params = msg.get("params")
            params = raw_params if isinstance(raw_params, dict) else {}
            handler = self._on_notification
            if handler is not None:
                try:
                    handler(method, params)
                except Exception:
                    _logger.debug(
                        "Ignoring JSON-RPC notification handler error for %s",
                        method,
                        exc_info=True,
                    )

    def _handle_server_request(
        self,
        req_id: Any,  # noqa: ANN401
        method: str,
        params: dict[str, Any],
    ) -> None:
        handler = self._on_server_request
        try:
            result = handler(method, params) if handler is not None else {}
            self._send_raw({"jsonrpc": "2.0", "id": req_id, "result": result})
        except Exception as error:  # noqa: BLE001
            try:
                self._send_raw(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": str(error)},
                    }
                )
            except Exception:
                _logger.debug("Failed sending JSON-RPC error response", exc_info=True)

    def _fail_all(self, detail: str) -> None:
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(EngineError(detail))

    def close(self) -> None:
        self._closed = True
        with suppress(OSError):
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        terminate_process_tree(self.proc)
        self._fail_all(f"{self._name} closed")
