"""Toolkit-free unit tests for anonymous PostHog analytics, scrubbing, and crash reporting."""

from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path
from typing import Any

from posthog import Posthog

from nulz import TELEMETRY_API_KEY, TELEMETRY_HOST, analytics, logfile, settings
from nulz._analytics_scrub import (
    ExceptionRateLimiter,
    FatalNativeCrashError,
    read_and_clear_crash_log,
    scrub_event,
    scrub_path,
    scrub_text,
)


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
    assert TELEMETRY_API_KEY.startswith("phc_")
    assert analytics.is_env_disabled({}) is False
    assert analytics.is_env_disabled({"DO_NOT_TRACK": "1"}) is True
    assert analytics.is_env_disabled({"NULZ_TELEMETRY": "0"}) is True
    assert analytics.is_env_disabled({"NULZ_TELEMETRY": "false"}) is True
    assert analytics.is_env_disabled({"CI": "true"}) is True
    assert analytics.is_env_disabled({"PYTEST_CURRENT_TEST": "x"}) is True

    host, key = analytics.resolve_endpoint({})
    assert host == "https://ingest.nulz.org"
    assert key == TELEMETRY_API_KEY

    host2, key2 = analytics.resolve_endpoint(
        {"NULZ_TELEMETRY_HOST": "https://custom.nulz.org/", "NULZ_TELEMETRY_API_KEY": "phc_test"}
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
            _raise_error(ValueError(r"Failed to open C:\Users\alice\roms\secret.bin"))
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
    assert "alice" not in primary["value"]
    assert "<user_home>" in primary["value"]
    frames = primary["stacktrace"]["frames"]
    assert frames
    for frame in frames:
        assert "vars" not in frame
        assert "locals" not in frame
        assert "context_line" not in frame
        assert "/Users/" not in str(frame.get("filename", ""))
        assert "/Users/" not in str(frame.get("abs_path", ""))


def test_scrub_paths_and_rate_limiting() -> None:
    root = Path("/Users/dev/src/studio")
    assert scrub_path("/Users/dev/src/studio/nulz/rom/engine.py", project_root=root) == (
        "nulz/rom/engine.py"
    )
    assert scrub_path(r"C:\Users\bob\AppData\Local\Temp\_MEI12345\nulz\app.py") == (
        "<bundle>/nulz/app.py"
    )
    assert scrub_path("/home/carol/.venv/lib/python3.11/site-packages/posthog/client.py") == (
        "<site-packages>/posthog/client.py"
    )
    assert "bob" not in scrub_text(r"bad path C:\Users\bob\secret.bin")
    assert "carol" not in scrub_text("failed at /home/carol/tuning/car.rom")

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
    # Duplicate within 60s window dropped.
    assert scrub_event(dict(sample), limiter=limiter) is None
    # After 60s window passes, allowed again up to max_per_session.
    now[0] += 61.0
    assert scrub_event(dict(sample), limiter=limiter) is not None
    now[0] += 61.0
    assert scrub_event(dict(sample), limiter=limiter) is not None
    now[0] += 61.0
    # 4th exceeds max_per_session=3.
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
        assert client.had_unhandled_error is True
    finally:
        client.shutdown()

    # Empty crash.log is cleaned up on clean shutdown.
    assert not crash_log.exists()
    assert len(captured) == 1
    props = captured[0]["properties"]
    assert props["source"] == "faulthandler"
    assert props["$exception_level"] == "fatal"
    assert "ivan" not in props["native_traceback"]
    assert "<user_home>" in props["native_traceback"]
    assert captured[0]["properties"]["$exception_list"][0]["type"] == FatalNativeCrashError.__name__

    # Missing file returns None safely.
    assert read_and_clear_crash_log(crash_log) is None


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

    client.set_enabled(False)
    assert not client.is_active
    client.track("should_not_send")
    assert len(captured) == 1

    # Client that raises inside capture must stay fail-silent.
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


def test_official_plugin_sanitization_and_settings_persistence(tmp_path: Path) -> None:
    assert analytics.sanitize_plugin_id("subaru") == "subaru"
    assert analytics.sanitize_plugin_id("dbc_can") == "dbc_can"
    assert analytics.sanitize_plugin_id("private.secret.ecu") == "custom"
    assert analytics.sanitize_plugin_id("") == "none"
    assert analytics.filter_official_plugins(["subaru", "private.pack", "dbc_can"]) == [
        "dbc_can",
        "subaru",
    ]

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
