"""Durable SQLite WAL offline event spool for anonymous analytics.

Events built and scrubbed by the PostHog SDK are persisted to a bounded SQLite
WAL database before network transmission so telemetry and crash reports survive
offline sessions, abrupt shutdowns, and hung/blackhole sockets without blocking
the UI thread or rewriting the entire spool on each append. Events are removed
only after server acknowledgement (or bounded single-event client rejection),
and all rows plus database files are cleared immediately on telemetry opt-out.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz._analytics_http import (
    canonical_uuid,
    parse_timestamp_epoch,
    serialize_v1_json,
    to_v1_wire_event,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping

SPOOL_FILE_NAME = "telemetry_spool.db"

DEFAULT_MAX_SPOOL_BYTES = 4 * 1024 * 1024  # 4 MiB serialized payload cap
DEFAULT_MAX_SPOOL_EVENTS = 5_000
DEFAULT_MAX_EVENT_AGE_SECONDS = 30 * 24 * 3600  # 30 days TTL
MAX_SINGLE_EVENT_BYTES = 128 * 1024  # well below proxy 512 KiB limit
DEFAULT_MAX_BATCH_BYTES = 256 * 1024

_DEFAULT_PEEK_EVENTS = 50
_SQLITE_BUSY_TIMEOUT_MS = 500
_WAL_AUTOCHECKPOINT_PAGES = 200
_JOURNAL_SIZE_LIMIT_BYTES = 1024 * 1024
_DELETE_CHUNK_SIZE = 500
_CLEAR_RETRY_ATTEMPTS = 5
_CLEAR_RETRY_DELAY_SECONDS = 0.05

_SQLITE_PRIMARY_BUSY = 5
_SQLITE_PRIMARY_LOCKED = 6
_SQLITE_PRIMARY_READONLY = 8
_SQLITE_BUSY_CODES = frozenset({_SQLITE_PRIMARY_BUSY, _SQLITE_PRIMARY_LOCKED})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid TEXT NOT NULL UNIQUE,
    event_ts REAL NOT NULL,
    size_bytes INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(event_ts);
CREATE TABLE IF NOT EXISTS spool_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    event_count INTEGER NOT NULL,
    total_bytes INTEGER NOT NULL
);
INSERT OR IGNORE INTO spool_meta (id, event_count, total_bytes)
VALUES (
    1,
    (SELECT COUNT(*) FROM events),
    (SELECT COALESCE(SUM(size_bytes), 0) FROM events)
);
CREATE TRIGGER IF NOT EXISTS trg_events_insert AFTER INSERT ON events BEGIN
    UPDATE spool_meta
    SET event_count = event_count + 1,
        total_bytes = total_bytes + NEW.size_bytes
    WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_events_delete AFTER DELETE ON events BEGIN
    UPDATE spool_meta
    SET event_count = MAX(0, event_count - 1),
        total_bytes = MAX(0, total_bytes - OLD.size_bytes)
    WHERE id = 1;
END;
"""

__all__ = [
    "DEFAULT_MAX_BATCH_BYTES",
    "DEFAULT_MAX_EVENT_AGE_SECONDS",
    "DEFAULT_MAX_SPOOL_BYTES",
    "DEFAULT_MAX_SPOOL_EVENTS",
    "MAX_SINGLE_EVENT_BYTES",
    "SPOOL_FILE_NAME",
    "DiskEventSpool",
    "SpoolBusyError",
]


class SpoolBusyError(RuntimeError):
    """Raised when the SQLite spool lock is held by another writer past busy_timeout."""


def _primary_sqlite_code(exc: sqlite3.Error) -> int | None:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return code & 0xFF
    return None


def _is_sqlite_busy(exc: sqlite3.Error) -> bool:
    primary = _primary_sqlite_code(exc)
    if primary in _SQLITE_BUSY_CODES:
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _is_sqlite_moved_or_readonly(exc: sqlite3.Error) -> bool:
    if _primary_sqlite_code(exc) == _SQLITE_PRIMARY_READONLY:
        return True
    return "readonly" in str(exc).lower()


def _is_sqlite_corrupt(exc: sqlite3.Error) -> bool:
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    if _is_sqlite_busy(exc) or _is_sqlite_moved_or_readonly(exc):
        return False
    return "no such table" not in str(exc).lower()


