"""Toolkit-free unit and integration tests for durable SQLite WAL telemetry spooling."""

from __future__ import annotations

import gzip
import http.server
import json
import socket
import sqlite3
import stat
import sys
import threading
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import requests

from nulz import analytics
from nulz._analytics_http import (
    BatchSendOutcome,
    _SystemTrustHTTPAdapter,
    create_capture_session,
    send_v1_batch,
    serialize_v1_json,
    to_v1_wire_event,
)
from nulz._analytics_spool import DiskEventSpool, SpoolBusyError
from nulz._analytics_worker import (
    DEFAULT_BATCH_PACING_SECONDS,
    DEFAULT_FLUSH_AT,
    SpoolWorker,
)

if TYPE_CHECKING:
    from pathlib import Path


def _raise_error(exc: BaseException) -> None:
    raise exc


def _make_event(
    name: str = "probe",
    *,
    event_uuid: str | None = None,
    distinct_id: str = "anon-install-1",
    timestamp: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ts = timestamp or datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    props: dict[str, Any] = {
        "$process_person_profile": False,
        "$geoip_disable": True,
        **(extra or {}),
    }
    return {
        "event": name,
        "uuid": event_uuid or str(uuid.uuid4()),
        "distinct_id": distinct_id,
        "timestamp": ts,
        "properties": props,
    }


def _start_capture_server(
    handler_fn: Any,
    *,
    http_version: str = "HTTP/1.1",
) -> tuple[http.server.ThreadingHTTPServer, str, threading.Thread, list[int]]:
    connection_count = [0]

    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = http_version

        def setup(self) -> None:
            connection_count[0] += 1
            super().setup()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            status, resp_headers, body = handler_fn(self.path, self.headers, raw)
            self.send_response(status)
            has_len = any(k.lower() == "content-length" for k in resp_headers)
            for key, value in resp_headers.items():
                self.send_header(key, value)
            if not has_len:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", thread, connection_count


def test_to_v1_wire_event_and_datetime_nan_serialization() -> None:
    raw = {
        "event": "rom_saved",
        "uuid": "550E8400-E29B-41D4-A716-446655440000",
        "distinct_id": "install-1",
        "timestamp": "2026-10-15T12:30:00Z",
        "properties": {
            "$process_person_profile": False,
            "$session_id": "sess-1",
            "tables_modified_count": 3,
            "when": datetime(2026, 10, 15, 12, 30, tzinfo=UTC),
            "day": date(2026, 10, 15),
            "ref_id": uuid.UUID("11111111-2222-3333-4444-555555555555"),
            "nan_val": float("nan"),
            "inf_val": float("inf"),
            "neg_inf": float("-inf"),
        },
    }
    wire = to_v1_wire_event(raw)
    assert wire is not None
    assert wire["event"] == "rom_saved"
    assert wire["uuid"] == "550e8400-e29b-41d4-a716-446655440000"
    assert wire["timestamp"] == "2026-10-15T12:30:00.000000Z"
    assert wire["session_id"] == "sess-1"
    assert wire["options"]["process_person_profile"] is False
    assert "$process_person_profile" not in wire["properties"]
    assert "$session_id" not in wire["properties"]
    assert wire["properties"]["$geoip_disable"] is True
    assert wire["properties"]["tables_modified_count"] == 3

    encoded = serialize_v1_json(wire)
    decoded = json.loads(encoded)
    assert decoded["properties"]["when"] == "2026-10-15T12:30:00+00:00"
    assert decoded["properties"]["day"] == "2026-10-15"
    assert decoded["properties"]["ref_id"] == "11111111-2222-3333-4444-555555555555"
    assert decoded["properties"]["nan_val"] is None
    assert decoded["properties"]["inf_val"] is None
    assert decoded["properties"]["neg_inf"] is None

    assert to_v1_wire_event({"event": "", "distinct_id": "x"}) is None
    assert to_v1_wire_event({"event": "ok", "distinct_id": ""}) is None


def test_disk_spool_persistence_dedup_corruption_ttl_caps_and_wal(tmp_path: Path) -> None:
    spool_file = tmp_path / "telemetry_spool.db"
    now = [1_760_000_000.0]

    spool = DiskEventSpool(
        spool_file,
        max_bytes=64 * 1024,
        max_events=5,
        max_event_age_seconds=3600.0,
        max_single_event_bytes=1024,
        wall_clock=lambda: now[0],
    )
    try:
        # Clearing a nonexistent spool creates no stray files.
        spool.clear()
        assert not spool_file.exists()

        # Oversized single event is rejected cleanly without creating a DB.
        assert spool.append(_make_event("huge", extra={"blob": "x" * 2048})) is False
        assert not spool_file.exists()

        fresh_ts = datetime.fromtimestamp(now[0] - 60, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        stale_ts = datetime.fromtimestamp(now[0] - 7200, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        dup_uuid = str(uuid.uuid4())
        assert spool.append(_make_event("stale", timestamp=stale_ts)) is True
        assert spool.append(_make_event("first", event_uuid=dup_uuid, timestamp=fresh_ts)) is True
        assert spool.append(_make_event("dup", event_uuid=dup_uuid, timestamp=fresh_ts)) is True

        if sys.platform != "win32":
            mode = stat.S_IMODE(spool_file.stat().st_mode)
            assert mode == 0o600

        # Inject a corrupted payload row directly into SQLite to test per-row recovery.
        raw_conn = sqlite3.connect(str(spool_file))
        try:
            assert raw_conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            raw_conn.execute(
                "INSERT INTO events (uuid, event_ts, size_bytes, payload) VALUES (?, ?, ?, ?)",
                (str(uuid.uuid4()), now[0] - 10, 12, "{truncated!!"),
            )
            raw_conn.commit()
        finally:
            raw_conn.close()
    finally:
        spool.close()

    # Re-open from a brand-new spool instance (simulating process restart).
    reopened = DiskEventSpool(
        spool_file,
        max_bytes=64 * 1024,
        max_events=5,
        max_event_age_seconds=3600.0,
        wall_clock=lambda: now[0],
    )
    try:
        batch = reopened.peek_batch(max_events=10)
        assert [item["event"] for item in batch] == ["first"]

        # Append 6 more events -> max_events=5 evicts oldest FIFO in O(log N).
        for idx in range(6):
            assert reopened.append(_make_event(f"ev-{idx}", timestamp=fresh_ts)) is True
        remaining = reopened.peek_batch(max_events=20)
        assert [item["event"] for item in remaining] == ["ev-1", "ev-2", "ev-3", "ev-4", "ev-5"]

        # Acknowledge middle two events while preserving the rest.
        acked_ids = [remaining[1]["uuid"], remaining[2]["uuid"]]
        assert reopened.acknowledge(acked_ids) == 3
        after_ack = reopened.peek_batch(max_events=20)
        assert [item["event"] for item in after_ack] == ["ev-1", "ev-4", "ev-5"]

        # Acknowledge all remaining -> spool is empty cleanly.
        assert reopened.acknowledge([item["uuid"] for item in after_ack]) == 0
        assert reopened.has_pending() is False
        assert reopened.pending_count() == 0
    finally:
        reopened.close()

    # Verify strict byte cap eviction.
    byte_spool = DiskEventSpool(
        tmp_path / "byte_cap.db",
        max_bytes=1200,
        max_events=100,
        wall_clock=lambda: now[0],
    )
    try:
        for idx in range(12):
            ev = _make_event(f"b-{idx}", timestamp=fresh_ts, extra={"p": "a" * 160})
            assert byte_spool.append(ev)
        assert byte_spool.pending_bytes() <= 1200
        kept = byte_spool.peek_batch(max_events=50)
        assert kept
        assert kept[-1]["event"] == "b-11"
        assert kept[0]["event"] != "b-0"
    finally:
        byte_spool.close()

    # Verify full corrupt non-SQLite database file recovery.
    corrupt_path = tmp_path / "corrupt.db"
    corrupt_path.write_bytes(b"corrupted-not-sqlite-header" * 32)
    recovered = DiskEventSpool(corrupt_path, wall_clock=lambda: now[0])
    try:
        assert recovered.peek_batch() == []
        assert recovered.append(_make_event("after-recover", timestamp=fresh_ts)) is True
        assert [ev["event"] for ev in recovered.peek_batch()] == ["after-recover"]
    finally:
        recovered.close()


def test_disk_spool_handles_high_volume_at_cap_without_quadratic_slowdown(tmp_path: Path) -> None:
    spool = DiskEventSpool(
        tmp_path / "perf.db",
        max_bytes=4 * 1024 * 1024,
        max_events=500,
    )
    try:
        for idx in range(500):
            assert spool.append(_make_event("fill", extra={"i": idx, "pad": "x" * 200})) is True
        # Appending 100 more events at the exact cap must remain sub-second total.
        t0 = time.monotonic()
        for idx in range(100):
            assert spool.append(_make_event("churn", extra={"i": idx, "pad": "y" * 200})) is True
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5
        assert spool.pending_count() == 500
    finally:
        spool.close()


def test_send_v1_batch_handles_gzip_verdicts_captive_portal_415_split_and_redirects() -> None:
    received: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    mode = ["partial"]

    canned: dict[str, tuple[int, dict[str, str], bytes]] = {
        "captive_html": (
            200,
            {"Content-Type": "text/html"},
            b"<html><body>Wi-Fi Login</body></html>",
        ),
        "captive_json_no_results": (
            200,
            {"Content-Type": "application/json"},
            b'{"status":"login_required"}',
        ),
        "captive_json_bad_results": (
            200,
            {"Content-Type": "application/json"},
            b'{"results":["not-a-dict"]}',
        ),
        "unsupported_media": (
            415,
            {"Content-Type": "application/json"},
            b'{"error":"unsupported_media"}',
        ),
        "rate_limited": (429, {"Retry-After": "45"}, b'{"error":"rate_limited"}'),
        "too_large": (413, {"Content-Type": "application/json"}, b'{"error":"too_large"}'),
        "cross_origin_redirect": (307, {"Location": "https://evil.example/steal"}, b""),
    }

    def _handle(path: str, headers: Any, raw: bytes) -> tuple[int, dict[str, str], bytes]:
        if mode[0] in canned:
            return canned[mode[0]]
        if mode[0] == "same_origin_redirect" and path == "/i/v1/analytics/events":
            return 307, {"Location": "/i/v1/analytics/events/v2"}, b""
        payload = json.loads(raw.decode("utf-8"))
        received.append((path, dict(headers.items()), payload))
        uuids = [item["uuid"] for item in payload["batch"]]
        if mode[0] == "partial":
            results = {
                uuids[0]: {"result": "ok"},
                uuids[1]: {"result": "drop", "details": "duplicate_event_uuid"},
                uuids[2]: {"result": "retry", "details": "temp_error"},
            }
            return (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"results": results}).encode(),
            )
        return (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"results": {uid: {"result": "ok"} for uid in uuids}}).encode(),
        )

    server, base_url, _thread, _conns = _start_capture_server(_handle)
    session = create_capture_session()
    try:
        ev1, ev2, ev3 = _make_event("a"), _make_event("b"), _make_event("c")
        batch = [to_v1_wire_event(ev) for ev in (ev1, ev2, ev3)]
        wire_batch = [item for item in batch if item is not None]

        out = send_v1_batch(
            base_url, "phc_unit_key", wire_batch, timeout_seconds=2.0, session=session
        )
        assert out.acked_uuids == frozenset({ev1["uuid"], ev2["uuid"]})
        assert out.dropped_uuids == frozenset()
        assert out.retryable_failure is True
        assert len(received) == 1
        req_path, req_headers, req_body = received[0]
        assert req_path == "/i/v1/analytics/events"
        assert req_headers.get("Authorization") == "Bearer phc_unit_key"
        assert req_headers.get("Content-Encoding") == "gzip"
        assert "created_at" in req_body
        assert [item["event"] for item in req_body["batch"]] == ["a", "b", "c"]

        for bad_mode in ("captive_html", "captive_json_no_results", "captive_json_bad_results"):
            mode[0] = bad_mode
            cp_out = send_v1_batch(
                base_url, "phc_unit_key", wire_batch, timeout_seconds=2.0, session=session
            )
            assert cp_out.acked_uuids == frozenset()
            assert cp_out.dropped_uuids == frozenset()
            assert cp_out.retryable_failure is True

        mode[0] = "unsupported_media"
        um_out = send_v1_batch(
            base_url, "phc_unit_key", wire_batch, timeout_seconds=2.0, session=session
        )
        assert um_out.acked_uuids == frozenset()
        assert um_out.dropped_uuids == frozenset()
        assert um_out.split_batch is False
        assert um_out.retryable_failure is True

        mode[0] = "rate_limited"
        rl_out = send_v1_batch(
            base_url, "phc_unit_key", wire_batch, timeout_seconds=2.0, session=session
        )
        assert rl_out.acked_uuids == frozenset()
        assert rl_out.retryable_failure is True
        assert rl_out.retry_after_seconds == 45.0

        mode[0] = "too_large"
        split_out = send_v1_batch(
            base_url, "phc_unit_key", wire_batch, timeout_seconds=2.0, session=session
        )
        assert split_out.split_batch is True
        assert split_out.acked_uuids == frozenset()
        assert split_out.dropped_uuids == frozenset()
        single_out = send_v1_batch(
            base_url, "phc_unit_key", [wire_batch[0]], timeout_seconds=2.0, session=session
        )
        assert single_out.acked_uuids == frozenset()
        assert single_out.dropped_uuids == frozenset({wire_batch[0]["uuid"]})
        assert single_out.retryable_failure is False

        mode[0] = "cross_origin_redirect"
        redir_out = send_v1_batch(
            base_url, "phc_unit_key", [wire_batch[0]], timeout_seconds=2.0, session=session
        )
        assert redir_out.acked_uuids == frozenset()
        assert redir_out.retryable_failure is True

        mode[0] = "same_origin_redirect"
        ok_redir = send_v1_batch(
            base_url, "phc_unit_key", [wire_batch[0]], timeout_seconds=2.0, session=session
        )
        assert ok_redir.acked_uuids == frozenset({wire_batch[0]["uuid"]})
        assert ok_redir.retryable_failure is False
        assert received[-1][0] == "/i/v1/analytics/events/v2"
    finally:
        session.close()
        server.shutdown()
        server.server_close()


