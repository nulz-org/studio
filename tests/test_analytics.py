"""Toolkit-free unit tests for anonymous PostHog analytics, scrubbing, and crash reporting."""

from __future__ import annotations

import contextlib
import logging
import socket
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from posthog import Posthog

if TYPE_CHECKING:
    import pytest

from nulz import TELEMETRY_HOST, TELEMETRY_PUBLIC_API_KEY, analytics, cli, logfile, settings
from nulz._analytics_scrub import (
    ExceptionRateLimiter,
    FatalNativeCrashError,
    read_and_clear_crash_log,
    scrub_event,
    scrub_path,
    scrub_text,
)
from nulz.rom.def_parsing import parse_rom_definition_dict
from nulz.rom.romraider_xml import parse_romraider_xml


def _raise_error(exc: BaseException) -> None:
    raise exc


def _offline_posthog_factory(captured: list[dict[str, Any]]):
    def _factory(api_key: str, **kwargs: Any) -> Posthog:
        orig_before_send = kwargs.get("before_send")

        def _tap(event: dict[str, Any]) -> dict[str, Any] | None:
            result = orig_before_send(event) if callable(orig_before_send) else event
            if result is not None:
                captured.append(result)
            return result

        kwargs["before_send"] = _tap
        kwargs["send"] = False
        return Posthog(api_key, **kwargs)

    return _factory


def test_env_opt_out_and_endpoint_resolution() -> None:
    assert TELEMETRY_HOST == "https://ingest.nulz.org"
    assert TELEMETRY_PUBLIC_API_KEY.startswith("phc_")
    assert analytics.is_env_disabled({}) is False
    assert analytics.is_env_disabled({"DO_NOT_TRACK": "1"}) is True
    assert analytics.is_env_disabled({"NULZ_TELEMETRY": "0"}) is True
    assert analytics.is_env_disabled({"NULZ_TELEMETRY": "false"}) is True
    assert analytics.is_env_disabled({"CI": "true"}) is True
    assert analytics.is_env_disabled({"PYTEST_CURRENT_TEST": "x"}) is True

    host, key = analytics.resolve_endpoint({})
    assert host == "https://ingest.nulz.org"
    assert key == TELEMETRY_PUBLIC_API_KEY

    host2, key2 = analytics.resolve_endpoint(
        {
            "NULZ_TELEMETRY_HOST": "https://custom.nulz.org/",
            "NULZ_TELEMETRY_PUBLIC_API_KEY": "phc_test",
        }
    )
    assert host2 == "https://custom.nulz.org"
    assert key2 == "phc_test"


def test_disabled_states_never_instantiate_posthog() -> None:
    called = 0

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called
        called += 1
        raise AssertionError("factory should not be called when inactive")

    cases: tuple[tuple[bool, str, bool, dict[str, str]], ...] = (
        (False, "phc_1", False, {}),
        (True, "", False, {}),
        (True, "phc_1", True, {}),
        (True, "phc_1", False, {"DO_NOT_TRACK": "1"}),
        (True, "phc_1", False, {"NULZ_TELEMETRY": "0"}),
    )
    for enabled, api_key, smoke_test, env in cases:
        client = analytics.AnalyticsClient(
            distinct_id="install-1",
            enabled=enabled,
            api_key=api_key,
            smoke_test=smoke_test,
            environ=env,
            client_factory=_boom,
        )
        assert not client.is_active
        client.track("app_started", {"mode": "gui"})
        client.capture_exception(RuntimeError("boom"), source="test")
        client.shutdown()
    assert called == 0


