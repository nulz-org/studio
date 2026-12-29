"""Unit tests for SSM2 init caching, capability filtering, init errors, and poll retry."""

from __future__ import annotations

import logging
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz._protocol_live_helpers import (
    _ProtocolSessionSync,
    prepare_primary_session_params,
    run_protocol_poll_loop,
)
from nulz.controller import DashboardController, PumpBudget
from nulz.diagnostics import EcuToolsProvider, SsmLtvProfile
from nulz.inbox import Inbox, Notice, Origin, ProtocolNotice
from nulz.plugins import create_plugin_host
from nulz.plugins.subaru.plugin import SUBARU_SSM_ECU_TARGET
from nulz.protocols import (
    SSM_CMD_CAN_ECU_INIT,
    SSM_CMD_ECU_INIT,
    SSM_RESP_CAN_ECU_INIT,
    SSM_RESP_ECU_INIT,
    EcuInfo,
    LoggerSwitchDef,
    LoggerXmlDefinition,
    NegativeResponseError,
    ProtocolError,
    ProtocolParameter,
    ProtocolSample,
    ProtocolSession,
    RomRaiderLoggerXmlProvider,
    SsmProtocol,
)
from nulz.protocols.logger_xml_models import _capability_matches
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportProvider,
)
from nulz.transport.serial_kline import SerialKlineTransport
from tests._protocols_helpers import (
    SAMPLE_LOGGER_XML,
    _FakeKlineSsmSerial,
    _IsoTpLoopbackEcuConnection,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def _isolated_subaru_host():
    return create_plugin_host(
        include_entry_points=False,
        plugin_dirs=(),
        enabled_ids=("subaru",),
    )


def _wait_until(
    ctrl: DashboardController,
    predicate: Any,
    *,
    notices: list[Notice] | None = None,
    timeout_s: float = 3.0,
) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        res = ctrl.pump_step(PumpBudget(max_ns=0))
        if notices is not None and res.notices:
            notices.extend(res.notices)
        if predicate():
            return True
        time.sleep(0.01)
    res = ctrl.pump_step(PumpBudget(max_ns=0))
    if notices is not None and res.notices:
        notices.extend(res.notices)
    return bool(predicate())


class _TrackingIsoTpTransportProvider(TransportProvider):
    provider_id = "sim-isotp"
    name = "Sim ISO-TP"
    capabilities = TransportCapabilities(can_frames=True, isotp_native=False, kline_bytes=False)

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.opened: list[_IsoTpLoopbackEcuConnection] = []
        self.close_counts: list[int] = []

    def probe_devices(self):
        return ()

    def open(self, config: TransportConfig) -> TransportConnection:
        del config
        conn = _IsoTpLoopbackEcuConnection(self._handler)
        idx = len(self.close_counts)
        self.close_counts.append(0)
        orig_close = conn.close

        def _counted_close() -> None:
            self.close_counts[idx] += 1
            orig_close()

        conn.close = _counted_close  # type: ignore[method-assign]
        self.opened.append(conn)
        return conn


class _DummyConn(TransportConnection):
    def __init__(self, *, listen_only: bool = False) -> None:
        super().__init__(
            TransportConfig(
                provider_id="sim",
                interface="can",
                channel="sim0",
                listen_only=listen_only,
            )
        )
        self._open = True

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False


class _ScriptedPollSession(ProtocolSession):
    protocol_id = "ssm"

    def __init__(
        self,
        connection: TransportConnection,
        actions: list[ProtocolSample | Exception],
        *,
        on_poll_start: Any = None,
    ) -> None:
        super().__init__(connection)
        self._actions = list(actions)
        self._on_poll_start = on_poll_start
        self.calls = 0
        self._open = True

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return (ProtocolParameter(key="ssm:P8", param_id="P8", label="Engine Speed", unit="RPM"),)

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        idx = self.calls
        self.calls += 1
        if callable(self._on_poll_start):
            self._on_poll_start(idx)
        action = self._actions[idx] if idx < len(self._actions) else self._actions[-1]
        if isinstance(action, Exception):
            raise action
        return action


class _NonSsmReadInfoFailSession(ProtocolSession):
    protocol_id = "custom_proto"

    def __init__(self, connection: TransportConnection) -> None:
        super().__init__(connection)
        self._open = True
        self.discover_called = 0

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return (ProtocolParameter(key="custom:rpm", param_id="rpm", label="RPM", unit="rpm"),)

    def default_poll_keys(self) -> tuple[str, ...]:
        return ("custom:rpm",)

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        del timeout_s
        raise ProtocolError("Mode 09 not supported")

    def discover_parameters(self) -> tuple[ProtocolParameter, ...]:
        self.discover_called += 1
        return self.available_parameters()

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(
            protocol_id=self.protocol_id, timestamp=time.monotonic(), values={"custom:rpm": 1200.0}
        )


class SsmLiveLifecycleTests(unittest.TestCase):
    def _make_ssm_handler(
        self,
        ram_map: dict[int, int],
        *,
        transport_mode: str = "can",
        cap_bytes: bytes = bytes([0xF0]),
        init_calls: list[int] | None = None,
        a8_calls: list[list[int]] | None = None,
        a8_hook: Callable[[list[int]], bytes | None] | None = None,
    ):
        init_body = bytes.fromhex("123456") + bytes.fromhex("4B12784007") + cap_bytes

        def handler(req: bytes) -> bytes:
            cmd = req[0]
            if cmd == SSM_CMD_CAN_ECU_INIT:
                if init_calls is not None:
                    init_calls.append(cmd)
                return (
                    bytes([SSM_RESP_CAN_ECU_INIT]) + init_body
                    if transport_mode == "can"
                    else b"\x7f\xaa\x11"
                )
            if cmd == SSM_CMD_ECU_INIT:
                if init_calls is not None:
                    init_calls.append(cmd)
                return (
                    bytes([SSM_RESP_ECU_INIT]) + init_body
                    if transport_mode == "kline"
                    else b"\x7f\xbf\x11"
                )
            if cmd == 0xA8:
                addrs = [int.from_bytes(req[pos : pos + 3], "big") for pos in range(2, len(req), 3)]
                if a8_calls is not None:
                    a8_calls.append(addrs)
                if callable(a8_hook):
                    override = a8_hook(addrs)
                    if override is not None:
                        return override
                return bytes([0xE8]) + bytes(ram_map.get(a, 0) for a in addrs)
            return bytes([0x7F, cmd, 0x11])

        return handler

    def test_discover_parameters_reuses_cached_ecu_init_over_can_and_kline(self) -> None:
        defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        ram_map = {0x000008: 128, 0x00000E: 0x3E, 0x00000F: 0x80, 0x000010: 60}

        # 1. CAN: read_ecu_info() + repeated discover_parameters() issues 0xAA exactly once.
        can_inits: list[int] = []
        can_conn = _IsoTpLoopbackEcuConnection(
            self._make_ssm_handler(ram_map, transport_mode="can", init_calls=can_inits)
        )
        ssm_can = SsmProtocol().create_session(can_conn, logger_def=defn, transport_mode="can")
        with ssm_can:
            info = ssm_can.read_ecu_info()
            self.assertEqual(info.ecu_id, "4B12784007")
            self.assertEqual(can_inits, [SSM_CMD_CAN_ECU_INIT])
            params1 = ssm_can.discover_parameters()
            params2 = ssm_can.discover_parameters()
            self.assertEqual(can_inits, [SSM_CMD_CAN_ECU_INIT])
            self.assertEqual(
                {p.key for p in params1},
                {"ssm:P2", "ssm:P8", "ssm:P9", "ssm:E2", "ssm:S10"},
            )
            self.assertEqual(params1, params2)

        # Re-opening after close() clears cache and performs a fresh ecu_init().
        with ssm_can:
            self.assertIsNone(ssm_can.init_info)
            ssm_can.discover_parameters()
            self.assertEqual(can_inits, [SSM_CMD_CAN_ECU_INIT, SSM_CMD_CAN_ECU_INIT])

        # 2. K-Line: read_ecu_info() + discover_parameters() issues 0xBF exactly once.
        kline_inits: list[int] = []
        kline_ser = _FakeKlineSsmSerial(
            self._make_ssm_handler(ram_map, transport_mode="kline", init_calls=kline_inits)
        )
        kline_prov = SerialKlineTransport(serial_factory=lambda *_a, **_kw: kline_ser)
        with kline_prov.open(
            TransportConfig(provider_id="serial-kline", interface="ssm", channel="COM4")
        ) as kconn:
            ssm_k = SsmProtocol().create_session(kconn, logger_def=defn)
            with ssm_k:
                ssm_k.read_ecu_info()
                ssm_k.discover_parameters()
                self.assertEqual(kline_inits, [SSM_CMD_ECU_INIT])

        # 3. Primary controller session sends 0xAA once and polls only supported PIDs (no P99).
        live_inits: list[int] = []
        live_a8: list[list[int]] = []
        host = _isolated_subaru_host()
        tp = _TrackingIsoTpTransportProvider(
            self._make_ssm_handler(
                ram_map,
                transport_mode="can",
                init_calls=live_inits,
                a8_calls=live_a8,
            )
        )
        host.transports.register(tp)
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            ctrl.load_logger_xml(defn)
            try:
                self.assertTrue(
                    ctrl.start_protocol_target(
                        SUBARU_SSM_ECU_TARGET,
                        channel="sim0",
                        provider_id="sim-isotp",
                        interface="can",
                        poll_interval_s=0.01,
                    )
                )
                self.assertTrue(
                    _wait_until(
                        ctrl,
                        lambda: (
                            ctrl.primary_protocol_session() is not None
                            and ctrl.model.value("ssm:P8") is not None
                        ),
                    )
                )
                self.assertEqual(live_inits, [SSM_CMD_CAN_ECU_INIT])
                self.assertAlmostEqual(float(ctrl.model.value("ssm:P8") or 0.0), 4000.0, places=1)
                self.assertTrue(live_a8)
                # Unsupported P99 address (0x000099) must never be queried.
                self.assertTrue(all(0x000099 not in addrs for addrs in live_a8))
            finally:
                ctrl.close(timeout=2.0)

    def test_capability_matches_and_uninitialized_ssm_avoid_wildcard_pid_selection(self) -> None:
        self.assertFalse(_capability_matches(None, 8, 7))
        self.assertTrue(_capability_matches(None, 8, 7, allow_unfiltered=True))
        self.assertTrue(_capability_matches(None, None, None))
        self.assertTrue(_capability_matches(bytes(8) + bytes([0x80]), 8, 7))
        self.assertFalse(_capability_matches(bytes(8) + bytes([0x00]), 8, 7))

        defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        # Capability-gated PIDs are NOT wildcard-matched when capability_bytes is None.
        self.assertEqual(defn.parameters_for_ecu(capability_bytes=None), ())
        # Explicit allow_unfiltered=True keeps offline catalog browsing intact.
        unfiltered_keys = {
            p.key for p in defn.parameters_for_ecu(capability_bytes=None, allow_unfiltered=True)
        }
        self.assertEqual(unfiltered_keys, {"ssm:P2", "ssm:P8", "ssm:P9", "ssm:P99", "ssm:S10"})

        # Even if logger_def includes an unfiltered switch (no ecubyteindex),
        # uninitialized SsmSession.default_poll_keys() stays empty and poll_once() skips gated PIDs.
        mixed_def = LoggerXmlDefinition(
            parameters=defn.parameters,
            ecu_params=defn.ecu_params,
            switches=(
                *defn.switches,
                LoggerSwitchDef(id="S_FREE", name="Unfiltered", address=0x61, bit=1),
            ),
        )
        a8_sent: list[bytes] = []

        def reject_all(req: bytes) -> bytes:
            if req[0] == 0xA8:
                a8_sent.append(req)
            return bytes([0x7F, req[0], 0x21])

        conn = _IsoTpLoopbackEcuConnection(reject_all)
        ssm_gated = SsmProtocol().create_session(conn, logger_def=defn, transport_mode="can")
        with ssm_gated:
            self.assertEqual(ssm_gated.available_parameters(), ())
            self.assertEqual(ssm_gated.default_poll_keys(), ())
            sample = ssm_gated.poll_once()
            self.assertEqual(sample.values, {})
            self.assertEqual(a8_sent, [])

        ssm_mixed = SsmProtocol().create_session(conn, logger_def=mixed_def, transport_mode="can")
        with ssm_mixed:
            self.assertEqual([p.key for p in ssm_mixed.available_parameters()], ["ssm:S_FREE"])
            self.assertEqual(ssm_mixed.default_poll_keys(), ())

    def test_primary_ssm_init_error_surfaces_and_never_polls_unfiltered_pids(self) -> None:
        defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        init_attempts: list[int] = []
        a8_attempts: list[bytes] = []

        def failing_init_ecu(req: bytes) -> bytes:
            if req[0] in (SSM_CMD_CAN_ECU_INIT, SSM_CMD_ECU_INIT):
                init_attempts.append(req[0])
                # NRC 0x21 (busyRepeatRequest) -> fails ecu_init without 0xBF fallback.
                return bytes([0x7F, req[0], 0x21])
            if req[0] == 0xA8:
                a8_attempts.append(req)
            return bytes([0x7F, req[0], 0x11])

        host = _isolated_subaru_host()
        tp = _TrackingIsoTpTransportProvider(failing_init_ecu)
        host.transports.register(tp)

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            ctrl.load_logger_xml(defn)
            notices: list[Notice] = []
            try:
                self.assertTrue(
                    ctrl.start_protocol_target(
                        SUBARU_SSM_ECU_TARGET,
                        channel="sim0",
                        provider_id="sim-isotp",
                        interface="can",
                        poll_interval_s=0.01,
                    )
                )
                self.assertTrue(
                    _wait_until(
                        ctrl,
                        lambda: (
                            not ctrl.has_primary_protocol_session() and ctrl.source_state == "error"
                        ),
                        notices=notices,
                        timeout_s=3.0,
                    )
                )
                self.assertTrue(ctrl.drain_until_idle(timeout=2.0))
                # Init attempted once (no duplicate discover_parameters init), zero 0xA8 polls.
                self.assertEqual(init_attempts, [SSM_CMD_CAN_ECU_INIT])
                self.assertEqual(a8_attempts, [])
                self.assertIn("ssm2", ctrl.source_detail.lower())
                error_notices = [
                    n for n in notices if n.kind == "protocol" and n.severity == "error"
                ]
                self.assertTrue(error_notices)
                self.assertIn("ssm2", error_notices[-1].detail.lower())
                self.assertEqual(tp.close_counts, [1])
            finally:
                ctrl.close(timeout=2.0)

        # Direct prepare_primary_session_params: non-SSM read_ecu_info error remains non-fatal,
        # while SSM init error propagates cleanly (unless cancelled via stop_ev).
        log = logging.getLogger("test.ssm.lifecycle")
        non_ssm = _NonSsmReadInfoFailSession(_DummyConn())
        info = prepare_primary_session_params(non_ssm, threading.Event(), log=log)
        self.assertIsNone(info)
        self.assertEqual(non_ssm.discover_called, 1)
        self.assertEqual(non_ssm.selected_parameters(), ("custom:rpm",))

        def _raise_timeout(_req: bytes) -> bytes:
            raise TransportError("timeout")

        ssm_fail = SsmProtocol().create_session(
            _IsoTpLoopbackEcuConnection(_raise_timeout),
            logger_def=defn,
            transport_mode="can",
        )
        with ssm_fail:
            with self.assertRaises(ProtocolError) as ctx:
                prepare_primary_session_params(ssm_fail, threading.Event(), log=log)
            self.assertIn("SSM2 ECU init failed", str(ctx.exception))
            self.assertEqual(ssm_fail.selected_parameters(), ())

            cancelled = threading.Event()
            cancelled.set()
            self.assertIsNone(prepare_primary_session_params(ssm_fail, cancelled, log=log))

    def test_live_ssm_session_retries_transient_poll_errors_and_recovers(self) -> None:
        defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        ram_map = {0x000008: 128, 0x00000E: 0x3E, 0x00000F: 0x80, 0x000010: 60}
        poll_attempt = [0]

        def flaky_a8(addrs: list[int]) -> bytes | None:
            del addrs
            poll_attempt[0] += 1
            n = poll_attempt[0]
            if n == 2:
                # Transient invalid/busy reply -> ProtocolError
                return b"\x7f\xa8\x21"
            if n == 3:
                # Transient transport glitch -> wrapped in ProtocolError
                raise TransportError("transient K-Line/CAN framing glitch")
            if n == 4:
                # Recovered with updated RPM = 4500 (0x4650 / 4)
                ram_map[0x00000E] = 0x46
                ram_map[0x00000F] = 0x50
            if n == 6:
                # Second isolated transient failure after recovery must also recover
                return b"\x7f\xa8\x21"
            if n >= 7:
                ram_map[0x00000E] = 0x4E
                ram_map[0x00000F] = 0x20  # 5000 RPM
            return None

        host = _isolated_subaru_host()
        tp = _TrackingIsoTpTransportProvider(
            self._make_ssm_handler(ram_map, transport_mode="can", a8_hook=flaky_a8)
        )
        host.transports.register(tp)

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            ctrl.load_logger_xml(defn)
            notices: list[Notice] = []
            try:
                self.assertTrue(
                    ctrl.start_protocol_target(
                        SUBARU_SSM_ECU_TARGET,
                        channel="sim0",
                        provider_id="sim-isotp",
                        interface="can",
                        poll_interval_s=0.01,
                    )
                )
                self.assertTrue(
                    _wait_until(
                        ctrl,
                        lambda: (ctrl.model.value("ssm:P8") or 0.0) >= 4999.0,
                        notices=notices,
                        timeout_s=3.0,
                    )
                )
                self.assertTrue(ctrl.has_primary_protocol_session())
                self.assertEqual(ctrl.source_state, "connected")

                proto_notices = [n for n in notices if n.kind == "protocol"]
                warnings = [n for n in proto_notices if n.severity == "warning"]
                infos = [n for n in proto_notices if n.severity == "info"]
                # First streak (2 errors) emits 1 warning + 1 recovery; second streak within the
                # 5 s cooldown still recovers cleanly without spamming another toast pair.
                self.assertEqual(len(warnings), 1)
                self.assertEqual(len(infos), 1)
                self.assertIn("retrying", warnings[0].detail.lower())
                self.assertIn("recovered after 2 transient errors", infos[0].detail.lower())
            finally:
                ctrl.close(timeout=2.0)

    def test_poll_loop_exhausts_bounded_retries_and_skips_non_retryable_or_borrowed(self) -> None:
        # 1. Exhausts bounded retries (max_consecutive_errors=3), emits 1 warning, then raises.
        inbox = Inbox()
        port = inbox.producer(Origin("protocol", 1, 1))
        sync = _ProtocolSessionSync()
        stop_ev = threading.Event()
        errors_seen: list[tuple[int, int]] = []
        sess = _ScriptedPollSession(
            _DummyConn(),
            [
                ProtocolError("glitch 1"),
                ProtocolError("glitch 2"),
                ProtocolError("glitch 3"),
            ],
        )
        with self.assertRaises(ProtocolError) as ctx:
            run_protocol_poll_loop(
                session=sess,
                stop_ev=stop_ev,
                sync=sync,
                port=port,
                interval=0.01,
                clock=time.monotonic,
                max_consecutive_errors=3,
                on_poll_error=lambda _exc, attempt, limit: errors_seen.append((attempt, limit)),
            )
        self.assertEqual(str(ctx.exception), "glitch 3")
        self.assertEqual(sess.calls, 3)
        self.assertEqual(errors_seen, [(1, 3), (2, 3), (3, 3)])
        pulled_events = []
        while True:
            pull = inbox.try_pop()
            if pull.kind != "item" or pull.envelope is None:
                break
            pulled_events.append(pull.envelope.event)
        proto_notices = [e for e in pulled_events if isinstance(e, ProtocolNotice)]
        self.assertEqual(len(proto_notices), 1)
        self.assertEqual(proto_notices[0].severity, "warning")
        self.assertIn("glitch 1", proto_notices[0].detail)

        # 2. Non-retryable errors (closed transport or non-protocol RuntimeError) fail immediately.
        closed_conn = _DummyConn()
        closed_conn.close()
        sess_closed = _ScriptedPollSession(closed_conn, [ProtocolError("transport closed")])
        with self.assertRaises(ProtocolError):
            run_protocol_poll_loop(
                session=sess_closed,
                stop_ev=threading.Event(),
                sync=_ProtocolSessionSync(),
                port=inbox.producer(Origin("protocol", 2, 1)),
                interval=0.01,
                clock=time.monotonic,
                max_consecutive_errors=5,
            )
        self.assertEqual(sess_closed.calls, 1)

        sess_bug = _ScriptedPollSession(_DummyConn(), [RuntimeError("unexpected decoder bug")])
        with self.assertRaises(RuntimeError):
            run_protocol_poll_loop(
                session=sess_bug,
                stop_ev=threading.Event(),
                sync=_ProtocolSessionSync(),
                port=inbox.producer(Origin("protocol", 3, 1)),
                interval=0.01,
                clock=time.monotonic,
                max_consecutive_errors=5,
            )
        self.assertEqual(sess_bug.calls, 1)

        # 3. ProtocolError triggered while borrow pause is requested does NOT count as failure.
        borrow_inbox = Inbox()
        borrow_port = borrow_inbox.producer(Origin("protocol", 4, 1))
        borrow_sync = _ProtocolSessionSync()
        borrow_stop = threading.Event()
        ok_sample = ProtocolSample(protocol_id="ssm", timestamp=1.0, values={"ssm:P8": 2100.0})

        def _on_poll(idx: int) -> None:
            if idx == 0:
                with borrow_sync.cond:
                    borrow_sync.borrow_waiters = 1

        sess_borrow = _ScriptedPollSession(
            _DummyConn(),
            [ProtocolError("interrupted by borrow"), ok_sample],
            on_poll_start=_on_poll,
        )

        def _release_borrow() -> None:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                with borrow_sync.cond:
                    if borrow_sync.borrow_waiters > 0 and not borrow_sync.poll_active:
                        borrow_sync.borrow_waiters = 0
                        borrow_sync.cond.notify_all()
                        return
                time.sleep(0.005)

        releaser = threading.Thread(target=_release_borrow, daemon=True)
        releaser.start()
        run_protocol_poll_loop(
            session=sess_borrow,
            stop_ev=borrow_stop,
            sync=borrow_sync,
            port=borrow_port,
            interval=0.01,
            clock=time.monotonic,
            on_cycle_measured=lambda _dt: borrow_stop.set(),
            max_consecutive_errors=1,
        )
        releaser.join(timeout=1.0)
        self.assertEqual(sess_borrow.calls, 2)
        borrow_events = []
        while True:
            pull = borrow_inbox.try_pop()
            if pull.kind != "item" or pull.envelope is None:
                break
            borrow_events.append(pull.envelope.event)
        self.assertFalse(any(isinstance(e, ProtocolNotice) for e in borrow_events))
        self.assertTrue(any(isinstance(e, ProtocolSample) for e in borrow_events))

        # 4. Stopping during retry backoff exits promptly instead of waiting full backoff.
        slow_inbox = Inbox()
        slow_sync = _ProtocolSessionSync()
        slow_stop = threading.Event()
        entered_retry = threading.Event()
        sess_slow = _ScriptedPollSession(_DummyConn(), [ProtocolError("slow glitch")])

        def _stop_soon() -> None:
            if entered_retry.wait(timeout=1.0):
                time.sleep(0.02)
                slow_stop.set()
                slow_sync.begin_close(sess_slow, wait_for_borrow=False)

        stopper = threading.Thread(target=_stop_soon, daemon=True)
        stopper.start()
        t0 = time.monotonic()
        run_protocol_poll_loop(
            session=sess_slow,
            stop_ev=slow_stop,
            sync=slow_sync,
            port=slow_inbox.producer(Origin("protocol", 5, 1)),
            interval=2.0,
            clock=time.monotonic,
            max_consecutive_errors=5,
            on_poll_error=lambda *_a: entered_retry.set(),
        )
        elapsed = time.monotonic() - t0
        stopper.join(timeout=1.0)
        self.assertLess(elapsed, 0.5)

    def test_exhausted_ssm_poll_retries_terminate_primary_session_cleanly(self) -> None:
        defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        ram_map = {0x000008: 128, 0x00000E: 0x3E, 0x00000F: 0x80, 0x000010: 60}
        a8_count = [0]

        def fail_after_first(addrs: list[int]) -> bytes | None:
            del addrs
            a8_count[0] += 1
            if a8_count[0] > 1:
                return b"\x7f\xa8\x21"
            return None

        host = _isolated_subaru_host()
        tp = _TrackingIsoTpTransportProvider(
            self._make_ssm_handler(ram_map, transport_mode="can", a8_hook=fail_after_first)
        )
        host.transports.register(tp)

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            ctrl.load_logger_xml(defn)
            notices: list[Notice] = []
            try:
                self.assertTrue(
                    ctrl.start_protocol_target(
                        SUBARU_SSM_ECU_TARGET,
                        channel="sim0",
                        provider_id="sim-isotp",
                        interface="can",
                        poll_interval_s=0.01,
                    )
                )
                self.assertTrue(
                    _wait_until(
                        ctrl,
                        lambda: (
                            not ctrl.has_primary_protocol_session() and ctrl.source_state == "error"
                        ),
                        notices=notices,
                        timeout_s=3.0,
                    )
                )
                self.assertTrue(ctrl.drain_until_idle(timeout=2.0))
                # 1 successful poll + 5 consecutive failed polls (default retry budget).
                self.assertEqual(a8_count[0], 6)
                proto_notices = [n for n in notices if n.kind == "protocol"]
                self.assertTrue(any(n.severity == "warning" for n in proto_notices))
                self.assertTrue(any(n.severity == "error" for n in proto_notices))
                self.assertEqual(tp.close_counts, [1])
            finally:
                ctrl.close(timeout=2.0)

    def test_requires_init_discovery_is_protocol_agnostic(self) -> None:
        class _CustomStrictInitSession(_NonSsmReadInfoFailSession):
            protocol_id = "vendor_custom"
            requires_init_discovery = True

            def discover_parameters(self) -> tuple[ProtocolParameter, ...]:
                raise ProtocolError("custom ECU handshake failed")

        sess = _CustomStrictInitSession(_DummyConn())
        log = logging.getLogger("test.custom.strict")
        with self.assertRaises(ProtocolError) as ctx:
            prepare_primary_session_params(sess, threading.Event(), log=log)
        self.assertEqual(str(ctx.exception), "custom ECU handshake failed")
        self.assertEqual(sess.selected_parameters(), ())

    def test_poll_loop_notice_cooldown_and_recovery_gating(self) -> None:
        inbox = Inbox()
        port = inbox.producer(Origin("protocol", 10, 1))
        sync = _ProtocolSessionSync()
        stop_ev = threading.Event()
        fake_now = [100.0]
        ok = ProtocolSample(protocol_id="ssm", timestamp=1.0, values={"ssm:P8": 2500.0})
        actions: list[ProtocolSample | Exception] = [
            ProtocolError("blip 1"),  # t=100.0 -> emits warning #1
            ok,  # t=100.1 -> emits recovery #1
            ProtocolError("blip 2"),  # t=101.0 (within 5s cooldown) -> suppressed
            ok,  # t=101.1 -> no recovery (warning not emitted)
            ProtocolError("blip 3"),  # t=106.0 (cooldown expired) -> emits warning #2
            ok,  # t=106.1 -> emits recovery #2, then stop
        ]
        timestamps = [100.0, 100.1, 101.0, 101.1, 106.0, 106.1]

        def _on_poll(idx: int) -> None:
            fake_now[0] = timestamps[min(idx, len(timestamps) - 1)]

        def _on_cycle(_dt: float) -> None:
            if sess.calls >= len(actions):
                stop_ev.set()

        sess = _ScriptedPollSession(_DummyConn(), actions, on_poll_start=_on_poll)
        run_protocol_poll_loop(
            session=sess,
            stop_ev=stop_ev,
            sync=sync,
            port=port,
            interval=0.005,
            clock=lambda: fake_now[0],
            on_cycle_measured=_on_cycle,
            max_consecutive_errors=3,
            notice_cooldown_s=5.0,
        )
        notices = []
        while True:
            pull = inbox.try_pop()
            if pull.kind != "item" or pull.envelope is None:
                break
            if isinstance(pull.envelope.event, ProtocolNotice):
                notices.append(pull.envelope.event)
        self.assertEqual(
            [(n.severity, "blip 1" in n.detail, "blip 3" in n.detail) for n in notices],
            [
                ("warning", True, False),
                ("info", False, False),
                ("warning", False, True),
                ("info", False, False),
            ],
        )

    def test_nrc_classification_borrow_timeout_stop_requested_and_chunked_delay(self) -> None:
        # 1. SsmSession.read_addresses parses 0x7F <sid> <nrc> into NegativeResponseError.
        nrc11_conn = _IsoTpLoopbackEcuConnection(lambda _req: b"\x7f\xa8\x11")
        ssm_nrc = SsmProtocol().create_session(nrc11_conn, transport_mode="can")
        with ssm_nrc:
            with self.assertRaises(NegativeResponseError) as ctx:
                ssm_nrc.read_addresses([0x000008])
            self.assertEqual(ctx.exception.sid, 0xA8)
            self.assertEqual(ctx.exception.nrc, 0x11)

        # 2. Permanent NegativeResponseError (NRC 0x11/0x31) fails on attempt 1 (no retries).
        inbox = Inbox()
        sess_perm = _ScriptedPollSession(_DummyConn(), [NegativeResponseError(0xA8, 0x31)])
        with self.assertRaises(NegativeResponseError):
            run_protocol_poll_loop(
                session=sess_perm,
                stop_ev=threading.Event(),
                sync=_ProtocolSessionSync(),
                port=inbox.producer(Origin("protocol", 11, 1)),
                interval=0.01,
                clock=time.monotonic,
                max_consecutive_errors=5,
            )
        self.assertEqual(sess_perm.calls, 1)

        # 3. Retryable NRC (0x21/0x25/0x78) IS retried and recovers cleanly.
        ok = ProtocolSample(protocol_id="ssm", timestamp=1.0, values={"ssm:P8": 3000.0})
        stop_ev = threading.Event()
        sess_trans_nrc = _ScriptedPollSession(
            _DummyConn(),
            [
                NegativeResponseError(0xA8, 0x21),
                NegativeResponseError(0xA8, 0x25),
                NegativeResponseError(0xA8, 0x78),
                ok,
            ],
        )
        run_protocol_poll_loop(
            session=sess_trans_nrc,
            stop_ev=stop_ev,
            sync=_ProtocolSessionSync(),
            port=inbox.producer(Origin("protocol", 12, 1)),
            interval=0.005,
            clock=time.monotonic,
            on_cycle_measured=lambda _dt: stop_ev.set(),
            max_consecutive_errors=5,
        )
        self.assertEqual(sess_trans_nrc.calls, 4)

        # 4. Non-retryable error during active borrow_waiters raises immediately (not suppressed).
        closed_conn = _DummyConn()
        closed_conn.close()
        pause_sync = _ProtocolSessionSync()

        def _set_waiter(_idx: int) -> None:
            with pause_sync.cond:
                pause_sync.borrow_waiters = 1

        sess_closed_borrow = _ScriptedPollSession(
            closed_conn,
            [ProtocolError("connection dropped during borrow")],
            on_poll_start=_set_waiter,
        )
        with self.assertRaises(ProtocolError):
            run_protocol_poll_loop(
                session=sess_closed_borrow,
                stop_ev=threading.Event(),
                sync=pause_sync,
                port=inbox.producer(Origin("protocol", 13, 1)),
                interval=0.01,
                clock=time.monotonic,
                max_consecutive_errors=5,
            )
        self.assertEqual(sess_closed_borrow.calls, 1)

        # 5. Borrow timeout leaves stop_requested()=True while borrow_waiters=0:
        #    empty interrupted sample must NOT falsely reset consecutive_errors or emit recovery,
        #    and interrupted ProtocolError must NOT count against retry budget.
        timeout_inbox = Inbox()
        timeout_stop = threading.Event()
        empty = ProtocolSample(protocol_id="ssm", timestamp=1.0, values={})
        errors_logged: list[int] = []

        def _simulate_borrow_timeout(idx: int) -> None:
            if idx in (1, 2):
                sess_to.request_stop()

        sess_to = _ScriptedPollSession(
            _DummyConn(),
            [
                ProtocolError("real glitch 1"),  # consecutive_errors -> 1, emits warning
                empty,  # borrow-timeout interrupted empty sample -> must NOT emit recovery
                ProtocolError("borrow-timeout interrupted"),  # must NOT increment error count
                ok,  # genuine recovery after 1 transient error
            ],
            on_poll_start=_simulate_borrow_timeout,
        )
        run_protocol_poll_loop(
            session=sess_to,
            stop_ev=timeout_stop,
            sync=_ProtocolSessionSync(),
            port=timeout_inbox.producer(Origin("protocol", 14, 1)),
            interval=0.005,
            clock=time.monotonic,
            on_cycle_measured=lambda _dt: timeout_stop.set(),
            max_consecutive_errors=2,
            on_poll_error=lambda _exc, attempt, _limit: errors_logged.append(attempt),
        )
        self.assertEqual(sess_to.calls, 4)
        self.assertEqual(errors_logged, [1])
        to_notices = []
        while True:
            pull = timeout_inbox.try_pop()
            if pull.kind != "item" or pull.envelope is None:
                break
            if isinstance(pull.envelope.event, ProtocolNotice):
                to_notices.append(pull.envelope.event)
        self.assertEqual([n.severity for n in to_notices], ["warning", "info"])
        self.assertIn("recovered after 1 transient error.", to_notices[1].detail.lower())

        # 6. stop_ev.set() alone (without sync.begin_close) wakes chunked delay within ~0.15s.
        chunk_stop = threading.Event()
        entered_err = threading.Event()
        sess_chunk = _ScriptedPollSession(_DummyConn(), [ProtocolError("retry wait")])

        def _stop_without_notify() -> None:
            if entered_err.wait(timeout=1.0):
                time.sleep(0.02)
                chunk_stop.set()

        t_stop = threading.Thread(target=_stop_without_notify, daemon=True)
        t_stop.start()
        t0 = time.monotonic()
        run_protocol_poll_loop(
            session=sess_chunk,
            stop_ev=chunk_stop,
            sync=_ProtocolSessionSync(),
            port=inbox.producer(Origin("protocol", 15, 1)),
            interval=2.0,
            clock=time.monotonic,
            max_consecutive_errors=5,
            on_poll_error=lambda *_a: entered_err.set(),
        )
        elapsed = time.monotonic() - t0
        t_stop.join(timeout=1.0)
        self.assertLess(elapsed, 0.35)

    def test_on_demand_ssm_ltv_initializes_uninitialized_session_with_logger_def(self) -> None:
        ltv_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <logger version="370">
          <protocols>
            <protocol id="SSM">
              <parameters>
                <parameter id="P3" name="A/F Correction #1" ecubyteindex="8" ecubit="7" target="1">
                  <address length="1">0x000009</address>
                  <conversions>
                    <conversion units="%" expr="(x-128)*100/128" format="0.00"/>
                  </conversions>
                </parameter>
                <parameter id="P10" name="Ignition Total Timing"
                           ecubyteindex="8" ecubit="6" target="1">
                  <address length="1">0x000011</address>
                  <conversions>
                    <conversion units="deg" expr="(x-128)/2" format="0.0"/>
                  </conversions>
                </parameter>
              </parameters>
            </protocol>
          </protocols>
        </logger>"""
        ltv_def = RomRaiderLoggerXmlProvider().load_bytes(ltv_xml)
        ram_map = {
            0x000009: 132,  # +3.125%
            0x000011: 158,  # +15.0 deg
            0x020001: 130,
        }
        init_calls: list[int] = []
        conn = _IsoTpLoopbackEcuConnection(
            self._make_ssm_handler(ram_map, transport_mode="can", init_calls=init_calls)
        )
        ssm = SsmProtocol().create_session(conn, logger_def=ltv_def, transport_mode="can")
        with ssm:
            self.assertIsNone(ssm.init_info)
            snap = EcuToolsProvider(ssm).read_learning_table_values(allow_model_fallback=False)
            self.assertEqual(init_calls, [SSM_CMD_CAN_ECU_INIT])
            self.assertEqual(snap.ecu_id, "4B12784007")
            labels = {f.label: f.value for f in snap.summary_fields}
            self.assertAlmostEqual(labels["A/F Correction #1"], 3.125, places=3)
            self.assertAlmostEqual(labels["Ignition Total Timing"], 15.0, places=2)

        # When ecu_init fails with profile data present, LTV preserves profile bands + adds note.
        def fail_init_keep_a8(req: bytes) -> bytes:
            if req[0] in (SSM_CMD_CAN_ECU_INIT, SSM_CMD_ECU_INIT):
                return bytes([0x7F, req[0], 0x21])
            if req[0] == 0xA8:
                addrs = [int.from_bytes(req[pos : pos + 3], "big") for pos in range(2, len(req), 3)]
                return bytes([0xE8]) + bytes(ram_map.get(a, 0) for a in addrs)
            return bytes([0x7F, req[0], 0x11])

        profile = SsmLtvProfile(af_band_addresses=(("A", "0-5 g/s", 0x020001),))
        ssm_prof = SsmProtocol().create_session(
            _IsoTpLoopbackEcuConnection(fail_init_keep_a8),
            logger_def=ltv_def,
            transport_mode="can",
        )
        with ssm_prof:
            snap_p = EcuToolsProvider(ssm_prof).read_learning_table_values(
                ssm_profile=profile,
                allow_model_fallback=False,
            )
            self.assertEqual(len(snap_p.af_bands), 1)
            self.assertIn("optional live trim init failed", snap_p.note.lower())
            # Without profile data, init failure propagates cleanly as ProtocolError.
            with self.assertRaises(ProtocolError):
                EcuToolsProvider(ssm_prof).read_learning_table_values(allow_model_fallback=False)


if __name__ == "__main__":
    unittest.main()