def test_capture_session_keep_alive_env_proxy_and_trust_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _ok_handler(_path: str, _headers: Any, raw: bytes) -> tuple[int, dict[str, str], bytes]:
        payload = json.loads(raw.decode("utf-8"))
        results = {item["uuid"]: {"result": "ok"} for item in payload["batch"]}
        return 200, {"Content-Type": "application/json"}, json.dumps({"results": results}).encode()

    server, base_url, _thread, conns = _start_capture_server(_ok_handler)
    session = create_capture_session()
    try:
        ev1 = to_v1_wire_event(_make_event("ka-1"))
        ev2 = to_v1_wire_event(_make_event("ka-2"))
        assert ev1 is not None
        assert ev2 is not None
        assert send_v1_batch(base_url, "phc_ka", [ev1], session=session).acked_uuids == frozenset(
            {ev1["uuid"]}
        )
        assert send_v1_batch(base_url, "phc_ka", [ev2], session=session).acked_uuids == frozenset(
            {ev2["uuid"]}
        )
        # Keep-alive reuses a single TCP connection across consecutive requests.
        assert conns[0] == 1
    finally:
        session.close()
        server.shutdown()
        server.server_close()

    # Verify HTTP_PROXY environment support through requests.Session.
    proxy_paths: list[str] = []

    def _proxy_handler(path: str, _headers: Any, raw: bytes) -> tuple[int, dict[str, str], bytes]:
        proxy_paths.append(path)
        payload = json.loads(raw.decode("utf-8"))
        results = {item["uuid"]: {"result": "ok"} for item in payload["batch"]}
        return 200, {"Content-Type": "application/json"}, json.dumps({"results": results}).encode()

    proxy_srv, proxy_url, _pthread, _pconns = _start_capture_server(_proxy_handler)
    monkeypatch.setenv("HTTP_PROXY", proxy_url)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    proxy_session = create_capture_session()
    try:
        ev_p = to_v1_wire_event(_make_event("via-proxy"))
        assert ev_p is not None
        out = send_v1_batch(
            "http://ingest.example.invalid",
            "phc_proxy",
            [ev_p],
            timeout_seconds=2.0,
            session=proxy_session,
        )
        assert out.acked_uuids == frozenset({ev_p["uuid"]})
        assert proxy_paths == ["http://ingest.example.invalid/i/v1/analytics/events"]
    finally:
        proxy_session.close()
        proxy_srv.shutdown()
        proxy_srv.server_close()

    # Verify OS SSLContext is used for default verify=True, while explicit CA paths stay intact.
    adapter = _SystemTrustHTTPAdapter()
    req = requests.Request("POST", "https://ingest.nulz.org/i/v1/analytics/events").prepare()
    _host_default, kwargs_default = adapter.build_connection_pool_key_attributes(req, True)
    assert "ssl_context" in kwargs_default
    _host_custom, kwargs_custom = adapter.build_connection_pool_key_attributes(
        req, "/custom/corporate-ca.pem"
    )
    assert "ssl_context" not in kwargs_custom
    assert kwargs_custom["ca_certs"] == "/custom/corporate-ca.pem"