def test_real_posthog_sdk_capture_and_exception_scrubbing() -> None:
    captured: list[dict[str, Any]] = []
    client = analytics.AnalyticsClient(
        distinct_id="anon-uuid-1",
        enabled=True,
        host="https://ingest.nulz.org",
        api_key="phc_test_key",
        theme="dark",
        unit_system="metric",
        environ={},
        client_factory=_offline_posthog_factory(captured),
    )
    try:
        assert client.is_active
        client.track("app_started", {"mode": "gui", "plugin_count": 2, "ignored_none": None})
        client.update_context(theme="day", unit_system="imperial")
        try:
            _raise_error(
                ValueError(
                    r"Failed to open C:\Users\John Doe\roms\secret.bin for VIN JN1BV7AR8EM690123"
                )
            )
        except ValueError as exc:
            client.capture_exception(exc, source="qt", handled=False)
    finally:
        client.shutdown()

    assert len(captured) == 2
    ev, exc_ev = captured[0], captured[1]
    assert ev["event"] == "app_started"
    assert ev["distinct_id"] == "anon-uuid-1"
    props = ev["properties"]
    assert props["$process_person_profile"] is False
    assert props["$geoip_disable"] is True
    assert props.get("$is_server") is not True
    assert props["mode"] == "gui"
    assert props["theme"] == "dark"
    assert "ignored_none" not in props

    assert exc_ev["event"] == "$exception"
    eprops = exc_ev["properties"]
    assert eprops["$process_person_profile"] is False
    assert eprops["$geoip_disable"] is True
    assert eprops["source"] == "qt"
    assert eprops["handled"] is False
    assert eprops["theme"] == "day"
    assert eprops["unit_system"] == "imperial"
    exc_list = eprops["$exception_list"]
    assert isinstance(exc_list, list)
    assert len(exc_list) == 1
    primary = exc_list[0]
    assert primary["type"] == "ValueError"
    assert primary["mechanism"]["handled"] is False
    assert primary["mechanism"]["type"] == "qt"
    assert "John" not in primary["value"]
    assert "Doe" not in primary["value"]
    assert "secret.bin" not in primary["value"]
    assert "JN1BV7AR8EM690123" not in primary["value"]
    assert "<path>" in primary["value"]
    assert "<vin>" in primary["value"]
    frames = primary["stacktrace"]["frames"]
    assert frames
    for frame in frames:
        assert "vars" not in frame
        assert "locals" not in frame
        assert "context_line" not in frame
        assert "/Users/" not in str(frame.get("filename", ""))
        assert "/Users/" not in str(frame.get("abs_path", ""))


