"""Toolkit-free unit and integration tests for durable offline telemetry spooling."""

from __future__ import annotations

import gzip
import http.server
import json
import socket
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from nulz import analytics
from nulz._analytics_http import BatchSendOutcome, send_v1_batch, to_v1_wire_event
from nulz._analytics_spool import DiskEventSpool, SpoolWorker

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
) -> tuple[http.server.ThreadingHTTPServer, str, threading.Thread]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            status, resp_headers, body = handler_fn(self.path, self.headers, raw)
            self.send_response(status)
            for key, value in resp_headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", thread


def test_to_v1_wire_event_normalizes_options_and_rejects_invalid() -> None:
    raw = {
        "event": "rom_saved",
        "uuid": "550E8400-E29B-41D4-A716-446655440000",
        "distinct_id": "install-1",
        "timestamp": "2026-10-15T12:30:00Z",
        "properties": {
            "$process_person_profile": False,
            "$session_id": "sess-1",
            "tables_modified_count": 3,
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

    assert to_v1_wire_event({"event": "", "distinct_id": "x"}) is None
    assert to_v1_wire_event({"event": "ok", "distinct_id": ""}) is None


def test_disk_spool_persistence_dedup_corruption_ttl_and_caps(tmp_path: Path) -> None:
    spool_file = tmp_path / "telemetry_spool.jsonl"
    now = [1_760_000_000.0]

    spool = DiskEventSpool(
        spool_file,
        max_bytes=64 * 1024,
        max_events=5,
        max_event_age_seconds=3600.0,
        max_single_event_bytes=1024,
        wall_clock=lambda: now[0],
    )
    # Clearing a nonexistent spool does not create a stray lock file.
    spool.clear()
    assert not spool_file.exists()
    assert not (tmp_path / "telemetry_spool.jsonl.lock").exists()

    # Oversized single event is rejected cleanly.
    assert spool.append(_make_event("huge", extra={"blob": "x" * 2048})) is False
    assert not spool_file.exists()

    fresh_ts = datetime.fromtimestamp(now[0] - 60, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    stale_ts = datetime.fromtimestamp(now[0] - 7200, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    dup_uuid = str(uuid.uuid4())
    assert spool.append(_make_event("stale", timestamp=stale_ts)) is True
    assert spool.append(_make_event("first", event_uuid=dup_uuid, timestamp=fresh_ts)) is True
    assert spool.append(_make_event("dup", event_uuid=dup_uuid, timestamp=fresh_ts)) is True

    # Inject a corrupted truncated line as if power failed mid-write.
    with spool_file.open("ab") as fh:
        fh.write(b'{"event":"truncated"\nnot-json\n{"event":"missing_id"}\n')

    # Re-open from a brand-new spool instance (simulating process restart).
    reopened = DiskEventSpool(
        spool_file,
        max_bytes=64 * 1024,
        max_events=5,
        max_event_age_seconds=3600.0,
        wall_clock=lambda: now[0],
    )
    batch = reopened.peek_batch(max_events=10)
    assert [item["event"] for item in batch] == ["first"]

    # Append 6 more events on reopened spool -> max_events=5 evicts oldest FIFO immediately.
    for idx in range(6):
        assert reopened.append(_make_event(f"ev-{idx}", timestamp=fresh_ts)) is True
    remaining = reopened.peek_batch(max_events=20)
    assert [item["event"] for item in remaining] == ["ev-1", "ev-2", "ev-3", "ev-4", "ev-5"]

    # Acknowledge middle two events while preserving the rest.
    acked_ids = [remaining[1]["uuid"], remaining[2]["uuid"]]
    assert reopened.acknowledge(acked_ids) == 3
    after_ack = reopened.peek_batch(max_events=20)
    assert [item["event"] for item in after_ack] == ["ev-1", "ev-4", "ev-5"]

    # Acknowledge all remaining -> spool file is unlinked automatically.
    assert reopened.acknowledge([item["uuid"] for item in after_ack]) == 0
    assert not spool_file.exists()

    # Verify strict byte cap eviction.
    byte_spool = DiskEventSpool(
        tmp_path / "byte_cap.jsonl",
        max_bytes=1200,
        max_events=100,
        wall_clock=lambda: now[0],
    )
    for idx in range(12):
        ev = _make_event(f"b-{idx}", timestamp=fresh_ts, extra={"p": "a" * 160})
        assert byte_spool.append(ev)
    assert (tmp_path / "byte_cap.jsonl").stat().st_size <= 1200
    kept = byte_spool.peek_batch(max_events=50)
    assert kept
    assert kept[-1]["event"] == "b-11"
    assert kept[0]["event"] != "b-0"


def test_send_v1_batch_handles_gzip_verdicts_captive_portal_split_and_redirects() -> None:
    received: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    mode = ["partial"]

    def _handle(path: str, headers: Any, raw: bytes) -> tuple[int, dict[str, str], bytes]:
        if mode[0] == "captive_portal":
            return 200, {"Content-Type": "text/html"}, b"<html><body>Wi-Fi Login</body></html>"
        if mode[0] == "rate_limited":
            return 429, {"Retry-After": "45"}, b'{"error":"rate_limited"}'
        if mode[0] == "too_large":
            return 413, {"Content-Type": "application/json"}, b'{"error":"too_large"}'
        if mode[0] == "cross_origin_redirect":
            return 307, {"Location": "https://evil.example/steal"}, b""
        payload = json.loads(raw.decode("utf-8"))
        received.append((path, dict(headers.items()), payload))
        uuids = [item["uuid"] for item in payload["batch"]]
        if mode[0] == "partial":
            results = {
                uuids[0]: {"result": "ok"},
                uuids[1]: {"result": "drop", "details": "duplicate_event_uuid"},
                uuids[2]: {"result": "retry", "details": "temp_error"},
            }
            body = json.dumps({"results": results}).encode()
            return 200, {"Content-Type": "application/json"}, body
        return (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"results": {uid: {"result": "ok"} for uid in uuids}}).encode(),
        )

    server, base_url, _thread = _start_capture_server(_handle)
    try:
        ev1, ev2, ev3 = _make_event("a"), _make_event("b"), _make_event("c")
        batch = [to_v1_wire_event(ev) for ev in (ev1, ev2, ev3)]
        wire_batch = [item for item in batch if item is not None]

        out = send_v1_batch(base_url, "phc_unit_key", wire_batch, timeout_seconds=2.0)
        assert out.acked_uuids == frozenset({ev1["uuid"], ev2["uuid"]})
        assert out.retryable_failure is True
        assert len(received) == 1
        req_path, req_headers, req_body = received[0]
        assert req_path == "/i/v1/analytics/events"
        assert req_headers.get("Authorization") == "Bearer phc_unit_key"
        assert req_headers.get("Content-Encoding") == "gzip"
        assert "created_at" in req_body
        assert [item["event"] for item in req_body["batch"]] == ["a", "b", "c"]

        mode[0] = "captive_portal"
        cp_out = send_v1_batch(base_url, "phc_unit_key", wire_batch, timeout_seconds=2.0)
        assert cp_out.acked_uuids == frozenset()
        assert cp_out.retryable_failure is True

        mode[0] = "rate_limited"
        rl_out = send_v1_batch(base_url, "phc_unit_key", wire_batch, timeout_seconds=2.0)
        assert rl_out.acked_uuids == frozenset()
        assert rl_out.retryable_failure is True
        assert rl_out.retry_after_seconds == 45.0

        mode[0] = "too_large"
        split_out = send_v1_batch(base_url, "phc_unit_key", wire_batch, timeout_seconds=2.0)
        assert split_out.split_batch is True
        assert split_out.acked_uuids == frozenset()
        single_out = send_v1_batch(base_url, "phc_unit_key", [wire_batch[0]], timeout_seconds=2.0)
        assert single_out.acked_uuids == frozenset({wire_batch[0]["uuid"]})
        assert single_out.retryable_failure is False

        mode[0] = "cross_origin_redirect"
        redir_out = send_v1_batch(base_url, "phc_unit_key", [wire_batch[0]], timeout_seconds=2.0)
        assert redir_out.acked_uuids == frozenset()
        assert redir_out.retryable_failure is True
    finally:
        server.shutdown()
        server.server_close()


def test_spool_worker_retries_after_reconnect_and_splits_poison_batch(tmp_path: Path) -> None:
    spool = DiskEventSpool(tmp_path / "spool.jsonl")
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
            return BatchSendOutcome(acked_uuids=frozenset({poison_uuid}), retryable_failure=False)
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
        # Wait for at least one offline attempt while events remain durably on disk.
        deadline = time.monotonic() + 2.0
        while attempts[0] == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert attempts[0] >= 1
        assert spool.pending_count() == 3

        # Reconnect mid-session without restarting worker -> backoff retry drains everything.
        online.set()
        deadline = time.monotonic() + 2.0
        while spool.has_pending() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not spool.has_pending()
        assert delivered == ["good-a", "good-b"]
    finally:
        worker.stop(drain=True, timeout_seconds=1.0)


def test_analytics_client_persists_offline_sessions_and_crashes(tmp_path: Path) -> None:
    spool_path = tmp_path / "telemetry_spool.jsonl"
    crash_log = tmp_path / "crash.log"

    def _always_offline(_batch: list[dict[str, Any]]) -> BatchSendOutcome:
        return BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True)

    # Session 1: completely offline, tracks events + debounced edit + scrubbed exception.
    session1 = analytics.AnalyticsClient(
        distinct_id="anon-offline-user",
        enabled=True,
        host="http://127.0.0.1:1",
        api_key="phc_test_key",
        environ={},
        spool_path=spool_path,
        spool_sender=_always_offline,
    )
    session1.track("app_started", {"mode": "gui"})
    session1.record_rom_table_edit(widget_type="rom3d", op="cell_edit", cells_count=4)
    try:
        _raise_error(ValueError(r"Cannot open C:\Users\John Doe\car.bin for VIN 1HGCM82633A004352"))
    except ValueError as exc:
        session1.capture_exception(exc, source="qt", handled=False)
    session1.shutdown()

    assert spool_path.is_file()
    stored_after_s1 = DiskEventSpool(spool_path).peek_batch(max_events=20)
    assert [ev["event"] for ev in stored_after_s1] == [
        "app_started",
        "$exception",
        "rom_table_edited",
    ]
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
    assert DiskEventSpool(spool_path).pending_count() == 5

    # Session 3: comes online against a real local Capture v1 HTTP server.
    delivered_events: list[dict[str, Any]] = []

    def _accept_all(_path: str, _headers: Any, raw: bytes) -> tuple[int, dict[str, str], bytes]:
        payload = json.loads(raw.decode("utf-8"))
        results: dict[str, dict[str, str]] = {}
        for item in payload["batch"]:
            delivered_events.append(item)
            results[item["uuid"]] = {"result": "ok"}
        return 200, {"Content-Type": "application/json"}, json.dumps({"results": results}).encode()

    server, base_url, _thread = _start_capture_server(_accept_all)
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

    assert not spool_path.exists()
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
    # Original timestamps and distinct_id survive across offline restarts.
    for ev in delivered_events:
        assert ev["distinct_id"] == "anon-offline-user"
        assert ev["options"]["process_person_profile"] is False
        assert ev["properties"]["$geoip_disable"] is True
        parsed_ts = datetime.fromisoformat(ev["timestamp"])
        assert abs((datetime.now(tz=UTC) - parsed_ts).total_seconds()) < 60
        assert parsed_ts > datetime.now(tz=UTC) - timedelta(days=1)


def test_spool_opt_out_clears_disk_and_smoke_or_env_preserves_it(tmp_path: Path) -> None:
    spool_path = tmp_path / "telemetry_spool.jsonl"
    DiskEventSpool(spool_path).append(_make_event("existing_offline"))
    assert spool_path.is_file()

    # smoke_test and env opt-out must NOT touch or delete the user's spool file.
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
        spool_shutdown = tmp_path / "bh_shutdown.jsonl"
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
        # Every unacknowledged event survives on disk despite blackhole timeout.
        assert DiskEventSpool(spool_shutdown).pending_count() == 25

        spool_optout = tmp_path / "bh_optout.jsonl"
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