def test_spool_worker_defaults_reconnect_poison_split_415_and_client_drop_breaker(
    tmp_path: Path,
) -> None:
    # Defaults stay aligned with ingest.nulz.org rate=60r/m, burst=60.
    assert DEFAULT_FLUSH_AT >= 50
    assert DEFAULT_BATCH_PACING_SECONDS >= 1.0

    # 1) Offline reconnect + single poison event isolated and dropped while good events succeed.
    spool = DiskEventSpool(tmp_path / "spool.db")
    poison_uuid = str(uuid.uuid4())
    good_a = _make_event("good-a")
    poison = _make_event("poison", event_uuid=poison_uuid)
    good_b = _make_event("good-b")
    for ev in (good_a, poison, good_b):
        assert spool.append(ev) is True

    online = threading.Event()
    delivered: list[str] = []
    attempts = [0]

    def _sender(batch: list[dict[str, Any]]) -> BatchSendOutcome:
        attempts[0] += 1
        if not online.is_set():
            return BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True)
        if any(item["uuid"] == poison_uuid for item in batch):
            if len(batch) > 1:
                return BatchSendOutcome(
                    acked_uuids=frozenset(),
                    retryable_failure=False,
                    split_batch=True,
                )
            return BatchSendOutcome(
                acked_uuids=frozenset(),
                retryable_failure=False,
                dropped_uuids=frozenset({poison_uuid}),
            )
        delivered.extend(item["event"] for item in batch)
        return BatchSendOutcome(
            acked_uuids=frozenset(item["uuid"] for item in batch),
            retryable_failure=False,
        )

    worker = SpoolWorker(
        spool,
        _sender,
        flush_at=10,
        flush_interval=0.05,
        startup_drain_delay=0.02,
        backoff_initial=0.05,
        backoff_max=0.1,
        batch_pacing=0.0,
    )
    worker.start()
    try:
        deadline = time.monotonic() + 2.0
        while attempts[0] == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert attempts[0] >= 1
        assert spool.pending_count() == 3

        online.set()
        deadline = time.monotonic() + 2.0
        while spool.has_pending() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not spool.has_pending()
        assert delivered == ["good-a", "good-b"]
    finally:
        worker.stop(drain=True, timeout_seconds=1.0)
        spool.close()

    # 2) Consecutive 400 client rejections trip the breaker instead of wiping the whole spool.
    breaker_spool = DiskEventSpool(tmp_path / "breaker.db")
    for idx in range(20):
        assert breaker_spool.append(_make_event(f"ev-{idx}")) is True
    seen_sizes: list[int] = []

    def _always_400(batch: list[dict[str, Any]]) -> BatchSendOutcome:
        seen_sizes.append(len(batch))
        if len(batch) > 1:
            return BatchSendOutcome(
                acked_uuids=frozenset(), retryable_failure=False, split_batch=True
            )
        return BatchSendOutcome(
            acked_uuids=frozenset(),
            retryable_failure=False,
            dropped_uuids=frozenset({batch[0]["uuid"]}),
        )

    breaker_worker = SpoolWorker(
        breaker_spool,
        _always_400,
        flush_at=20,
        flush_interval=10.0,
        startup_drain_delay=10.0,
        backoff_initial=60.0,
        backoff_max=60.0,
        batch_pacing=0.0,
        max_consecutive_client_drops=3,
    )
    breaker_worker.start()
    try:
        breaker_worker.flush(timeout_seconds=1.5)
        # Binary split 20 -> 10 -> 5 -> 2 -> 1, then 3 single drops without resetting to 20.
        assert seen_sizes == [20, 10, 5, 2, 1, 1, 1]
        assert breaker_spool.pending_count() == 17
    finally:
        breaker_worker.stop(drain=False)
        breaker_spool.close()

    # 3) HTTP 415 on 40 events must NOT split or delete any event from the spool.
    media_spool = DiskEventSpool(tmp_path / "media415.db")
    for idx in range(40):
        assert media_spool.append(_make_event(f"m-{idx}")) is True
    media_attempts = [0]

    def _return_415(_path: str, _headers: Any, _raw: bytes) -> tuple[int, dict[str, str], bytes]:
        media_attempts[0] += 1
        return 415, {"Content-Type": "application/json"}, b'{"error":"unsupported_media"}'

    srv415, url415, _t415, _c415 = _start_capture_server(_return_415)
    sess415 = create_capture_session()
    worker415 = SpoolWorker(
        media_spool,
        lambda batch: send_v1_batch(url415, "phc_415", batch, timeout_seconds=2.0, session=sess415),
        flush_at=20,
        flush_interval=10.0,
        startup_drain_delay=10.0,
        backoff_initial=60.0,
        backoff_max=60.0,
        batch_pacing=0.0,
    )
    worker415.start()
    try:
        worker415.flush(timeout_seconds=1.5)
        assert media_attempts[0] == 1
        assert media_spool.pending_count() == 40
    finally:
        worker415.stop(drain=False)
        sess415.close()
        srv415.shutdown()
        srv415.server_close()
        media_spool.close()