def test_scrub_paths_vins_and_rate_limiting() -> None:
    root = Path("/Users/dev/src/studio")
    assert scrub_path("/Users/dev/src/studio/nulz/rom/engine.py", project_root=root) == (
        "nulz/rom/engine.py"
    )
    assert scrub_path(r"C:\Users\John Doe\AppData\Local\Temp\_MEI12345\nulz\app.py") == (
        "<bundle>/nulz/app.py"
    )
    assert scrub_path("/home/carol/.venv/lib/python3.11/site-packages/posthog/client.py") == (
        "<site-packages>/posthog/client.py"
    )
    assert scrub_path("/usr/lib/python3.11/json/decoder.py") == "<stdlib>/json/decoder.py"
    assert scrub_path("/Volumes/TuningDrive/Customer/rom.bin") == "<path>"
    assert scrub_path(r"D:\Tunes\Client A\stage2.bin") == "<path>"

    scrubbed_win = scrub_text(r"Failed reading C:\Users\John Doe\My Tunes\secret.bin: denied")
    assert "John" not in scrubbed_win
    assert "Doe" not in scrubbed_win
    assert "secret.bin" not in scrubbed_win
    assert "<path>" in scrubbed_win

    scrubbed_quoted = scrub_text("File '/Volumes/My Disk/customer car.bin' invalid")
    assert "My Disk" not in scrubbed_quoted
    assert "customer" not in scrubbed_quoted
    assert "'<path>'" in scrubbed_quoted

    scrubbed_drive = scrub_text(r"Cannot open D:\Tunes\Customer\car.rom")
    assert "Customer" not in scrubbed_drive
    assert "<path>" in scrubbed_drive

    scrubbed_vin = scrub_text("ECU VIN 1HGCM82633A004352 mismatched")
    assert "1HGCM82633A004352" not in scrubbed_vin
    assert "<vin>" in scrubbed_vin

    # Preserve UUIDs, hex digests, URLs, and relative in-app paths.
    uuid_str = "550e8400-e29b-41d4-a716-446655440000"
    hex_17 = "deadbeef012345678"
    hex_32 = "0123456789abcdef0123456789abcdef"
    url = "https://ingest.nulz.org/i/v1/analytics/events"
    preserved = scrub_text(f"id={uuid_str} h1={hex_17} h2={hex_32} url={url} HTTP/1.1")
    assert uuid_str in preserved
    assert hex_17 in preserved
    assert hex_32 in preserved
    assert url in preserved
    assert "HTTP/1.1" in preserved

    now = [100.0]
    limiter = ExceptionRateLimiter(
        max_per_session=3,
        dedup_window_sec=60.0,
        clock=lambda: now[0],
    )
    sample = {
        "event": "$exception",
        "properties": {
            "$exception_list": [
                {
                    "type": "RuntimeError",
                    "value": "boom",
                    "stacktrace": {
                        "frames": [
                            {
                                "filename": "nulz/app.py",
                                "lineno": 42,
                                "in_app": True,
                                "vars": {"vin": "SECRET"},
                            }
                        ]
                    },
                }
            ]
        },
    }
    first = scrub_event(dict(sample), limiter=limiter)
    assert first is not None
    assert "vars" not in first["properties"]["$exception_list"][0]["stacktrace"]["frames"][0]
    assert scrub_event(dict(sample), limiter=limiter) is None
    now[0] += 61.0
    assert scrub_event(dict(sample), limiter=limiter) is not None
    now[0] += 61.0
    assert scrub_event(dict(sample), limiter=limiter) is not None
    now[0] += 61.0
    assert scrub_event(dict(sample), limiter=limiter) is None


def test_faulthandler_crash_recovery_and_clean_exit(tmp_path: Path) -> None:
    crash_log = tmp_path / "crash.log"
    crash_log.write_text(
        "Fatal Python error: Segmentation fault\n"
        '  File "/Users/ivan/src/studio/nulz/qt_ui/grid.py", line 100 in paintEvent\n',
        encoding="utf-8",
    )

    captured: list[dict[str, Any]] = []
    client = analytics.AnalyticsClient(
        distinct_id="anon-crash",
        enabled=True,
        api_key="phc_test",
        environ={},
        client_factory=_offline_posthog_factory(captured),
    )
    try:
        assert client.enable_faulthandler(crash_log) is True
        assert client.had_unhandled_error is False
    finally:
        client.shutdown()

    assert not crash_log.exists()
    assert len(captured) == 1
    props = captured[0]["properties"]
    assert props["source"] == "faulthandler"
    assert props["$exception_level"] == "fatal"
    assert "ivan" not in props["native_traceback"]
    assert "<path>" in props["native_traceback"]
    exc_item = props["$exception_list"][0]
    assert exc_item["type"] == FatalNativeCrashError.__name__
    assert exc_item["mechanism"]["handled"] is False
    assert exc_item["mechanism"]["type"] == "faulthandler"
    assert exc_item["mechanism"]["synthetic"] is True

    assert read_and_clear_crash_log(crash_log) is None


