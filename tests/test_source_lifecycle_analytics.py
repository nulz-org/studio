"""Tests for source lifecycle cleanup, disconnect classification, and protocol telemetry (#193)."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, cast
from unittest import mock

from nulz_studio_sdk.protocols import NegativeResponseError

from nulz import analytics, controller
from nulz.diagnostics import DiagnosticTargetSpec
from nulz.inbox import Envelope, Origin, ProtocolTargetReady, WorkerExited
from nulz.protocols.base import ProtocolParameter, ProtocolSession
from nulz.replay import ReplayLoaded, load_replay
from nulz.sources import SourceStatus
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportProvider,
)

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


class _DummyThread:
    def __init__(self, *, alive: bool = False, name: str = "dummy-worker") -> None:
        self._alive = alive
        self.name = name

    def start(self) -> None:
        pass

    def is_alive(self) -> bool:
        return self._alive


class _FailingOpenTransportProvider(TransportProvider):
    provider_id = "sm2"
    display_name = "SM2 Stub"
    capabilities = TransportCapabilities(can_frames=True)

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def live_can_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def default_config(self) -> TransportConfig:
        return TransportConfig(provider_id="sm2", interface="can", channel="SM2:0")

    def open(self, config: TransportConfig) -> TransportConnection:
        raise self._exc


class _StubConnection(TransportConnection):
    def __init__(self) -> None:
        super().__init__(TransportConfig(provider_id="sm2", interface="can", channel="SM2:0"))
        self._open = True

    def open(self) -> None:
        self._open = True

    @property
    def is_open(self) -> bool:
        return self._open

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del can_id, data, is_extended_id, is_remote_frame, timeout_s

    def recv_frame(self, timeout_s: float = 0.1) -> Any:
        del timeout_s
        return None

    def close(self) -> None:
        self._open = False


class _StubProtocolSession(ProtocolSession):
    protocol_id = "obd2"

    def __init__(
        self,
        connection: TransportConnection,
        *,
        open_exc: Exception | None = None,
        poll_exc: Exception | None = None,
        ready_ev: threading.Event | None = None,
        drop_ev: threading.Event | None = None,
    ) -> None:
        super().__init__(connection)
        self._open_exc = open_exc
        self._poll_exc = poll_exc
        self._ready_ev = ready_ev
        self._drop_ev = drop_ev

    def open(self) -> None:
        if self._open_exc is not None:
            raise self._open_exc

    def close(self) -> None:
        pass

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return ()

    def channel_defs(self) -> tuple[ProtocolParameter, ...]:
        return ()

    def poll_once(self, timeout_s: float = 0.35) -> Any:
        if self._ready_ev is not None:
            self._ready_ev.set()
        if self._drop_ev is not None:
            self._drop_ev.wait(timeout=2.0)
        if self._poll_exc is not None:
            raise self._poll_exc
        return None


def _make_controller(tmp_path: Path) -> controller.DashboardController:
    return controller.DashboardController(settings_path=tmp_path / "settings.json")


def _capture_events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []

    def _rec(name: str, props: dict[str, Any] | None = None) -> None:
        events.append((name, dict(props or {})))

    monkeypatch.setattr(analytics, "track", _rec)
    return events


def _pump_until_source_state(
    ctrl: controller.DashboardController,
    wanted: set[str],
    *,
    max_iters: int = 200,
) -> None:
    import time

    for _ in range(max_iters):
        ctrl.pump()
        if ctrl.source_state in wanted:
            return
        time.sleep(0.01)


def test_failed_connect_clears_worker_and_emits_no_phantom_disconnect_on_switch_or_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _capture_events(monkeypatch)
    ctrl = _make_controller(tmp_path)
    ctrl.transport_registry.register(
        _FailingOpenTransportProvider(TransportError("no scanmatik device found"))
    )

    assert ctrl.start_pcan("SM2:0", provider_id="sm2", interface="can") is True
    _pump_until_source_state(ctrl, {"error"})
    ctrl.pump()

    assert ctrl.worker is None
    assert ctrl.control_requests is None
    assert ctrl.stop_event is None
    assert ctrl.active_source_port is None

    # Simulate Settings switching adapter to j2534/can after the failed sm2/can attempt.
    ctrl.transport_provider = "j2534"
    ctrl.transport_interface = "can"
    ctrl.request_close()

    names = [name for name, _ in events]
    assert names == ["source_connect_started", "source_connect_failed"]
    assert events[0][1]["transport"] == "sm2"
    assert events[0][1]["protocol"] == "can"
    assert events[1][1] == {
        "transport": "sm2",
        "protocol": "can",
        "error_kind": "device_not_found",
    }


def test_failed_connect_then_replay_open_and_close_emits_no_phantom_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _capture_events(monkeypatch)
    ctrl = _make_controller(tmp_path)
    ctrl.transport_registry.register(
        _FailingOpenTransportProvider(PermissionError("access denied"))
    )

    assert ctrl.start_pcan("SM2:0", provider_id="sm2", interface="can") is True
    _pump_until_source_state(ctrl, {"error"})
    ctrl.pump()

    csv_log = tmp_path / "sample.csv"
    csv_log.write_text("Time,RPM\n0.0,1000\n0.5,1500\n", encoding="utf-8")
    assert ctrl.start_replay(csv_log) is True
    _pump_until_source_state(ctrl, {"connected"})
    ctrl.pump()

    # Wait briefly for replay-loader WorkerExited to be processed as well.
    import time

    for _ in range(50):
        ctrl.pump()
        if ctrl.worker is None:
            break
        time.sleep(0.01)

    assert ctrl.player is not None
    assert ctrl.worker is None

    # Closing replay / shutting down must not emit phantom source_disconnected.
    ctrl.stop_source()
    ctrl.request_close()

    names = [name for name, _ in events]
    assert names == ["source_connect_started", "source_connect_failed", "replay_opened"]
    assert events[1][1]["error_kind"] == "permission_denied"


def test_direct_open_replay_then_stop_emits_no_phantom_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _capture_events(monkeypatch)
    ctrl = _make_controller(tmp_path)
    ctrl.transport_provider = "sm2"
    ctrl.transport_interface = "can"

    csv_log = tmp_path / "clip.csv"
    csv_log.write_text("Time,RPM\n0.0,1000\n0.5,1500\n", encoding="utf-8")
    loaded: list[Any] = []
    load_replay(csv_log, loaded.append)
    timeline = next(ev.timeline for ev in loaded if isinstance(ev, ReplayLoaded))

    ctrl.open_replay(timeline)
    ctrl.stop_source()

    names = [name for name, _ in events]
    assert names == ["replay_opened"]


def test_replay_load_failure_is_not_classified_as_source_connect_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _capture_events(monkeypatch)
    ctrl = _make_controller(tmp_path)
    ctrl.transport_provider = "sm2"
    ctrl.transport_interface = "can"
    bus_events: list[str] = []
    ctrl.add_bus_lifecycle_listener(bus_events.append)

    missing = tmp_path / "does_not_exist.csv"
    assert ctrl.start_replay(missing) is True
    _pump_until_source_state(ctrl, {"error"})

    import time

    for _ in range(50):
        ctrl.pump()
        if ctrl.worker is None:
            break
        time.sleep(0.01)

    ctrl.stop_source()

    assert events == []
    assert bus_events == []
    assert ctrl.worker is None
    assert ctrl.replay_loading is None


def test_runtime_drop_emits_source_disconnected_error_not_connect_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _capture_events(monkeypatch)
    ctrl = _make_controller(tmp_path)
    ctrl.thread_factory = cast("Any", lambda **_kw: _DummyThread(alive=True))

    assert ctrl.start_pcan("SM2:0", provider_id="sm2", interface="can") is True
    port = ctrl.active_source_port
    assert port is not None

    port.post(SourceStatus("connected", "sm2:can:SM2:0", at=1.0))
    ctrl.pump()

    port.post(SourceStatus("error", "sm2/can receive failed: USB disconnected", at=2.0))
    ctrl.pump()

    assert ctrl.worker is None
    assert ctrl.control_requests is None

    # Follow-up stop_source / shutdown must NOT emit a second source_disconnected.
    ctrl.stop_source()

    names = [name for name, _ in events]
    assert names == ["source_connect_started", "source_connected", "source_disconnected"]
    assert events[2][1] == {
        "transport": "sm2",
        "protocol": "can",
        "reason": "error",
        "error_kind": "device_disconnected",
    }


def test_unexpected_worker_exit_without_source_status_is_classified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _capture_events(monkeypatch)
    ctrl = _make_controller(tmp_path)
    ctrl.thread_factory = cast("Any", lambda **_kw: _DummyThread(alive=True))

    # Case 1: Worker crashes before connecting.
    assert ctrl.start_pcan("SM2:0", provider_id="sm2", interface="can") is True
    port1 = ctrl.active_source_port
    assert port1 is not None
    port1.post(
        WorkerExited(at=1.0, detail="TimeoutError: bus init timed out", error_kind="timeout")
    )
    ctrl.pump()
    assert ctrl.worker is None
    assert ctrl.control_requests is None

    # Case 2: Worker crashes after connecting.
    assert ctrl.start_pcan("SM2:0", provider_id="sm2", interface="can") is True
    port2 = ctrl.active_source_port
    assert port2 is not None
    port2.post(SourceStatus("connected", "sm2:can:SM2:0", at=2.0))
    ctrl.pump()
    port2.post(WorkerExited(at=3.0, detail="OSError: read failed", error_kind="io_error"))
    ctrl.pump()
    ctrl.stop_source()

    assert [(name, props.get("reason"), props.get("error_kind")) for name, props in events] == [
        ("source_connect_started", None, None),
        ("source_connect_failed", None, "timeout"),
        ("source_connect_started", None, None),
        ("source_connected", None, None),
        ("source_disconnected", "error", "io_error"),
    ]


def test_protocol_polling_connect_failure_runtime_drop_and_user_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _capture_events(monkeypatch)
    ctrl = _make_controller(tmp_path)

    target = DiagnosticTargetSpec(
        target_id="ecm.obd2",
        name="Engine (OBD-II)",
        protocol_id="obd2",
        transport_hint="can",
        supports_live_polling=True,
    )

    class _OkTransport(TransportProvider):
        provider_id = "sm2"
        display_name = "SM2 Stub"
        capabilities = TransportCapabilities(can_frames=True)

        def supported_interfaces(self) -> tuple[str, ...]:
            return ("can",)

        def default_config(self) -> TransportConfig:
            return TransportConfig(provider_id="sm2", interface="can", channel="SM2:0")

        def open(self, config: TransportConfig) -> TransportConnection:
            return _StubConnection()

    ctrl.transport_registry.register(_OkTransport())

    # 1) Protocol connect failure with empty TimeoutError() must NOT drop source_connect_failed.
    with mock.patch.object(
        ctrl.protocol_registry,
        "create_session",
        side_effect=lambda _pid, conn, **_kw: _StubProtocolSession(conn, open_exc=TimeoutError()),
    ):
        assert ctrl.start_protocol_target(target, provider_id="sm2", interface="can", channel="0")
        _pump_until_source_state(ctrl, {"error"})
        ctrl.pump()

    assert events[-2][0] == "source_connect_started"
    assert events[-2][1]["protocol"] == "obd2"
    assert events[-1] == (
        "source_connect_failed",
        {"transport": "sm2", "protocol": "obd2", "error_kind": "timeout"},
    )

    # 2) Protocol connected -> user stop_source() must report actual protocol ("obd2"), not "can".
    events.clear()
    ready_ev = threading.Event()
    drop_ev = threading.Event()
    with mock.patch.object(
        ctrl.protocol_registry,
        "create_session",
        side_effect=lambda _pid, conn, **_kw: _StubProtocolSession(
            conn, ready_ev=ready_ev, drop_ev=drop_ev
        ),
    ):
        assert ctrl.start_protocol_target(target, provider_id="sm2", interface="can", channel="0")
        _pump_until_source_state(ctrl, {"connected"})
        ctrl.stop_source()
        drop_ev.set()

    assert [name for name, _ in events] == [
        "source_connect_started",
        "source_connected",
        "source_disconnected",
    ]
    assert events[1][1]["protocol"] == "obd2"
    assert events[2][1] == {
        "transport": "sm2",
        "protocol": "obd2",
        "reason": "user",
    }

    # 3) Protocol connected -> runtime drop emits source_disconnected(reason="error").
    events.clear()
    gen = ctrl.generation
    origin = Origin("protocol", 99, gen)
    conn = _StubConnection()
    sess = _StubProtocolSession(conn)
    from nulz._protocol_live_helpers import _ProtocolSessionSync

    ctrl._source_session = mock.MagicMock()
    from nulz._source_analytics import SourceSessionState

    ctrl._source_session = SourceSessionState(gen, "protocol", "sm2", "obd2", connected=False)
    ready_evt = ProtocolTargetReady(
        generation=gen,
        session_id="proto-99",
        target_id=target.target_id,
        display_name=target.name,
        protocol_id="obd2",
        transport_hint="can",
        connection=conn,
        session=sess,
        stop_event=threading.Event(),
        worker=threading.current_thread(),
        port=ctrl.inbox.producer(origin),
        ecu_info=None,
        poll_interval_s=0.1,
        sync=_ProtocolSessionSync(),
        channel_defs=(),
        uses_controller_logger_def=False,
    )
    ctrl._handle_protocol_target_ready(
        Envelope(origin=origin, sequence=1, accepted_at=1.0, event=ready_evt),
        ready_evt,
    )
    ctrl._handle_protocol_worker_exited(
        Envelope(
            origin=origin,
            sequence=2,
            accepted_at=2.0,
            event=WorkerExited(
                at=2.0,
                detail="NRC 0x22",
                error_kind=analytics.classify_source_error(NegativeResponseError(0x22, 0x22)),
            ),
        ),
        WorkerExited(at=2.0, detail="NRC 0x22", error_kind="negative_response"),
    )
    assert events == [
        (
            "source_connected",
            {
                "transport": "sm2",
                "protocol": "obd2",
                "listen_only": False,
                "channel_count": len(ctrl.catalog) if ctrl.catalog is not None else 0,
            },
        ),
        (
            "source_disconnected",
            {
                "transport": "sm2",
                "protocol": "obd2",
                "reason": "error",
                "error_kind": "negative_response",
            },
        ),
    ]


def test_demo_source_reports_consistent_protocol_across_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _capture_events(monkeypatch)
    ctrl = _make_controller(tmp_path)
    ctrl.thread_factory = cast("Any", lambda **_kw: _DummyThread(alive=True))

    assert ctrl.start_demo(source_id="universal") is True
    port = ctrl.active_source_port
    assert port is not None
    port.post(SourceStatus("connected", "demo: universal", at=1.0))
    ctrl.pump()
    ctrl.stop_source()

    assert [name for name, _ in events] == [
        "source_connect_started",
        "source_connected",
        "source_disconnected",
    ]
    assert [props["protocol"] for _, props in events] == ["universal", "universal", "universal"]
    assert [props["transport"] for _, props in events] == ["demo", "demo", "demo"]


def test_runtime_recv_exception_preserves_cause_error_kind_instead_of_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_transport recv exceptions preserve Sm2/J2534 cause rather than collapsing to io_error."""
    events = _capture_events(monkeypatch)
    ctrl = _make_controller(tmp_path)

    class Sm2DisconnectedError(RuntimeError):
        pass

    class _DroppingConn(_StubConnection):
        def recv_frame(self, timeout_s: float = 0.1) -> Any:
            del timeout_s
            cause = Sm2DisconnectedError("adapter unplugged")
            raise TransportError("SM2 link dropped") from cause

    class _DroppingProvider(TransportProvider):
        provider_id = "sm2"
        display_name = "SM2 Stub"
        capabilities = TransportCapabilities(can_frames=True)

        def supported_interfaces(self) -> tuple[str, ...]:
            return ("can",)

        def live_can_interfaces(self) -> tuple[str, ...]:
            return ("can",)

        def default_config(self) -> TransportConfig:
            return TransportConfig(provider_id="sm2", interface="can", channel="SM2:0")

        def open(self, config: TransportConfig) -> TransportConnection:
            del config
            return _DroppingConn()

    ctrl.transport_registry.register(_DroppingProvider())
    assert ctrl.start_pcan("SM2:0", provider_id="sm2", interface="can") is True
    _pump_until_source_state(ctrl, {"error"})
    ctrl.pump()

    disc_events = [props for name, props in events if name == "source_disconnected"]
    assert len(disc_events) == 1
    assert disc_events[0]["reason"] == "error"
    assert disc_events[0]["error_kind"] == "device_disconnected"