def test_spool_busy_retries_drain_and_clear_under_cross_process_lock(tmp_path: Path) -> None:
    db_path = tmp_path / "busy.db"
    spool = DiskEventSpool(db_path, busy_timeout_ms=40)
    assert spool.append(_make_event("locked-ev")) is True

    # Simulate a second process holding a write lock while SpoolWorker attempts to acknowledge.
    blocker = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
    delivered: list[str] = []
    released = threading.Event()

    def _release_soon() -> None:
        time.sleep(0.18)
        blocker.execute("ROLLBACK")
        blocker.close()
        released.set()

    try:
        blocker.execute("BEGIN IMMEDIATE")
        # Direct acknowledge must signal SpoolBusyError instead of silently returning 0.
        with pytest.raises(SpoolBusyError):
            spool.acknowledge([spool.peek_batch()[0]["uuid"]])

        releaser = threading.Thread(target=_release_soon, daemon=True)
        releaser.start()

        def _ok_sender(batch: list[dict[str, Any]]) -> BatchSendOutcome:
            delivered.extend(item["event"] for item in batch)
            return BatchSendOutcome(
                acked_uuids=frozenset(item["uuid"] for item in batch),
                retryable_failure=False,
            )

        worker = SpoolWorker(
            spool,
            _ok_sender,
            flush_at=10,
            flush_interval=10.0,
            startup_drain_delay=0.01,
            backoff_initial=0.1,
            backoff_max=0.5,
            batch_pacing=0.0,
        )
        worker.start()
        try:
            deadline = time.monotonic() + 3.0
            while spool.has_pending() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert released.is_set()
            assert not spool.has_pending()
            assert "locked-ev" in delivered
        finally:
            worker.stop(drain=True, timeout_seconds=1.0)
    finally:
        if not released.is_set():
            blocker.execute("ROLLBACK")
            blocker.close()

    # Verify clear() retries past a brief external write lock and wipes all rows.
    assert spool.append(_make_event("clear-me")) is True
    clear_blocker = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
    clear_blocker.execute("BEGIN IMMEDIATE")

    def _release_clear_blocker() -> None:
        time.sleep(0.08)
        clear_blocker.execute("ROLLBACK")
        clear_blocker.close()

    threading.Thread(target=_release_clear_blocker, daemon=True).start()
    spool.clear()
    assert spool.pending_count() == 0
    assert not db_path.exists()