def test_enable_faulthandler_oserror_closes_handle_and_removes_empty_crash_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crash_log = tmp_path / "crash.log"
    crash_log.write_text("Fatal Python error: Segmentation fault\n", encoding="utf-8")

    opened_handles: list[Any] = []

    def _failing_enable(*, file: Any = None, all_threads: bool = True) -> None:
        del all_threads
        opened_handles.append(file)
        raise OSError(12, "Cannot allocate memory")

    monkeypatch.setattr(analytics.faulthandler, "enable", _failing_enable)

    captured: list[dict[str, Any]] = []
    client = analytics.AnalyticsClient(
        distinct_id="anon-crash-oserror",
        enabled=True,
        api_key="phc_test",
        environ={},
        client_factory=_offline_posthog_factory(captured),
    )
    records: list[logging.LogRecord] = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    nulz_logger = logging.getLogger(logfile.LOGGER_NAME)
    prev_level = nulz_logger.level
    handler = _CaptureHandler(level=logging.WARNING)
    nulz_logger.addHandler(handler)
    if nulz_logger.getEffectiveLevel() > logging.WARNING:
        nulz_logger.setLevel(logging.WARNING)
    try:
        assert client.enable_faulthandler(crash_log) is False
        assert len(opened_handles) == 1
        assert opened_handles[0].closed is True
        assert not crash_log.exists()
    finally:
        nulz_logger.removeHandler(handler)
        nulz_logger.setLevel(prev_level)
        client.shutdown()

    assert not crash_log.exists()
    assert len(captured) == 1
    assert captured[0]["properties"]["source"] == "faulthandler"
    assert len(records) == 1
    assert records[0].name == analytics.__name__
    assert records[0].levelno == logging.WARNING
    assert "errno=12" in records[0].getMessage()
    assert "Cannot allocate memory" in records[0].getMessage()


def test_runtime_toggle_debounced_edits_and_fail_silent() -> None:
    captured: list[dict[str, Any]] = []
    client = analytics.AnalyticsClient(
        distinct_id="anon-2",
        enabled=True,
        api_key="phc_test",
        environ={},
        client_factory=_offline_posthog_factory(captured),
    )
    client.record_rom_table_edit(widget_type="rom3d", op="cell_edit", cells_count=3)
    client.record_rom_table_edit(widget_type="rom3d", op="cell_edit", cells_count=4)
    assert captured == []
    client.flush()
    assert len(captured) == 1
    assert captured[0]["event"] == "rom_table_edited"
    assert captured[0]["properties"]["cells_count"] == 7

    # Pending edits must be cleared on opt-out and ignored while disabled.
    client.record_rom_table_edit(widget_type="rom2d", op="cell_edit", cells_count=5)
    client.set_enabled(False)
    assert not client.is_active
    client.record_rom_table_edit(widget_type="rom2d", op="cell_edit", cells_count=9)
    client.track("should_not_send")
    client.set_enabled(True)
    client.flush()
    assert len(captured) == 1
    client.shutdown()

    class _BrokenPosthog:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self.super_properties: dict[str, Any] = {}

        def capture(self, *_a: Any, **_kw: Any) -> None:
            raise OSError("offline")

        def capture_exception(self, *_a: Any, **_kw: Any) -> None:
            raise OSError("offline")

        def flush(self, *_a: Any, **_kw: Any) -> None:
            raise OSError("offline")

        def shutdown(self) -> None:
            raise OSError("offline")

    broken = analytics.AnalyticsClient(
        distinct_id="anon-3",
        enabled=True,
        api_key="phc_test",
        environ={},
        client_factory=_BrokenPosthog,
    )
    broken.track("app_started")
    broken.capture_exception(RuntimeError("x"), source="test")
    broken.flush()
    broken.shutdown()