def _chmod_private(path: Path) -> None:
    if sys.platform != "win32":
        with contextlib.suppress(OSError):
            path.chmod(0o600)


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _create_private_file_if_missing(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        _chmod_private(path)
        return
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    _chmod_private(path)


class DiskEventSpool:
    """Bounded, multi-process-safe SQLite WAL event spool on local disk."""

    def __init__(  # noqa: PLR0913
        self,
        path: Path,
        *,
        max_bytes: int = DEFAULT_MAX_SPOOL_BYTES,
        max_events: int = DEFAULT_MAX_SPOOL_EVENTS,
        max_event_age_seconds: float = DEFAULT_MAX_EVENT_AGE_SECONDS,
        max_single_event_bytes: int = MAX_SINGLE_EVENT_BYTES,
        busy_timeout_ms: int = _SQLITE_BUSY_TIMEOUT_MS,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = Path(path)
        self._wal_path = self._path.with_name(self._path.name + "-wal")
        self._shm_path = self._path.with_name(self._path.name + "-shm")
        self._max_bytes = max(1024, int(max_bytes))
        self._max_events = max(1, int(max_events))
        self._max_event_age_seconds = max(0.0, float(max_event_age_seconds))
        self._max_single_event_bytes = max(512, int(max_single_event_bytes))
        self._busy_timeout_ms = max(1, int(busy_timeout_ms))
        self._wall_clock = wall_clock

        # Strict lock order: _write_lock -> _read_lock; _epoch_lock is always a leaf lock.
        self._write_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._epoch_lock = threading.Lock()
        self._epoch = 0
        self._write_conn: sqlite3.Connection | None = None
        self._write_id: tuple[int, int] | None = None
        self._read_conn: sqlite3.Connection | None = None
        self._read_id: tuple[int, int] | None = None

    @property
    def path(self) -> Path:
        return self._path

    @property
    def epoch(self) -> int:
        with self._epoch_lock:
            return self._epoch

    def invalidate(self) -> int:
        """Increment spool epoch so in-flight appends captured before opt-out are rejected."""
        with self._epoch_lock:
            self._epoch += 1
            return self._epoch

    def _chmod_sidecars(self) -> None:
        _chmod_private(self._path)
        for sidecar in (self._wal_path, self._shm_path):
            if sidecar.exists():
                _chmod_private(sidecar)

    def _close_read_conn_locked(self) -> None:
        conn = self._read_conn
        self._read_conn = None
        self._read_id = None
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()

    def _close_write_conn_locked(self) -> None:
        conn = self._write_conn
        self._write_conn = None
        self._write_id = None
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()

    def _configure_write_conn_locked(self, conn: sqlite3.Connection) -> None:
        conn.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
        has_schema = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'spool_meta'"
            ).fetchone()
            is not None
        )
        if not has_schema:
            conn.execute("PRAGMA auto_vacuum = FULL")
        mode_row = conn.execute("PRAGMA journal_mode").fetchone()
        current_mode = str(mode_row[0]).lower() if mode_row is not None else ""
        if current_mode != "wal":
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute(f"PRAGMA wal_autocheckpoint = {_WAL_AUTOCHECKPOINT_PAGES}")
        conn.execute(f"PRAGMA journal_size_limit = {_JOURNAL_SIZE_LIMIT_BYTES}")
        if not has_schema:
            conn.executescript(_SCHEMA_SQL)

    def _open_write_conn_locked(self, *, create: bool) -> sqlite3.Connection | None:
        current_id = _file_identity(self._path)
        if self._write_conn is not None:
            if current_id is not None and current_id == self._write_id:
                return self._write_conn
            self._close_write_conn_locked()
        if current_id is None:
            if not create:
                return None
            _create_private_file_if_missing(self._path)

        conn = sqlite3.connect(
            str(self._path),
            timeout=self._busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            self._configure_write_conn_locked(conn)
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
            raise
        self._chmod_sidecars()
        self._write_conn = conn
        self._write_id = _file_identity(self._path)
        return conn

    def _open_read_conn_locked(self) -> sqlite3.Connection | None:
        current_id = _file_identity(self._path)
        if current_id is None:
            self._close_read_conn_locked()
            return None
        if self._read_conn is not None:
            if current_id == self._read_id:
                return self._read_conn
            self._close_read_conn_locked()

        conn = sqlite3.connect(
            str(self._path),
            timeout=self._busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            conn.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
            conn.execute("PRAGMA query_only = ON")
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
            raise
        self._read_conn = conn
        self._read_id = current_id
        return conn

    def _unlink_db_files_locked(self) -> None:
        for file_path in (self._path, self._wal_path, self._shm_path):
            with contextlib.suppress(OSError):
                if file_path.is_file():
                    file_path.unlink()

    def _recover_corrupt_db(self) -> None:
        with self._write_lock, self._read_lock:
            self._close_read_conn_locked()
            self._close_write_conn_locked()
            self._unlink_db_files_locked()

    def _enforce_caps_locked(self, conn: sqlite3.Connection) -> None:
        row = conn.execute(
            "SELECT event_count, total_bytes FROM spool_meta WHERE id = 1"
        ).fetchone()
        if row is None:
            return
        event_count, total_bytes = int(row[0]), int(row[1])
        if event_count > self._max_events:
            excess = event_count - self._max_events
            conn.execute(
                "DELETE FROM events WHERE seq IN (SELECT seq FROM events ORDER BY seq ASC LIMIT ?)",
                (excess,),
            )
            row = conn.execute(
                "SELECT event_count, total_bytes FROM spool_meta WHERE id = 1"
            ).fetchone()
            if row is None:
                return
            event_count, total_bytes = int(row[0]), int(row[1])

        while total_bytes > self._max_bytes and event_count > 1:
            candidates = conn.execute(
                "SELECT seq, size_bytes FROM events ORDER BY seq ASC LIMIT 128"
            ).fetchall()
            if not candidates:
                break
            cutoff_seq = -1
            dropped_bytes = 0
            dropped_count = 0
            for seq, item_bytes in candidates:
                if event_count - dropped_count <= 1:
                    break
                cutoff_seq = int(seq)
                dropped_bytes += int(item_bytes)
                dropped_count += 1
                if total_bytes - dropped_bytes <= self._max_bytes:
                    break
            if cutoff_seq < 0:
                break
            conn.execute("DELETE FROM events WHERE seq <= ?", (cutoff_seq,))
            event_count -= dropped_count
            total_bytes -= dropped_bytes

    def _insert_event_locked(
        self,
        *,
        event_uuid: str,
        event_ts: float,
        size_bytes: int,
        payload: str,
    ) -> None:
        conn = self._open_write_conn_locked(create=True)
        if conn is None:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT OR IGNORE INTO events (uuid, event_ts, size_bytes, payload) "
                "VALUES (?, ?, ?, ?)",
                (event_uuid, event_ts, size_bytes, payload),
            )
            self._enforce_caps_locked(conn)
            conn.execute("COMMIT")
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise
        self._chmod_sidecars()

    def _prepare_event_record(
        self,
        event: Mapping[str, Any],
    ) -> tuple[str, float, int, str] | None:
        wire = to_v1_wire_event(event)
        if wire is None:
            return None
        try:
            payload = serialize_v1_json(wire)
        except (TypeError, ValueError):
            return None
        size_bytes = len(payload.encode("utf-8"))
        if size_bytes > self._max_single_event_bytes or size_bytes > self._max_bytes:
            return None
        event_ts = parse_timestamp_epoch(wire.get("timestamp"))
        if event_ts is None:
            event_ts = self._wall_clock()
        return str(wire["uuid"]), event_ts, size_bytes, payload

    def _try_append_once(
        self,
        record: tuple[str, float, int, str],
        *,
        expected_epoch: int | None,
        allow_retry: bool,
    ) -> str:
        """Return ``'ok'``, ``'fail'``, ``'reopen'``, or ``'corrupt'``."""
        event_uuid, event_ts, size_bytes, payload = record
        with self._write_lock:
            with self._epoch_lock:
                if expected_epoch is not None and expected_epoch != self._epoch:
                    return "fail"
            try:
                self._insert_event_locked(
                    event_uuid=event_uuid,
                    event_ts=event_ts,
                    size_bytes=size_bytes,
                    payload=payload,
                )
            except sqlite3.Error as exc:
                status = "fail"
                if allow_retry and not _is_sqlite_busy(exc):
                    if _is_sqlite_moved_or_readonly(exc):
                        self._close_write_conn_locked()
                        status = "reopen"
                    elif _is_sqlite_corrupt(exc):
                        status = "corrupt"
                return status
            except OSError:
                return "fail"
            else:
                return "ok"

    def append(
        self,
        event: Mapping[str, Any],
        *,
        expected_epoch: int | None = None,
    ) -> bool:
        """Persist a single event in O(log N) time, enforcing size and count limits."""
        record = self._prepare_event_record(event)
        if record is None:
            return False
        for attempt in range(2):
            status = self._try_append_once(
                record,
                expected_epoch=expected_epoch,
                allow_retry=attempt == 0,
            )
            if status == "ok":
                return True
            if status == "corrupt":
                self._recover_corrupt_db()
                continue
            if status == "reopen":
                continue
            return False
        return False

    def _purge_expired(self, cutoff: float) -> None:
        with self._write_lock:
            try:
                conn = self._open_write_conn_locked(create=False)
                if conn is None:
                    return
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute("DELETE FROM events WHERE event_ts < ?", (cutoff,))
                    conn.execute("COMMIT")
                except Exception:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    raise
            except sqlite3.Error as exc:
                if _is_sqlite_busy(exc):
                    raise SpoolBusyError("analytics spool is busy during TTL cleanup") from exc
                if _is_sqlite_moved_or_readonly(exc):
                    self._close_write_conn_locked()

    def _delete_corrupt_rows(self, uuids: list[str]) -> None:
        if not uuids:
            return
        with self._write_lock:
            try:
                conn = self._open_write_conn_locked(create=False)
                if conn is None:
                    return
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for idx in range(0, len(uuids), _DELETE_CHUNK_SIZE):
                        chunk = uuids[idx : idx + _DELETE_CHUNK_SIZE]
                        placeholders = ",".join("?" for _ in chunk)
                        conn.execute(
                            f"DELETE FROM events WHERE uuid IN ({placeholders})",  # noqa: S608
                            chunk,
                        )
                    conn.execute("COMMIT")
                except Exception:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    raise
            except sqlite3.Error as exc:
                if _is_sqlite_busy(exc):
                    raise SpoolBusyError("analytics spool is busy removing invalid rows") from exc

    def _read_candidate_rows(
        self,
        *,
        limit_events: int,
        cutoff: float | None,
    ) -> tuple[bool, list[tuple[str, int, str]]]:
        """Return ``(has_expired, rows)`` using only the read connection."""
        with self._read_lock:
            try:
                conn = self._open_read_conn_locked()
                if conn is None:
                    return False, []
                if (
                    cutoff is not None
                    and conn.execute(
                        "SELECT 1 FROM events WHERE event_ts < ? LIMIT 1",
                        (cutoff,),
                    ).fetchone()
                    is not None
                ):
                    return True, []
                raw_rows = conn.execute(
                    "SELECT uuid, size_bytes, payload FROM events ORDER BY seq ASC LIMIT ?",
                    (limit_events,),
                ).fetchall()
                return False, [(str(r[0]), int(r[1]), str(r[2])) for r in raw_rows]
            except sqlite3.Error as exc:
                if _is_sqlite_busy(exc):
                    raise SpoolBusyError("analytics spool is busy during peek_batch") from exc
                if "no such table" in str(exc).lower():
                    return False, []
                if _is_sqlite_corrupt(exc):
                    raise
                return False, []

    @staticmethod
    def _decode_batch_rows(
        rows: list[tuple[str, int, str]],
        *,
        limit_events: int,
        limit_bytes: int,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        batch: list[dict[str, Any]] = []
        bad_uuids: list[str] = []
        running_bytes = 0
        for row_uuid, row_size, raw_payload in rows:
            try:
                parsed = json.loads(raw_payload)
            except (ValueError, TypeError):
                bad_uuids.append(row_uuid)
                continue
            if not isinstance(parsed, dict):
                bad_uuids.append(row_uuid)
                continue
            if batch and running_bytes + row_size > limit_bytes:
                break
            batch.append(parsed)
            running_bytes += row_size
            if len(batch) >= limit_events:
                break
        return batch, bad_uuids

    def peek_batch(
        self,
        *,
        max_events: int = _DEFAULT_PEEK_EVENTS,
        max_bytes: int = DEFAULT_MAX_BATCH_BYTES,
    ) -> list[dict[str, Any]]:
        """Return the oldest valid batch without removing it from disk."""
        limit_events = max(1, int(max_events))
        limit_bytes = max(1024, int(max_bytes))
        cutoff = (
            self._wall_clock() - self._max_event_age_seconds
            if self._max_event_age_seconds > 0
            else None
        )

        for _ in range(2):
            try:
                has_expired, rows = self._read_candidate_rows(
                    limit_events=limit_events,
                    cutoff=cutoff,
                )
            except sqlite3.DatabaseError:
                self._recover_corrupt_db()
                return []
            if has_expired and cutoff is not None:
                self._purge_expired(cutoff)
                continue

            batch, bad_uuids = self._decode_batch_rows(
                rows,
                limit_events=limit_events,
                limit_bytes=limit_bytes,
            )
            if bad_uuids:
                self._delete_corrupt_rows(bad_uuids)
                if not batch:
                    continue
            return batch
        return []

    def _delete_acked_uuids_locked(self, ack_list: list[str]) -> int:
        conn = self._open_write_conn_locked(create=False)
        if conn is None:
            return 0
        conn.execute("BEGIN IMMEDIATE")
        try:
            for idx in range(0, len(ack_list), _DELETE_CHUNK_SIZE):
                chunk = ack_list[idx : idx + _DELETE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM events WHERE uuid IN ({placeholders})",  # noqa: S608
                    chunk,
                )
            row = conn.execute("SELECT event_count FROM spool_meta WHERE id = 1").fetchone()
            remaining = int(row[0]) if row is not None else 0
            conn.execute("COMMIT")
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise
        if remaining == 0:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return remaining

    def acknowledge(self, uuids: Collection[str]) -> int:
        """Remove acknowledged event UUIDs from disk and return remaining event count."""
        ack_list = sorted({c for u in uuids if (c := canonical_uuid(u)) is not None})
        if not ack_list:
            return self.pending_count()

        with self._write_lock:
            try:
                remaining = self._delete_acked_uuids_locked(ack_list)
            except sqlite3.Error as exc:
                if _is_sqlite_busy(exc):
                    raise SpoolBusyError("analytics spool is busy during acknowledge") from exc
                if _is_sqlite_moved_or_readonly(exc):
                    self._close_write_conn_locked()
                    return 0
                if not _is_sqlite_corrupt(exc):
                    return 0
            else:
                return remaining
        self._recover_corrupt_db()
        return 0

    def has_pending(self) -> bool:
        if not self._path.is_file():
            return False
        with self._read_lock:
            try:
                conn = self._open_read_conn_locked()
                if conn is None:
                    return False
                return conn.execute("SELECT 1 FROM events LIMIT 1").fetchone() is not None
            except sqlite3.Error as exc:
                return _is_sqlite_busy(exc)

    def _read_meta_totals(self) -> tuple[int, int]:
        cutoff = (
            self._wall_clock() - self._max_event_age_seconds
            if self._max_event_age_seconds > 0
            else None
        )
        for _ in range(2):
            has_expired = False
            corrupt = False
            with self._read_lock:
                try:
                    conn = self._open_read_conn_locked()
                    if conn is None:
                        return 0, 0
                    if (
                        cutoff is not None
                        and conn.execute(
                            "SELECT 1 FROM events WHERE event_ts < ? LIMIT 1",
                            (cutoff,),
                        ).fetchone()
                        is not None
                    ):
                        has_expired = True
                    else:
                        row = conn.execute(
                            "SELECT event_count, total_bytes FROM spool_meta WHERE id = 1"
                        ).fetchone()
                        return (int(row[0]), int(row[1])) if row is not None else (0, 0)
                except sqlite3.Error as exc:
                    if _is_sqlite_busy(exc):
                        raise SpoolBusyError(
                            "analytics spool is busy reading pending count"
                        ) from exc
                    if "no such table" in str(exc).lower():
                        return 0, 0
                    if _is_sqlite_corrupt(exc):
                        corrupt = True
                    else:
                        return 0, 0
            if corrupt:
                self._recover_corrupt_db()
                return 0, 0
            if has_expired and cutoff is not None:
                self._purge_expired(cutoff)
        return 0, 0

    def pending_count(self) -> int:
        count, _total_bytes = self._read_meta_totals()
        return count

    def pending_bytes(self) -> int:
        _count, total_bytes = self._read_meta_totals()
        return total_bytes

    def clear(self) -> None:
        """Delete all spooled rows and best-effort remove DB files (used on opt-out)."""
        self.invalidate()
        with self._write_lock, self._read_lock:
            self._close_read_conn_locked()
            any_file = any(p.exists() for p in (self._path, self._wal_path, self._shm_path))
            if not any_file:
                self._close_write_conn_locked()
                return
            if self._path.is_file():
                for attempt in range(_CLEAR_RETRY_ATTEMPTS):
                    try:
                        conn = self._open_write_conn_locked(create=False)
                        if conn is None:
                            break
                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            conn.execute("DELETE FROM events")
                            conn.execute(
                                "UPDATE spool_meta SET event_count = 0, total_bytes = 0 "
                                "WHERE id = 1"
                            )
                            conn.execute("COMMIT")
                        except Exception:
                            with contextlib.suppress(sqlite3.Error):
                                conn.execute("ROLLBACK")
                            raise
                        with contextlib.suppress(sqlite3.Error):
                            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        break
                    except sqlite3.Error as exc:
                        if _is_sqlite_busy(exc) and attempt + 1 < _CLEAR_RETRY_ATTEMPTS:
                            time.sleep(_CLEAR_RETRY_DELAY_SECONDS)
                            continue
                        break
            self._close_write_conn_locked()
            self._unlink_db_files_locked()

    def close(self) -> None:
        """Close open SQLite connections without deleting persisted events."""
        with self._write_lock, self._read_lock:
            self._close_read_conn_locked()
            self._close_write_conn_locked()