def test_shutdown_final_drain_race_and_opt_out_epoch_race(tmp_path: Path) -> None:
    # 1) Reproduce exact shutdown race: app_closed + stop(drain=True) arriving right as
    #    a non-stop _drain_loop finishes must NOT skip the final drain pass.
    spool = DiskEventSpool(tmp_path / "shutdown_race.db")
    delivered: list[str] = []
    first_sent = threading.Event()
    race_injected = threading.Event()

    def _sender(batch: list[dict[str, Any]]) -> BatchSendOutcome:
        names = [item["event"] for item in batch]
        delivered.extend(names)
        if "first" in names:
            first_sent.set()
        return BatchSendOutcome(
            acked_uuids=frozenset(item["uuid"] for item in batch),
            retryable_failure=False,
        )

    worker = SpoolWorker(
        spool,
        _sender,
        flush_at=10,
        flush_interval=0.05,
        startup_drain_delay=0.01,
        batch_pacing=0.0,
    )
    orig_drain_loop = worker._drain_loop

    def _wrapped_drain_loop() -> tuple[bool, int]:
        result = orig_drain_loop()
        if not race_injected.is_set():
            race_injected.set()
            # Simulate main thread appending app_closed and setting stop(drain=True)
            # right between _drain_loop() returning and _run() re-acquiring _cond.
            assert spool.append(_make_event("app_closed")) is True
            worker.notify_enqueued()
            with worker._cond:
                worker._draining_for_stop = True
                worker._stop_deadline = worker._clock() + 1.5
                worker._cond.notify_all()
        return result

    worker._drain_loop = _wrapped_drain_loop  # type: ignore[method-assign]
    assert spool.append(_make_event("first")) is True
    worker.start()
    try:
        assert first_sent.wait(timeout=2.0)
        worker._thread.join(timeout=2.0)
        assert not worker.is_alive()
        assert delivered == ["first", "app_closed"]
        assert spool.pending_count() == 0
    finally:
        worker.stop(drain=False)
        spool.close()

    # 2) Opt-out epoch race: stale append captured before set_enabled(False) cannot resurrect DB.
    optout_db = tmp_path / "optout_race.db"
    client = analytics.AnalyticsClient(
        distinct_id="race-user",
        enabled=True,
        host="http://127.0.0.1:1",
        api_key="phc_race",
        environ={},
        spool_path=optout_db,
        spool_sender=lambda _b: BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True),
    )
    try:
        assert client._spool is not None
        stale_epoch = client._spool.epoch
        client.track("before_optout")
        assert optout_db.is_file()

        client.set_enabled(False)
        assert not optout_db.exists()
        assert (
            client._spool.append(_make_event("stale_inflight"), expected_epoch=stale_epoch) is False
        )
        assert not optout_db.exists()

        # Re-enabling must still reject the stale pre-opt-out epoch.
        client.set_enabled(True)
        assert (
            client._spool.append(_make_event("stale_after_reenable"), expected_epoch=stale_epoch)
            is False
        )
        assert client._spool.pending_count() == 0
    finally:
        client.shutdown()