def test_opt_out_and_shutdown_are_bounded_against_blackhole_network() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    accepted: list[socket.socket] = []

    def _accept_loop() -> None:
        srv.settimeout(0.2)
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            try:
                conn, _ = srv.accept()
                accepted.append(conn)
            except OSError:
                continue

    accepter = threading.Thread(target=_accept_loop, daemon=True)
    accepter.start()
    try:
        c1 = analytics.AnalyticsClient(
            distinct_id="bh-optout",
            enabled=True,
            host=f"http://127.0.0.1:{port}",
            api_key="phc_test",
            environ={},
        )
        for i in range(45):
            c1.track("probe", {"i": i})
        t0 = time.monotonic()
        c1.set_enabled(False)
        assert (time.monotonic() - t0) < 0.5

        c2 = analytics.AnalyticsClient(
            distinct_id="bh-shutdown",
            enabled=True,
            host=f"http://127.0.0.1:{port}",
            api_key="phc_test",
            environ={},
        )
        for i in range(45):
            c2.track("probe", {"i": i})
        t1 = time.monotonic()
        c2.shutdown()
        assert (time.monotonic() - t1) < 2.5
    finally:
        for conn in accepted:
            conn.close()
        srv.close()


def test_official_plugin_provider_sanitization_and_settings(tmp_path: Path) -> None:
    assert "nulz.vq" in analytics.official_plugin_ids()
    assert analytics.sanitize_plugin_id("nulz.vq") == "nulz.vq"
    assert analytics.sanitize_plugin_id("subaru") == "subaru"
    assert analytics.sanitize_plugin_id("dbc_can") == "dbc_can"
    assert analytics.sanitize_plugin_id("uds_flash") == "uds_flash"
    assert analytics.sanitize_plugin_id("private.secret.ecu") == "custom"
    assert analytics.sanitize_plugin_id("") == "none"
    assert analytics.filter_official_plugins(["nulz.vq", "subaru", "private.pack", "dbc_can"]) == [
        "dbc_can",
        "nulz.vq",
        "subaru",
    ]

    assert analytics.sanitize_provider_id("j2534.uds") == "j2534.uds"
    assert analytics.sanitize_provider_id("universal") == "universal"
    assert analytics.sanitize_provider_id("nulz.vq.hitachi") == "nulz.vq.hitachi"
    assert analytics.sanitize_provider_id("private.flasher") == "custom"
    assert analytics.sanitize_provider_id("") == "none"

    defaults = settings.normalize({})
    assert defaults.telemetry_enabled is True
    assert defaults.telemetry_id == ""

    settings_path = tmp_path / "settings.json"
    saved = settings.Settings(
        telemetry_enabled=False,
        telemetry_id="11111111-2222-3333-4444-555555555555",
    )
    settings.save(settings_path, saved)
    loaded = settings.load(settings_path)
    assert loaded.telemetry_enabled is False
    assert loaded.telemetry_id == "11111111-2222-3333-4444-555555555555"

    assert settings.normalize_telemetry_id("bad\nid") == ""
    assert settings.normalize_telemetry_id("a" * 65) == ""


def test_rom_definition_format_ids() -> None:
    json_def = parse_rom_definition_dict(
        {
            "rom_id": {
                "xmlid": "TESTJSON",
                "internal_id_address": 0,
                "internal_id_string": "TEST",
                "file_size": 1024,
            },
            "tables": [],
        }
    )
    assert json_def.format_id == "nulz-json"

    xml_pack = parse_romraider_xml(
        """<roms><rom><romid>
        <xmlid>TESTXML</xmlid>
        <internalidaddress>0x0</internalidaddress>
        <internalidstring>TEST</internalidstring>
        <filesize>1024</filesize>
        </romid></rom></roms>"""
    )
    assert len(xml_pack.roms) == 1
    assert xml_pack.roms[0].format_id == "romraider-xml"