def test_analytics_client_persists_offline_sessions_crashes_and_special_types(
    tmp_path: Path,
) -> None:
    spool_path = tmp_path / "telemetry_spool.db"
    crash_log = tmp_path / "crash.log"

    def _always_offline(_batch: list[dict[str, Any]]) -> BatchSendOutcome:
        return BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True)

    # Session 1: offline, tracks regular + datetime/NaN/Inf properties + debounced edit + exception.
    session1 = analytics.AnalyticsClient(
        distinct_id="anon-offline-user",
        enabled=True,
        host="http://127.0.0.1:1",
        api_key="phc_test_key",
        environ={},
        spool_path=spool_path,
        spool_sender=_always_offline,
    )
    session1.track(
        "app_started",
        {
            "mode": "gui",
            "when": datetime(2026, 10, 15, 9, 0, tzinfo=UTC),
            "metric_nan": float("nan"),
            "metric_inf": float("inf"),
        },
    )
    session1.record_rom_table_edit(widget_type="rom3d", op="cell_edit", cells_count=4)
    try:
        _raise_error(ValueError(r"Cannot open C:\Users\John Doe\car.bin for VIN 1HGCM82633A004352"))
    except ValueError as exc:
        session1.capture_exception(exc, source="qt", handled=False)
    session1.shutdown()

    assert spool_path.is_file()
    inspect_s1 = DiskEventSpool(spool_path)
    try:
        stored_after_s1 = inspect_s1.peek_batch(max_events=20)
    finally:
        inspect_s1.close()
    assert [ev["event"] for ev in stored_after_s1] == [
        "app_started",
        "$exception",
        "rom_table_edited",
    ]
    assert stored_after_s1[0]["properties"]["when"] == "2026-10-15T09:00:00+00:00"
    assert stored_after_s1[0]["properties"]["metric_nan"] is None
    assert stored_after_s1[0]["properties"]["metric_inf"] is None
    exc_value = stored_after_s1[1]["properties"]["$exception_list"][0]["value"]
    assert "John" not in exc_value
    assert "1HGCM82633A004352" not in exc_value
    assert "<path>" in exc_value
    assert "<vin>" in exc_value

    # Session 2: ALSO offline, recovers a native crash dump from disk.
    crash_log.write_text(
        "Fatal Python error: Segmentation fault\n"
        '  File "/Users/alice/src/studio/nulz/app.py", line 10 in main\n',
        encoding="utf-8",
    )
    session2 = analytics.AnalyticsClient(
        distinct_id="anon-offline-user",
        enabled=True,
        host="http://127.0.0.1:1",
        api_key="phc_test_key",
        environ={},
        spool_path=spool_path,
        spool_sender=_always_offline,
    )
    assert session2.enable_faulthandler(crash_log) is True
    session2.track("source_connected", {"transport": "can"})
    session2.shutdown()

    assert not crash_log.exists()
    inspect_s2 = DiskEventSpool(spool_path)
    try:
        assert inspect_s2.pending_count() == 5
    finally:
        inspect_s2.close()

    # Session 3: comes online against a real local Capture v1 HTTP server.
    delivered_events: list[dict[str, Any]] = []

    def _accept_all(_path: str, _headers: Any, raw: bytes) -> tuple[int, dict[str, str], bytes]:
        payload = json.loads(raw.decode("utf-8"))
        results: dict[str, dict[str, str]] = {}
        for item in payload["batch"]:
            delivered_events.append(item)
            results[item["uuid"]] = {"result": "ok"}
        return 200, {"Content-Type": "application/json"}, json.dumps({"results": results}).encode()

    server, base_url, _thread, _conns = _start_capture_server(_accept_all)
    try:
        session3 = analytics.AnalyticsClient(
            distinct_id="anon-offline-user",
            enabled=True,
            host=base_url,
            api_key="phc_test_key",
            environ={},
            spool_path=spool_path,
        )
        session3.track("app_started", {"mode": "gui", "session": 3})
        session3.flush(timeout_seconds=2.0)
        session3.shutdown()
    finally:
        server.shutdown()
        server.server_close()

    inspect_s3 = DiskEventSpool(spool_path)
    try:
        assert inspect_s3.pending_count() == 0
        assert not inspect_s3.has_pending()
    finally:
        inspect_s3.close()
    names = [ev["event"] for ev in delivered_events]
    assert names == [
        "app_started",
        "$exception",
        "rom_table_edited",
        "$exception",
        "source_connected",
        "app_started",
    ]
    assert delivered_events[3]["properties"]["source"] == "faulthandler"
    assert delivered_events[3]["properties"]["$exception_list"][0]["mechanism"]["synthetic"] is True
    for ev in delivered_events:
        assert ev["distinct_id"] == "anon-offline-user"
        assert ev["options"]["process_person_profile"] is False
        assert ev["properties"]["$geoip_disable"] is True
        parsed_ts = datetime.fromisoformat(ev["timestamp"])
        assert abs((datetime.now(tz=UTC) - parsed_ts).total_seconds()) < 60
        assert parsed_ts > datetime.now(tz=UTC) - timedelta(days=1)