def test_cli_analytics_session_configures_and_shuts_down(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(analytics, "get_client", lambda: None)
    monkeypatch.setattr(
        settings,
        "load",
        lambda _p: settings.Settings(telemetry_enabled=True, telemetry_id="cli-uuid"),
    )
    monkeypatch.setattr(
        analytics,
        "configure",
        lambda **_kw: calls.append("configure"),
    )
    monkeypatch.setattr(
        analytics,
        "track",
        lambda ev, _props=None: calls.append(f"track:{ev}"),
    )
    monkeypatch.setattr(analytics, "shutdown", lambda: calls.append("shutdown"))

    class _FakeServices(cli.DefaultCliServices):
        def run_mcp_stdio(self, config_dir: Path | None) -> int:
            del config_dir
            calls.append("run_mcp_stdio")
            return 0

    code = cli.run_plan(
        cli.McpStdioProxy(config_dir=None),
        launch=lambda _p: 0,
        services=_FakeServices(),
    )
    assert code == 0
    assert calls == ["configure", "track:mcp_server_started", "run_mcp_stdio", "shutdown"]


def test_logfile_hooks_forward_unhandled_exceptions(monkeypatch) -> None:
    captured: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        analytics,
        "capture_exception",
        lambda _exc, *, source, handled=False, **_kw: captured.append((source, handled)),
    )
    prev_sys = sys.excepthook
    prev_thread = threading.excepthook
    try:
        log = logging.getLogger("nulz.test.hooks")
        log.addHandler(logging.NullHandler())
        errors = logfile.install_hooks(log)
        try:
            _raise_error(RuntimeError("hook boom"))
        except RuntimeError as exc:
            sys.excepthook(type(exc), exc, exc.__traceback__)
        assert errors.failed is True
        assert captured == [("sys", False)]
    finally:
        sys.excepthook = prev_sys
        threading.excepthook = prev_thread