def test_spool_opt_out_clears_disk_and_smoke_or_env_preserves_it(tmp_path: Path) -> None:
    spool_path = tmp_path / "telemetry_spool.db"
    seed = DiskEventSpool(spool_path)
    try:
        assert seed.append(_make_event("existing_offline")) is True
    finally:
        seed.close()
    assert spool_path.is_file()

    # smoke_test and env opt-out must NOT touch or delete the user's spool database.
    smoke = analytics.AnalyticsClient(
        distinct_id="s",
        enabled=True,
        api_key="phc_test",
        smoke_test=True,
        environ={},
        spool_path=spool_path,
    )
    smoke.track("ignored")
    smoke.shutdown()
    assert spool_path.is_file()

    dnt = analytics.AnalyticsClient(
        distinct_id="s",
        enabled=True,
        api_key="phc_test",
        environ={"DO_NOT_TRACK": "1"},
        spool_path=spool_path,
    )
    dnt.track("ignored")
    dnt.shutdown()
    assert spool_path.is_file()

    # Explicit user opt-out on configure clears any stale buffered events on disk.
    opted_out = analytics.AnalyticsClient(
        distinct_id="s",
        enabled=False,
        api_key="phc_test",
        environ={},
        spool_path=spool_path,
    )
    opted_out.shutdown()
    assert not spool_path.exists()