def test_recording_lifecycle_tracks_csv_and_failure_stops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types
    from typing import cast
    from unittest import mock

    from nulz.controller import DashboardController
    from nulz.inbox import Envelope, Origin, WriterFailed
    from nulz.runtime import AsyncMlgWriter, MlgRow

    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        analytics,
        "track",
        lambda name, props=None: events.append((name, dict(props or {}))),
    )

    # 1) CSV start -> normal stop.
    ctrl = DashboardController()
    csv_path = tmp_path / "drive.csv"
    assert ctrl.start_recording(csv_path, force=True) is True
    ctrl.stop_recording()
    assert events == [
        ("recording_started", {"format": "csv", "paired_trc": False}),
        ("recording_stopped", {"marker_count": 0, "outcome": "ok"}),
    ]

    # 1b) Sync recorder close error emits failed/close_error instead of ok.
    events.clear()
    ctrl_close_err = DashboardController()
    bad_close = types.SimpleNamespace(
        close=mock.Mock(side_effect=OSError("disk full on close")),
        abort=mock.Mock(return_value=None),
        close_error=None,
    )
    ctrl_close_err.recorder = cast("Any", bad_close)
    ctrl_close_err.stop_recording()
    assert events == [
        ("recording_stopped", {"marker_count": 0, "outcome": "failed", "reason": "close_error"}),
    ]

    with contextlib.ExitStack() as stack:
        # 2) Async MLG normal stop defers recording_stopped until WriterSaved arrives.
        events.clear()
        ctrl_ok = DashboardController()
        stack.callback(ctrl_ok.close, timeout=5.0)
        assert ctrl_ok.start_recording(tmp_path / "ok.mlg", force=True) is True
        ctrl_ok.mark_now("pull 1")
        ctrl_ok.stop_recording()
        assert events == [("recording_started", {"format": "mlg", "paired_trc": False})]
        assert ctrl_ok.drain_until_idle(timeout=2.0) is True
        assert events == [
            ("recording_started", {"format": "mlg", "paired_trc": False}),
            ("recording_stopped", {"marker_count": 1, "outcome": "ok"}),
        ]

        # 2b) Async MLG writer open failure emits recording_stopped(outcome="failed") once.
        events.clear()

        def _fail_open(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("disk full")

        ctrl_mlg = DashboardController(recorder_factory=cast("Any", _fail_open))
        stack.callback(ctrl_mlg.close, timeout=5.0)
        assert ctrl_mlg.start_recording(tmp_path / "fail.mlg", force=True) is True
        assert ctrl_mlg.drain_until_idle(timeout=2.0) is True
        ctrl_mlg.stop_recording()
        assert events == [
            ("recording_started", {"format": "mlg", "paired_trc": False}),
            (
                "recording_stopped",
                {"marker_count": 0, "outcome": "failed", "reason": "writer_open"},
            ),
        ]

        # 2c) Async MLG finalize failure after stop_recording emits writer_finalize, not ok.
        events.clear()

        def _fail_finalize(*_args: Any, **_kwargs: Any) -> Any:
            return types.SimpleNamespace(
                append_values=mock.Mock(),
                append_marker=mock.Mock(),
                close=mock.Mock(side_effect=OSError("finalize failed")),
                abort=mock.Mock(return_value=None),
                close_error=None,
            )

        ctrl_fin = DashboardController(recorder_factory=cast("Any", _fail_finalize))
        stack.callback(ctrl_fin.close, timeout=5.0)
        assert ctrl_fin.start_recording(tmp_path / "fin.mlg", force=True) is True
        ctrl_fin.stop_recording()
        assert events == [("recording_started", {"format": "mlg", "paired_trc": False})]
        assert ctrl_fin.drain_until_idle(timeout=2.0) is True
        assert events == [
            ("recording_started", {"format": "mlg", "paired_trc": False}),
            (
                "recording_stopped",
                {"marker_count": 0, "outcome": "failed", "reason": "writer_finalize"},
            ),
        ]

    # 3) Backlog overflow defers recording_stopped until terminal WriterFailed arrives (once).
    events.clear()
    ctrl_full = DashboardController()
    fake_writer = mock.create_autospec(AsyncMlgWriter, instance=True)
    fake_writer.recording_id = 7
    fake_writer.try_put.return_value = "full"
    ctrl_full.recorder = fake_writer
    ctrl_full._active_recording_id = 7
    ctrl_full._pending_recording_analytics[7] = None
    row = MlgRow(recording_id=7, elapsed=0.1, values=(1, 0.1))
    assert ctrl_full._submit_mlg_row(row) is True
    assert events == []
    ctrl_full._handle_mlg_worker_event(
        Envelope(
            origin=Origin("mlg", 7, ctrl_full.generation),
            sequence=1,
            accepted_at=0.0,
            event=WriterFailed(
                stage="backlog",
                detail="MLG backlog exhausted",
                output=tmp_path / "full.mlg",
                retained=None,
                terminal=True,
            ),
        )
    )
    assert events == [
        (
            "recording_stopped",
            {"marker_count": 0, "outcome": "failed", "reason": "writer_backlog"},
        ),
    ]

    # 4) Sync recorder append error emits recording_stopped(outcome="failed", reason="write_error").
    events.clear()
    ctrl_sync = DashboardController(model=cast("Any", object()))
    sync_rec = types.SimpleNamespace(
        append=mock.Mock(side_effect=OSError("io error")),
        abort=mock.Mock(return_value=None),
        close_error=None,
    )
    ctrl_sync.recorder = cast("Any", sync_rec)
    ctrl_sync.recording_clock = cast(
        "Any", types.SimpleNamespace(elapsed=mock.Mock(return_value=0.1))
    )
    ctrl_sync.record_snapshot(None, 1.0)
    assert events == [
        ("recording_stopped", {"marker_count": 0, "outcome": "failed", "reason": "write_error"}),
    ]

    # 5) Shutdown drain timeout closes any stuck pending async recording as shutdown_timeout.
    events.clear()
    ctrl_timeout = DashboardController()
    ctrl_timeout.closing = True
    ctrl_timeout._pending_resources.add(Origin("mlg", 9, ctrl_timeout.generation))
    ctrl_timeout._pending_recording_analytics[9] = 2
    assert ctrl_timeout.drain_until_idle(timeout=0.0) is False
    assert ctrl_timeout.drain_until_idle(timeout=0.0) is False
    assert events == [
        (
            "recording_stopped",
            {"marker_count": 2, "outcome": "failed", "reason": "shutdown_timeout"},
        ),
    ]


def test_shutdown_uses_default_drain_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop_calls: list[tuple[bool, float]] = []

    client = analytics.AnalyticsClient(
        distinct_id="win-install-1",
        enabled=True,
        host="https://ingest.nulz.org",
        api_key="phc_test_key",
        environ={},
        spool_path=tmp_path / analytics.SPOOL_FILE_NAME,
    )
    assert client._spool_worker is not None
    orig_stop = client._spool_worker.stop

    def _recording_stop(*, drain: bool, timeout_seconds: float = 1.5) -> None:
        stop_calls.append((drain, timeout_seconds))
        orig_stop(drain=False, timeout_seconds=0.1)

    monkeypatch.setattr(client._spool_worker, "stop", _recording_stop)
    client.shutdown()
    assert stop_calls == [(True, analytics.DEFAULT_SHUTDOWN_DRAIN_TIMEOUT_SECONDS)]
    assert analytics.DEFAULT_SHUTDOWN_DRAIN_TIMEOUT_SECONDS == 2.0


def test_shutdown_zero_drain_after_flush_skips_second_offline_attempt(
    tmp_path: Path,
) -> None:
    import time

    from nulz._analytics_worker import BatchSendOutcome

    attempts = {"count": 0}

    def _fast_fail(_batch: list[dict[str, Any]]) -> BatchSendOutcome:
        attempts["count"] += 1
        return BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True)

    client = analytics.AnalyticsClient(
        distinct_id="offline-install-1",
        enabled=True,
        host="https://ingest.nulz.org",
        api_key="phc_test_key",
        environ={},
        spool_path=tmp_path / analytics.SPOOL_FILE_NAME,
        spool_sender=_fast_fail,
    )
    client.track("app_closed", {"session_duration_sec": 5})
    client.flush(timeout_seconds=1.0)
    assert attempts["count"] == 1

    t0 = time.monotonic()
    client.shutdown(drain_timeout_seconds=0.0)
    elapsed = time.monotonic() - t0
    assert attempts["count"] == 1
    assert elapsed < 0.5
    assert client._spool is not None
    assert client._spool.pending_count() == 1

    # Slow in-flight send that outlives flush(): shutdown(drain_timeout_seconds=0.0)
    # returns promptly without discarding the in-flight ack or starting a 2nd attempt.
    import threading

    started = threading.Event()
    release = threading.Event()
    slow_attempts = {"count": 0}

    def _slow_ok(batch: list[dict[str, Any]]) -> BatchSendOutcome:
        slow_attempts["count"] += 1
        started.set()
        release.wait(timeout=2.0)
        uuids = frozenset(str(item.get("uuid", "")) for item in batch)
        return BatchSendOutcome(acked_uuids=uuids, retryable_failure=False)

    spool_path_2 = tmp_path / "slow-spool.db"
    client2 = analytics.AnalyticsClient(
        distinct_id="offline-install-2",
        enabled=True,
        host="https://ingest.nulz.org",
        api_key="phc_test_key",
        environ={},
        spool_path=spool_path_2,
        spool_sender=_slow_ok,
    )
    worker2 = client2._spool_worker
    assert worker2 is not None
    client2.track("app_closed", {"session_duration_sec": 7})
    client2.flush(timeout_seconds=0.05)
    assert started.wait(timeout=1.0) is True

    t1 = time.monotonic()
    client2.shutdown(drain_timeout_seconds=0.0)
    elapsed2 = time.monotonic() - t1
    assert elapsed2 < 0.5
    release.set()
    worker2._thread.join(timeout=1.0)
    assert slow_attempts["count"] == 1
    assert client2._spool is not None
    assert client2._spool.pending_count() == 0
    client2._spool.close()