def test_spool_bounded_on_blackhole_and_retains_events_on_shutdown(tmp_path: Path) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    accepted: list[socket.socket] = []

    def _accept_loop() -> None:
        srv.settimeout(0.2)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                conn, _ = srv.accept()
                accepted.append(conn)
            except OSError:
                continue

    accepter = threading.Thread(target=_accept_loop, daemon=True)
    accepter.start()
    try:
        spool_shutdown = tmp_path / "bh_shutdown.db"
        c1 = analytics.AnalyticsClient(
            distinct_id="bh-spool-shutdown",
            enabled=True,
            host=f"http://127.0.0.1:{port}",
            api_key="phc_test",
            environ={},
            spool_path=spool_shutdown,
        )
        for idx in range(25):
            c1.track("probe", {"i": idx})
        t0 = time.monotonic()
        c1.shutdown()
        assert (time.monotonic() - t0) < 2.5
        inspect_bh = DiskEventSpool(spool_shutdown)
        try:
            assert inspect_bh.pending_count() == 25
        finally:
            inspect_bh.close()

        spool_optout = tmp_path / "bh_optout.db"
        c2 = analytics.AnalyticsClient(
            distinct_id="bh-spool-optout",
            enabled=True,
            host=f"http://127.0.0.1:{port}",
            api_key="phc_test",
            environ={},
            spool_path=spool_optout,
        )
        for idx in range(25):
            c2.track("probe", {"i": idx})
        t1 = time.monotonic()
        c2.set_enabled(False)
        assert (time.monotonic() - t1) < 0.5
        assert not spool_optout.exists()
        c2.shutdown()
    finally:
        for conn in accepted:
            conn.close()
        srv.close()
