"""Tests for PR 1 (#85): first-class live ProtocolSession polling, borrowing, MLG sidecar, MCP."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

from nulz import events as dashboard_events
from nulz import recording as dashboard_recording
from nulz import replay as dashboard_replay
from nulz import sources as dashboard_sources
from nulz._events_timeseries import TimeSeriesBuffer, adaptive_gap_threshold
from nulz.controller import DashboardController
from nulz.diagnostics import (
    DiagnosticTargetSpec,
    EcuToolsProvider,
)
from nulz.formats import mlvlg
from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    HeadlessWorkbenchBridge,
    bus_exclusive_block_reason,
)
from nulz.mcp.server import DashboardMcpServer
from nulz.plugins import create_plugin_host
from nulz.plugins.api import DiagnosticsExtensionProvider, ProtocolProvider
from nulz.plugins.subaru.plugin import SUBARU_SSM_ECU_TARGET
from nulz.protocols.base import (
    DtcEntry,
    EcuInfo,
    ProtocolCapabilities,
    ProtocolError,
    ProtocolParameter,
    ProtocolSample,
    ProtocolSession,
)
from nulz.protocols.logger_xml import LoggerXmlDefinition
from nulz.protocols.obd2 import Obd2Session
from nulz.protocols.ssm import SsmSession
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def _isolated_host(*, enable_subaru: bool = False):
    enabled = ("subaru",) if enable_subaru else ()
    return create_plugin_host(
        include_entry_points=False,
        plugin_dirs=(),
        enabled_ids=enabled,
    )


class _FakeConn(TransportConnection):
    def __init__(
        self,
        cfg: TransportConfig,
        *,
        on_open: Any = None,
        on_close: Any = None,
    ) -> None:
        super().__init__(cfg)
        self._open = False
        self._on_open = on_open
        self._on_close = on_close
        self.close_count = 0

    def open(self) -> None:
        if callable(self._on_open):
            self._on_open(self)
        self._open = True

    def close(self) -> None:
        self._open = False
        self.close_count += 1
        if callable(self._on_close):
            self._on_close(self)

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

    def recv_frame(self, timeout_s: float = 0.05):
        del timeout_s


class _FakeTransportProvider(TransportProvider):
    provider_id = "mock-can"
    name = "Mock CAN"
    capabilities = TransportCapabilities(can_frames=True, isotp_native=True, kline_bytes=True)

    def __init__(self, *, on_open: Any = None, on_close: Any = None) -> None:
        self.opened: list[_FakeConn] = []
        self._on_open = on_open
        self._on_close = on_close

    def probe_devices(self):
        return ()

    def open(self, config: TransportConfig) -> TransportConnection:
        conn = _FakeConn(config, on_open=self._on_open, on_close=self._on_close)
        conn.open()
        self.opened.append(conn)
        return conn


class _MockLiveSession(ProtocolSession):
    protocol_id = "mock_live"

    def __init__(
        self,
        connection: TransportConnection,
        *,
        target_tag: str = "ecm",
        poll_delay_s: float = 0.0,
        fail_after_polls: int | None = None,
        dtcs: Sequence[DtcEntry] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(connection)
        self.target_tag = target_tag
        self.init_kwargs = dict(kwargs)
        self._poll_delay_s = poll_delay_s
        self._fail_after_polls = fail_after_polls
        self._dtcs = list(dtcs)
        self.poll_count = 0
        self.stop_observed = threading.Event()
        self.in_poll = threading.Event()
        self.closed_event = threading.Event()
        self.reset_calls: list[str] = []
        self.clear_calls = 0
        self.params = (
            ProtocolParameter(
                param_id="P1", key="rpm", label="Engine RPM", unit="rpm", digits=0, group="Engine"
            ),
            ProtocolParameter(
                param_id="P2", key="ect", label="Coolant Temp", unit="C", digits=1, group="Engine"
            ),
            ProtocolParameter(
                param_id="P3",
                key="ncs:brake_booster_pressure_voltage",
                label="Brake Booster Pressure",
                unit="V",
                digits=2,
                group="Chassis",
            ),
        )

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False
        self.closed_event.set()

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return self.params

    def default_poll_keys(self) -> tuple[str, ...]:
        return ("rpm", "ect")

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        del timeout_s
        return EcuInfo(
            protocol_id=self.protocol_id,
            vin="1HGCM82633A000001",
            cal_id="MOCK01",
            ecu_id="MOCK-ECU",
            part_number="ECU-MOCK0",
            extra={"Auth Status": "OK", "Protocol Mode": self.target_tag},
        )

    def probe_capabilities(self, *, timeout_s: float = 2.0) -> Mapping[str, str]:
        del timeout_s
        return {"Live Probe": f"supported ({self.target_tag})"}

    def supported_reset_modes(self) -> tuple[tuple[str, str], ...]:
        return (
            ("learned", "Clear Learned Values"),
            ("soft", "Soft ECU Reset"),
        )

    def perform_ecu_reset(self, *, mode: str = "learned", timeout_s: float = 2.0) -> str | None:
        del timeout_s
        self.reset_calls.append(mode)
        return f"Executed mock reset ({mode})"

    def read_learning_table_values(self, *, timeout_s: float = 1.0) -> dict[str, Any]:
        del timeout_s
        return {
            "protocol_id": self.protocol_id,
            "ecu_id": "MOCK-ECU",
            "note": "Custom SDK dict LTV",
            "af_bands": [
                {"band_label": "Idle", "range_label": "0-5 g/s", "value": 1.25, "unit": "%"},
            ],
            "summary_fields": [
                {"key": "iam", "label": "IAM", "value": 1.0, "unit": "", "digits": 2},
            ],
            "knock_grid": {
                "title": "FLKC",
                "x_label": "Load",
                "y_label": "RPM",
                "x_breakpoints": [1.0, 2.0],
                "y_breakpoints": [2000.0, 4000.0],
                "values": [[0.0, -1.4], [0.0, 0.0]],
            },
        }

    def read_dtcs(self, *, timeout_s: float = 1.5, **kwargs: Any) -> list[DtcEntry]:
        del timeout_s, kwargs
        return list(self._dtcs)

    def clear_dtcs(self, *, timeout_s: float = 2.0) -> bool:
        del timeout_s
        self.clear_calls += 1
        self._dtcs.clear()
        return True

    def poll_once(self, *, timeout_s: float = 0.5) -> ProtocolSample:
        del timeout_s
        self.in_poll.set()
        try:
            if self._poll_delay_s > 0.0:
                deadline = time.monotonic() + self._poll_delay_s
                while time.monotonic() < deadline:
                    if self.stop_requested():
                        self.stop_observed.set()
                        return ProtocolSample(
                            protocol_id=self.protocol_id, timestamp=time.monotonic(), values={}
                        )
                    time.sleep(0.005)
            self.poll_count += 1
            if self._fail_after_polls is not None and self.poll_count > self._fail_after_polls:
                raise RuntimeError("simulated bus failure")
            vals: dict[str, Any] = {}
            for key in self.selected_parameters() or ("rpm",):
                if key == "rpm":
                    vals[key] = 1500.0 + self.poll_count
                elif key == "ect":
                    vals[key] = 88.5
                else:
                    vals[key] = 3.25
            return ProtocolSample(
                protocol_id=self.protocol_id, timestamp=time.monotonic(), values=vals
            )
        finally:
            self.in_poll.clear()


class _MockLiveProtocolProvider(ProtocolProvider):
    protocol_id = "mock_live"
    name = "Mock Live Protocol"
    capabilities = ProtocolCapabilities(
        live_polling=True,
        read_dtc=True,
        clear_dtc=True,
        read_ecu_info=True,
    )

    def __init__(self, *, session_kwargs: Mapping[str, Any] | None = None) -> None:
        self._session_kwargs = dict(session_kwargs or {})
        self.created: list[_MockLiveSession] = []

    def create_session(
        self,
        connection: TransportConnection,
        **options: Any,
    ) -> ProtocolSession:
        merged = {**self._session_kwargs, **options}
        sess = _MockLiveSession(connection, **merged)
        self.created.append(sess)
        return sess


class _MockDiagProvider(DiagnosticsExtensionProvider):
    provider_id = "mock.diag"

    def __init__(
        self,
        targets: Sequence[DiagnosticTargetSpec],
        target_descs: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self._targets = tuple(targets)
        self._target_descs = {k.lower(): dict(v) for k, v in (target_descs or {}).items()}

    def diagnostic_targets(self) -> Sequence[DiagnosticTargetSpec]:
        return self._targets

    def dtc_descriptions_for_target(self, target_id: str) -> Mapping[str, str]:
        return self._target_descs.get(target_id.strip().lower(), {})


def _wait_until(ctrl: DashboardController, predicate: Any, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        ctrl.pump()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class LiveProtocolSessionTests(unittest.TestCase):
    def test_start_protocol_target_lifecycle_and_teardown(self) -> None:
        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _MockLiveProtocolProvider()
        host.transports.register(tp)
        host.protocols.register(pp)
        target = DiagnosticTargetSpec(
            target_id="mock.ecm.live",
            name="Mock ECM Live",
            protocol_id="mock_live",
            transport_hint="can",
            protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8, "target_tag": "ecm"},
            supports_clear=True,
            supports_live_polling=True,
        )
        host.diagnostics.register(_MockDiagProvider((target,)))

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            try:
                self.assertEqual(ctrl.connection_mode(), "idle")
                self.assertTrue(
                    ctrl.start_protocol_target(
                        target,
                        channel="mock0",
                        provider_id="mock-can",
                        interface="can",
                        poll_interval_s=0.02,
                    )
                )
                self.assertTrue(
                    _wait_until(
                        ctrl,
                        lambda: (
                            ctrl.primary_protocol_session() is not None
                            and ctrl.model.value("rpm") is not None
                        ),
                    )
                )
                self.assertEqual(ctrl.connection_mode(), "protocol")
                self.assertTrue(ctrl.has_primary_protocol_session())
                self.assertTrue(ctrl.source_is_active())
                meta = ctrl.primary_protocol_meta()
                assert meta is not None
                self.assertEqual(meta.target_id, "mock.ecm.live")
                self.assertEqual(meta.display_name, "Mock ECM Live")
                self.assertIsNotNone(meta.ecu_info)
                self.assertEqual(len(pp.created), 1)
                self.assertEqual(pp.created[0].selected_parameters(), ("rpm", "ect"))
                self.assertFalse(ctrl.effective_record_trc())

                ctrl.stop_source()
                self.assertTrue(ctrl.drain_until_idle(timeout=3.0))
                self.assertEqual(ctrl.connection_mode(), "idle")
                self.assertFalse(ctrl.has_primary_protocol_session())
                self.assertTrue(pp.created[0].closed_event.is_set())
                self.assertFalse(tp.opened[0].is_open)
                self.assertEqual(tp.opened[0].close_count, 1)
            finally:
                ctrl.close(timeout=2.0)

    def test_inflight_connect_visibility_and_cancel_closes_connection_before_drain(self) -> None:
        open_entered = threading.Event()
        allow_open = threading.Event()
        close_finished = threading.Event()

        def _on_open(_conn: _FakeConn) -> None:
            open_entered.set()
            allow_open.wait(timeout=3.0)

        def _on_close(_conn: _FakeConn) -> None:
            time.sleep(0.03)
            close_finished.set()

        host = _isolated_host()
        tp = _FakeTransportProvider(on_open=_on_open, on_close=_on_close)
        pp = _MockLiveProtocolProvider()
        host.transports.register(tp)
        host.protocols.register(pp)
        target = DiagnosticTargetSpec(
            target_id="mock.ecm.slow",
            name="Slow Connect ECM",
            protocol_id="mock_live",
            transport_hint="can",
            supports_live_polling=True,
        )
        host.diagnostics.register(_MockDiagProvider((target,)))

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            try:
                self.assertTrue(
                    ctrl.start_protocol_target(
                        target, channel="mock0", provider_id="mock-can", interface="can"
                    )
                )
                self.assertTrue(open_entered.wait(timeout=2.0))
                # In-flight connect must be visible everywhere before ProtocolTargetReady arrives.
                self.assertTrue(ctrl.is_primary_protocol_connecting())
                self.assertTrue(ctrl.has_primary_protocol_session())
                self.assertEqual(ctrl.connection_mode(), "protocol")
                self.assertTrue(ctrl.source_is_active())

                # _PCAN_SESSION must be held by the in-flight worker.
                acquired = dashboard_sources._PCAN_SESSION.acquire(blocking=False)
                self.assertFalse(acquired)

                # Cancelling during connect and draining waits for conn.close() + lock release.
                ctrl.stop_source()
                allow_open.set()
                self.assertTrue(ctrl.drain_until_idle(timeout=3.0))
                self.assertTrue(close_finished.is_set())
                self.assertTrue(tp.opened and not tp.opened[0].is_open)
                # Lock is released cleanly after teardown.
                reacquired = dashboard_sources._PCAN_SESSION.acquire(blocking=False)
                self.assertTrue(reacquired)
                dashboard_sources._PCAN_SESSION.release()
            finally:
                allow_open.set()
                ctrl.close(timeout=2.0)

    def test_worker_crash_closes_owned_connection_and_clears_primary_state(self) -> None:
        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _MockLiveProtocolProvider(session_kwargs={"fail_after_polls": 1})
        host.transports.register(tp)
        host.protocols.register(pp)
        target = DiagnosticTargetSpec(
            target_id="mock.ecm.crash",
            name="Crash ECM",
            protocol_id="mock_live",
            transport_hint="can",
            supports_live_polling=True,
        )
        host.diagnostics.register(_MockDiagProvider((target,)))

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            try:
                self.assertTrue(
                    ctrl.start_protocol_target(
                        target,
                        channel="mock0",
                        provider_id="mock-can",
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
                        timeout_s=3.0,
                    )
                )
                self.assertTrue(ctrl.drain_until_idle(timeout=3.0))
                self.assertFalse(tp.opened[0].is_open)
                self.assertEqual(tp.opened[0].close_count, 1)
            finally:
                ctrl.close(timeout=2.0)

    def test_ssm_target_injects_controller_logger_xml_definition(self) -> None:
        host = _isolated_host(enable_subaru=True)
        tp = _FakeTransportProvider()
        host.transports.register(tp)
        captured_opts: dict[str, Any] = {}

        class _CapturingSsmProvider(ProtocolProvider):
            protocol_id = "ssm"
            name = "Capturing SSM"
            capabilities = ProtocolCapabilities(live_polling=True, read_dtc=True)

            def create_session(
                self, connection: TransportConnection, **options: Any
            ) -> ProtocolSession:
                captured_opts.update(options)
                return _MockLiveSession(connection)

        host.protocols.register(_CapturingSsmProvider())
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            fake_def = LoggerXmlDefinition()
            ctrl._logger_xml_def = fake_def
            try:
                self.assertTrue(
                    ctrl.start_protocol_target(
                        SUBARU_SSM_ECU_TARGET,
                        channel="mock0",
                        provider_id="mock-can",
                        interface="can",
                    )
                )
                self.assertTrue(
                    _wait_until(ctrl, lambda: ctrl.primary_protocol_session() is not None)
                )
                self.assertIs(captured_opts.get("logger_def"), fake_def)
            finally:
                ctrl.close(timeout=2.0)

    def test_borrow_protocol_session_pauses_suppresses_stale_and_notifies_mutating(self) -> None:
        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _MockLiveProtocolProvider(session_kwargs={"poll_delay_s": 0.15})
        host.transports.register(tp)
        host.protocols.register(pp)
        target = DiagnosticTargetSpec(
            target_id="mock.ecm.borrow",
            name="Borrow ECM",
            protocol_id="mock_live",
            transport_hint="can",
            supports_live_polling=True,
        )
        host.diagnostics.register(_MockDiagProvider((target,)))

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            mutated_sids: list[str] = []
            watch_disconnected: list[str] = []

            class _FakeWatch:
                def on_bus_disconnected(self) -> None:
                    watch_disconnected.append("disconnected")

            ctrl._protocol_watch_mutated_callbacks.append(mutated_sids.append)
            try:
                self.assertTrue(
                    ctrl.start_protocol_target(
                        target,
                        channel="mock0",
                        provider_id="mock-can",
                        interface="can",
                        poll_interval_s=0.02,
                    )
                )
                self.assertTrue(
                    _wait_until(
                        ctrl,
                        lambda: (
                            ctrl.primary_protocol_session() is not None
                            and pp.created[0].poll_count >= 1
                        ),
                    )
                )
                sid = ctrl._primary_protocol_session_id
                assert sid is not None
                sess = pp.created[0]
                sess.set_dynamic_watch_provider(_FakeWatch())
                # Wait until worker is inside poll_once() so request_stop() interrupts it.
                self.assertTrue(sess.in_poll.wait(timeout=1.0))

                with ctrl.borrow_protocol_session(sid, mutating=True) as borrowed:
                    self.assertIs(borrowed, sess)
                    self.assertTrue(ctrl.is_protocol_session_borrowed(sid))
                    self.assertTrue(sess.stop_observed.is_set())
                    # Even with a huge synthetic age, borrowed session never shows STALE.
                    badge = ctrl._compute_status_badge(age=99.0)
                    self.assertEqual(badge.label, "LIVE")
                    count_during = sess.poll_count
                    time.sleep(0.06)
                    self.assertEqual(sess.poll_count, count_during)

                self.assertFalse(ctrl.is_protocol_session_borrowed(sid))
                self.assertEqual(mutated_sids, [sid])
                self.assertEqual(watch_disconnected, ["disconnected"])
                # Poll loop resumes cleanly after borrow exits.
                prev_polls = sess.poll_count
                self.assertTrue(_wait_until(ctrl, lambda: sess.poll_count > prev_polls))
            finally:
                ctrl.close(timeout=2.0)

    def test_mlg_recording_in_protocol_mode_and_channels_sidecar_roundtrip(self) -> None:
        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _MockLiveProtocolProvider()
        host.transports.register(tp)
        host.protocols.register(pp)
        target = DiagnosticTargetSpec(
            target_id="mock.ecm.rec",
            name="Record ECM",
            protocol_id="mock_live",
            transport_hint="can",
            supports_live_polling=True,
        )
        host.diagnostics.register(_MockDiagProvider((target,)))

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=None, plugin_host=host)
            ctrl.store_settings(record_trc=True)
            mlg_path = Path(td) / "proto_session.mlg"
            trc_path = mlg_path.with_suffix(".trc")
            try:
                self.assertTrue(ctrl.effective_record_trc())
                self.assertTrue(
                    ctrl.start_protocol_target(
                        target,
                        channel="mock0",
                        provider_id="mock-can",
                        interface="can",
                        poll_interval_s=0.02,
                    )
                )
                self.assertTrue(
                    _wait_until(
                        ctrl,
                        lambda: (
                            ctrl.primary_protocol_session() is not None
                            and ctrl.model.value("rpm") is not None
                        ),
                    )
                )
                sess = ctrl.primary_protocol_session()
                assert sess is not None
                # Select the 34-byte namespaced channel so MLG truncates it and writes sidecar.
                sess.select_parameters(("rpm", "ncs:brake_booster_pressure_voltage"))
                self.assertFalse(ctrl.effective_record_trc())
                self.assertTrue(ctrl.start_recording(mlg_path))
                self.assertTrue(
                    _wait_until(ctrl, lambda: pp.created[0].poll_count >= 5, timeout_s=3.0)
                )
                ctrl.stop_recording()
                ctrl.stop_source()
                self.assertTrue(ctrl.drain_until_idle(timeout=3.0))
            finally:
                ctrl.close(timeout=2.0)

            self.assertTrue(mlg_path.is_file())
            self.assertFalse(trc_path.exists())
            sidecar = dashboard_recording.channels_sidecar_path(mlg_path)
            self.assertTrue(sidecar.is_file())
            # Underlying MLVLG header stays 100% standard (info_data_start == 0).
            raw_mlg = mlg_path.read_bytes()
            self.assertEqual(int.from_bytes(raw_mlg[14:18], "big"), 0)
            mlvlg.parse_header_and_fields(mlg_path, raw_mlg)
            # Replay restores exact 34-byte canonical key via sidecar without truncation.
            loaded = dashboard_replay.load_mlg(mlg_path)
            self.assertIn("ncs:brake_booster_pressure_voltage", loaded.columns)

    def test_mlg_sidecar_collision_disambiguation_and_short_keys_skip_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Colliding >33-byte watch:* keys round-trip unambiguously via sidecar.
            long_a = "watch:very_long_ram_signal_name_alpha_01"
            long_b = "watch:very_long_ram_signal_name_alpha_02"
            col_path = Path(td) / "watch_colliding.mlg"
            from nulz.channels import ChannelCatalog, ChannelSpec
            from nulz.model import TelemetryModel

            cat = ChannelCatalog(
                (
                    ChannelSpec(key="rpm", label="RPM", unit="rpm", group="Engine", digits=0),
                    ChannelSpec(key=long_a, label="Alpha 1", unit="ms", group="Watch", digits=2),
                    ChannelSpec(key=long_b, label="Alpha 2", unit="ms", group="Watch", digits=2),
                )
            )
            model = TelemetryModel()
            rec = dashboard_recording.TelemetryMlgRecorder(
                col_path,
                start_epoch=time.time(),
                bindings=dashboard_recording.build_bindings(cat),
            )
            for idx in range(4):
                model.ingest_protocol_sample(
                    {"rpm": 2000.0 + idx * 100, long_a: 1.5 + idx, long_b: 9.5 + idx},
                    timestamp=float(idx) * 0.25,
                    received_monotonic=float(idx) * 0.25,
                )
                rec.append(model, float(idx) * 0.25)
            rec.close()

            sidecar = dashboard_recording.channels_sidecar_path(col_path)
            self.assertTrue(sidecar.is_file())
            payload = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertIn(long_a, payload["channels"].values())
            self.assertIn(long_b, payload["channels"].values())

            loaded = dashboard_replay.load_mlg(col_path)
            self.assertIn(long_a, loaded.columns)
            self.assertIn(long_b, loaded.columns)
            self.assertAlmostEqual(loaded.columns[long_a][-1], 4.5, places=1)
            self.assertAlmostEqual(loaded.columns[long_b][-1], 12.5, places=1)

            # 2. Short canonical keys produce NO sidecar.
            short_path = Path(td) / "short_only.mlg"
            short_cat = ChannelCatalog(
                (ChannelSpec(key="rpm", label="RPM", unit="rpm", group="Engine", digits=0),)
            )
            short_model = TelemetryModel()
            short_rec = dashboard_recording.TelemetryMlgRecorder(
                short_path,
                start_epoch=time.time(),
                bindings=dashboard_recording.build_bindings(short_cat),
            )
            short_model.ingest_protocol_sample(
                {"rpm": 900.0}, timestamp=0.0, received_monotonic=0.0
            )
            short_rec.append(short_model, 0.0)
            short_rec.close()
            self.assertFalse(dashboard_recording.channels_sidecar_path(short_path).exists())

            # 3. Legacy MLG without sidecar resolves generalized namespaced keys via regex fallback.
            legacy_path = Path(td) / "legacy_ns.mlg"
            ns_cat = ChannelCatalog(
                (ChannelSpec(key="ncs:short_sig", label="Short", unit="V", group="NCS", digits=2),)
            )
            ns_model = TelemetryModel()
            ns_rec = dashboard_recording.TelemetryMlgRecorder(
                legacy_path,
                start_epoch=time.time(),
                bindings=dashboard_recording.build_bindings(ns_cat),
            )
            ns_model.ingest_protocol_sample(
                {"ncs:short_sig": 4.2}, timestamp=0.0, received_monotonic=0.0
            )
            ns_rec.append(ns_model, 0.0)
            ns_rec.close()
            self.assertFalse(dashboard_recording.channels_sidecar_path(legacy_path).exists())
            loaded_legacy = dashboard_replay.load_mlg(legacy_path)
            self.assertIn("ncs:short_sig", loaded_legacy.columns)

    def test_adaptive_gap_threshold_avoids_false_gaps_at_1hz(self) -> None:
        # 1 Hz samples spaced by 1.0 s should NOT produce gaps under adaptive threshold.
        times_1hz = [float(i) for i in range(6)]
        thresh = adaptive_gap_threshold(times_1hz)
        self.assertGreaterEqual(thresh, 2.5)
        self.assertEqual(dashboard_events.detect_gaps(times_1hz, threshold=thresh), ())

        buf = TimeSeriesBuffer(window_seconds=30.0)
        buf.set_gap_threshold(3.0)
        for t in times_1hz:
            buf.append(t, {"rpm": 800.0 + t * 10.0})
        self.assertEqual(buf.query(("rpm",), 0.0, 10.0).gaps, ())

        # Lowering threshold below 1.0 s dynamically recomputes gaps across buffered timestamps.
        buf.set_gap_threshold(0.5)
        self.assertEqual(len(buf.query(("rpm",), 0.0, 10.0).gaps), 5)

    def test_sdk_protocol_hooks_and_polymorphic_ecu_tools_provider(self) -> None:
        conn = _FakeConn(TransportConfig(provider_id="mock-can", channel="m0"))
        conn.open()

        obd = Obd2Session(conn)
        self.assertTrue(obd.default_poll_keys())
        self.assertEqual(obd.supported_reset_modes()[0][0], "learned")
        obd.request_stop()
        self.assertTrue(obd.stop_requested())
        obd.clear_stop()
        self.assertFalse(obd.stop_requested())

        ssm = SsmSession(conn)
        self.assertEqual(ssm.default_poll_keys(), ())
        self.assertTrue(any(m[0] == "learned" for m in ssm.supported_reset_modes()))

        mock_sess = _MockLiveSession(conn)
        mock_sess.open()
        prov = EcuToolsProvider(mock_sess)
        self.assertEqual(prov.probe_capabilities(), {"Live Probe": "supported (ecm)"})
        self.assertEqual(len(prov.supported_reset_modes()), 2)
        msg = prov.reset_ecu(mode="soft", confirmed=True)
        self.assertIn("soft", msg)
        self.assertEqual(mock_sess.reset_calls, ["soft"])

        # Coerce custom SDK-only dict LTV snapshot.
        ltv = prov.read_learning_table_values(allow_model_fallback=False)
        self.assertEqual(ltv.protocol_id, "mock_live")
        self.assertEqual(len(ltv.af_bands), 1)
        self.assertAlmostEqual(ltv.af_bands[0].value, 1.25)
        self.assertIsNotNone(ltv.knock_grid)

        # Explicitly disabling model fallback raises when closed session provides no LTV.
        empty_obd = EcuToolsProvider(obd)
        with self.assertRaises(ProtocolError):
            empty_obd.read_learning_table_values(model=object(), allow_model_fallback=False)

    def test_mcp_protocol_mode_and_per_target_session_reuse_without_cross_module_leak(self) -> None:
        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _MockLiveProtocolProvider(
            session_kwargs={
                "dtcs": [DtcEntry(code="P0420", raw_code=0x0420, status="confirmed")],
            }
        )
        host.transports.register(tp)
        host.protocols.register(pp)

        ecm_target = DiagnosticTargetSpec(
            target_id="custom.ecm",
            name="Custom ECM",
            protocol_id="mock_live",
            transport_hint="can",
            protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8, "target_tag": "ecm"},
            supports_clear=True,
            supports_live_polling=True,
        )
        tcm_target = DiagnosticTargetSpec(
            target_id="custom.tcm",
            name="Custom TCM",
            protocol_id="mock_live",
            transport_hint="can",
            protocol_options={"tx_id": 0x7E1, "rx_id": 0x7E9, "target_tag": "tcm"},
            supports_clear=True,
            supports_live_polling=False,
        )
        host.diagnostics.register(
            _MockDiagProvider(
                (ecm_target, tcm_target),
                target_descs={
                    "custom.ecm": {"P0420": "ECM Catalyst Efficiency"},
                    "custom.tcm": {"P0420": "TCM Wrong Description"},
                },
            )
        )

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            ctrl.store_settings(record_trc=True)
            bridge = HeadlessWorkbenchBridge(
                ctrl,
                can_tx_confirmer=lambda _req: CanTxApprovalDecision("approve_once"),
            )
            from nulz.mcp.grants import AuthStore

            server = DashboardMcpServer(
                bridge,
                auth=AuthStore(config_dir=Path(td)),
                write_runtime_file=False,
                auto_register_plugin_servers=False,
            )

            def _call_mcp(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                resp = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    },
                    read_only=False,
                )
                assert isinstance(resp, dict)
                result = resp.get("result") or {}
                if result.get("isError"):
                    text = result["content"][0]["text"]
                    raise RuntimeError(text)
                return json.loads(result["content"][0]["text"])

            try:
                self.assertTrue(
                    ctrl.start_protocol_target(
                        ecm_target,
                        channel="mock0",
                        provider_id="mock-can",
                        interface="can",
                        poll_interval_s=0.02,
                    )
                )
                self.assertTrue(
                    _wait_until(ctrl, lambda: ctrl.primary_protocol_session() is not None)
                )

                # 1. get_dashboard_state and control_can_connection report mode="protocol".
                state = _call_mcp("get_dashboard_state", {})
                self.assertEqual(state["connection"]["mode"], "protocol")
                can_status = _call_mcp("control_can_connection", {"action": "status"})
                self.assertEqual(can_status["mode"], "protocol")
                self.assertTrue(can_status["connected"])

                # 2. list_diagnostic_targets exposes supports_live_polling and session target_id.
                listed = _call_mcp("list_diagnostic_targets", {})
                by_id = {t["target_id"]: t for t in listed["targets"]}
                self.assertTrue(by_id["custom.ecm"]["supports_live_polling"])
                self.assertFalse(by_id["custom.tcm"]["supports_live_polling"])
                self.assertEqual(listed["active_sessions"][0]["target_id"], "custom.ecm")

                # 3. read_dtcs for custom.ecm reuses active session via borrow & uses ECM catalog!
                borrow_calls: list[tuple[str, bool]] = []
                orig_borrow = ctrl.borrow_protocol_session

                def _spy_borrow(sid: str, **kw: Any):
                    borrow_calls.append((sid, bool(kw.get("mutating", False))))
                    return orig_borrow(sid, **kw)

                with mock.patch.object(ctrl, "borrow_protocol_session", side_effect=_spy_borrow):
                    res = _call_mcp("read_dtcs", {"target_id": "custom.ecm"})
                self.assertTrue(res["approved"])
                self.assertEqual(res["target_id"], "custom.ecm")
                self.assertEqual(res["dtcs"][0]["description"], "ECM Catalyst Efficiency")
                self.assertEqual(len(pp.created), 1)
                self.assertEqual(len(borrow_calls), 1)
                self.assertFalse(borrow_calls[0][1])

                # 4. read_dtcs for custom.tcm must NOT reuse custom.ecm's session (same protocol).
                # Because live protocol session owns the bus, preflight rejects opening a 2nd conn.
                with self.assertRaises(RuntimeError) as ctx:
                    _call_mcp("read_dtcs", {"target_id": "custom.tcm"})
                self.assertIn("active", str(ctx.exception).lower())

                # 5. clear_dtcs on custom.ecm borrows with mutating=True.
                with mock.patch.object(ctrl, "borrow_protocol_session", side_effect=_spy_borrow):
                    clr = _call_mcp(
                        "clear_dtcs",
                        {"target_id": "custom.ecm", "rationale": "unit test"},
                    )
                self.assertTrue(clr["cleared"])
                self.assertEqual(pp.created[0].clear_calls, 1)
                self.assertTrue(borrow_calls[-1][1])

                # 6. Controller bus_exclusive_active blocks MCP bus operations headlessly.
                ctrl.acquire_bus_exclusive("unit_test")
                try:
                    self.assertIsNotNone(bus_exclusive_block_reason(bridge))
                finally:
                    ctrl.release_bus_exclusive("unit_test")
                self.assertIsNone(bus_exclusive_block_reason(bridge))

                # 7. control_recording in protocol mode omits .trc even when record_trc=True.
                rec_res = _call_mcp(
                    "control_recording",
                    {"action": "start", "filename_prefix": "mcp_proto"},
                )
                self.assertTrue(rec_res["recording"])
                self.assertIsNone(rec_res["trc_path"])
                _call_mcp("control_recording", {"action": "stop"})

                # 8. control_can_connection(disconnect) stops primary protocol session cleanly.
                disc = _call_mcp("control_can_connection", {"action": "disconnect"})
                self.assertFalse(disc["connected"])
                self.assertEqual(ctrl.connection_mode(), "idle")
                self.assertFalse(ctrl.has_primary_protocol_session())
            finally:
                ctrl.close(timeout=2.0)

    def test_borrow_exclusive_timeout_and_detach_waits_for_borrower(self) -> None:
        class _BlockingPollSession(_MockLiveSession):
            def __init__(
                self,
                connection: TransportConnection,
                *,
                ignore_stop: bool = False,
            ) -> None:
                super().__init__(connection)
                self._ignore_stop = ignore_stop
                self.release_poll = threading.Event()
                self.stop_calls = 0

            def request_stop(self) -> None:
                self.stop_calls += 1
                super().request_stop()

            def poll_once(self, *, timeout_s: float = 0.5) -> ProtocolSample:
                del timeout_s
                self.in_poll.set()
                try:
                    self.release_poll.wait(timeout=2.0)
                    if not self._ignore_stop and self.stop_requested():
                        return ProtocolSample(
                            protocol_id=self.protocol_id, timestamp=time.monotonic(), values={}
                        )
                    self.poll_count += 1
                    return ProtocolSample(
                        protocol_id=self.protocol_id,
                        timestamp=time.monotonic(),
                        values={"rpm": 1000.0},
                    )
                finally:
                    self.in_poll.clear()

        host = _isolated_host()
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            try:
                # 1. Borrow timeout while poll_once() is stuck must raise and keep stop_requested().
                conn1 = _FakeConn(TransportConfig(provider_id="mock-can", channel="m0"))
                conn1.open()
                sess1 = _BlockingPollSession(conn1, ignore_stop=True)
                sess1.open()
                sid1 = ctrl.attach_protocol_session(
                    sess1,
                    start_thread=True,
                    poll_interval_s=0.01,
                    owned_connection=conn1,
                )
                self.assertTrue(sess1.in_poll.wait(timeout=1.0))
                with (
                    self.assertRaises(ProtocolError),
                    ctrl.borrow_protocol_session(sid1, timeout_s=0.05),
                ):
                    self.fail("borrow should not enter body when poll_once did not yield")
                self.assertTrue(sess1.stop_requested())
                sess1.release_poll.set()
                ctrl.detach_protocol_session(sid1)
                self.assertTrue(ctrl.drain_until_idle(timeout=2.0))

                # 2. Concurrent borrowers are serialized; 2nd does not call request_stop.
                conn2 = _FakeConn(TransportConfig(provider_id="mock-can", channel="m0"))
                conn2.open()
                sess2 = _BlockingPollSession(conn2)
                sess2.release_poll.set()
                sess2.open()
                sid2 = ctrl.attach_protocol_session(
                    sess2,
                    start_thread=False,
                    owned_connection=conn2,
                )
                active_borrowers = 0
                overlapped = False
                order: list[str] = []
                b1_inside = threading.Event()
                b1_release = threading.Event()
                guard = threading.Lock()

                def _borrower(name: str, hold: bool) -> None:
                    nonlocal active_borrowers, overlapped
                    with ctrl.borrow_protocol_session(sid2, timeout_s=2.0):
                        with guard:
                            active_borrowers += 1
                            if active_borrowers > 1:
                                overlapped = True
                            order.append(f"{name}:enter")
                        if hold:
                            b1_inside.set()
                            b1_release.wait(timeout=2.0)
                        with guard:
                            order.append(f"{name}:exit")
                            active_borrowers -= 1

                t1 = threading.Thread(target=_borrower, args=("b1", True))
                t2 = threading.Thread(target=_borrower, args=("b2", False))
                t1.start()
                self.assertTrue(b1_inside.wait(timeout=1.0))
                t2.start()
                time.sleep(0.04)
                self.assertEqual(sess2.stop_calls, 0)
                b1_release.set()
                t1.join(timeout=2.0)
                t2.join(timeout=2.0)
                self.assertFalse(overlapped)
                self.assertEqual(order, ["b1:enter", "b1:exit", "b2:enter", "b2:exit"])

                # 3. detach_protocol_session() waits for borrower before closing session/conn.
                inside_state: dict[str, bool] = {}
                with ctrl.borrow_protocol_session(sid2, timeout_s=2.0) as borrowed:
                    detach_th = threading.Thread(target=ctrl.detach_protocol_session, args=(sid2,))
                    detach_th.start()
                    time.sleep(0.05)
                    inside_state["sess_open"] = borrowed.is_open
                    inside_state["conn_open"] = conn2.is_open
                detach_th.join(timeout=2.0)
                self.assertTrue(inside_state["sess_open"])
                self.assertTrue(inside_state["conn_open"])
                self.assertFalse(sess2.is_open)
                self.assertFalse(conn2.is_open)
            finally:
                ctrl.close(timeout=2.0)

    def test_detach_primary_protocol_session_finalizes_controller_state_once(self) -> None:
        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _MockLiveProtocolProvider()
        host.transports.register(tp)
        host.protocols.register(pp)
        target = DiagnosticTargetSpec(
            target_id="mock.ecm.detach",
            name="Detach ECM",
            protocol_id="mock_live",
            transport_hint="can",
            supports_live_polling=True,
        )
        host.diagnostics.register(_MockDiagProvider((target,)))

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            lifecycle: list[str] = []
            stop_cbs = [0]
            ctrl.add_bus_lifecycle_listener(lifecycle.append)
            ctrl.add_source_stop_listener(lambda: stop_cbs.__setitem__(0, stop_cbs[0] + 1))
            try:
                self.assertTrue(
                    ctrl.start_protocol_target(
                        target,
                        channel="mock0",
                        provider_id="mock-can",
                        interface="can",
                        poll_interval_s=0.02,
                    )
                )
                self.assertTrue(
                    _wait_until(ctrl, lambda: ctrl.primary_protocol_session() is not None)
                )
                sid = ctrl._primary_protocol_session_id
                assert sid is not None
                lifecycle.clear()
                stop_cbs[0] = 0
                self.assertTrue(ctrl.detach_protocol_session(sid))
                self.assertTrue(ctrl.drain_until_idle(timeout=2.0))
                self.assertEqual(ctrl.source_state, "stopped")
                self.assertEqual(ctrl.connection_mode(), "idle")
                self.assertFalse(ctrl.has_primary_protocol_session())
                self.assertEqual(ctrl._primary_protocol_target_name, "")
                self.assertEqual(lifecycle.count("disconnected"), 1)
                self.assertEqual(stop_cbs[0], 1)
            finally:
                ctrl.close(timeout=2.0)

    def test_validate_protocol_target_transport_uses_capabilities_and_allows_sm2_kline(
        self,
    ) -> None:
        host = _isolated_host(enable_subaru=True)
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            try:
                ok_sm2_kline, err_sm2, _ = ctrl.validate_protocol_target_transport(
                    SUBARU_SSM_ECU_TARGET, "sm2", "can"
                )
                self.assertTrue(ok_sm2_kline, err_sm2)

                from nulz.diagnostics import BUILTIN_OBD2_TARGET

                ok_missing, err_missing, _ = ctrl.validate_protocol_target_transport(
                    BUILTIN_OBD2_TARGET, "nonexistent_provider", "can"
                )
                self.assertFalse(ok_missing)
                self.assertIn("not registered", err_missing.lower())

                ok_sensor, err_sensor, _ = ctrl.validate_protocol_target_transport(
                    BUILTIN_OBD2_TARGET, "external-sensor", "serial"
                )
                self.assertFalse(ok_sensor)
                self.assertIn("can", err_sensor.lower())
            finally:
                ctrl.close(timeout=2.0)

    def test_obd2_poll_once_returns_empty_sample_on_nrc_plus_request_stop(self) -> None:
        from nulz.protocols.base import NegativeResponseError

        conn = _FakeConn(TransportConfig(provider_id="mock-can", channel="m0"))
        conn.open()
        obd = Obd2Session(conn)
        obd.open()
        obd.multi_pid = False
        obd.select_parameters(("obd:rpm", "obd:ect"))

        def _fake_request(_req: bytes, *, timeout_s: float = 1.0) -> bytes:
            del timeout_s
            obd.request_stop()
            raise NegativeResponseError(sid=0x01, nrc=0x12)

        with mock.patch.object(obd, "_obd_request", side_effect=_fake_request):
            sample = obd.poll_once(timeout_s=0.2)
        self.assertEqual(sample.values, {})

    def test_mlg_sidecar_overwrite_removes_stale_and_recover_copies_sidecar(self) -> None:
        from nulz.channels import ChannelCatalog, ChannelSpec
        from nulz.model import TelemetryModel

        long_key = "proto:very_long_canonical_channel_name_exceeding_33_chars"
        with tempfile.TemporaryDirectory() as td:
            mlg_path = Path(td) / "run.mlg"
            # 1. Write MLG with long key -> creates run.channels.json.
            cat_long = ChannelCatalog(
                (ChannelSpec(key=long_key, label="Long", unit="V", group="Proto", digits=2),)
            )
            model = TelemetryModel()
            model.ingest_protocol_sample({long_key: 1.25}, timestamp=0.0, received_monotonic=0.0)
            rec1 = dashboard_recording.TelemetryMlgRecorder(
                mlg_path,
                start_epoch=time.time(),
                bindings=dashboard_recording.build_bindings(cat_long),
            )
            rec1.append(model, 0.0)
            rec1.close()
            self.assertTrue(dashboard_recording.channels_sidecar_path(mlg_path).is_file())

            # 2. Overwrite run.mlg with force=True using short key -> stale sidecar removed!
            short_key = long_key[:33]
            cat_short = ChannelCatalog(
                (ChannelSpec(key=short_key, label="Short", unit="V", group="Proto", digits=2),)
            )
            model2 = TelemetryModel()
            model2.ingest_protocol_sample({short_key: 2.5}, timestamp=0.0, received_monotonic=0.0)
            rec2 = dashboard_recording.TelemetryMlgRecorder(
                mlg_path,
                start_epoch=time.time(),
                force=True,
                bindings=dashboard_recording.build_bindings(cat_short),
            )
            rec2.append(model2, 0.0)
            rec2.close()
            self.assertFalse(dashboard_recording.channels_sidecar_path(mlg_path).exists())
            loaded = dashboard_replay.load_mlg(mlg_path)
            self.assertIn(short_key, loaded.columns)
            self.assertNotIn(long_key, loaded.columns)

            # 3. abort() retains .part sidecar, and recover_recording() copies it to dst.
            aborted_out = Path(td) / "aborted.mlg"
            rec3 = dashboard_recording.TelemetryMlgRecorder(
                aborted_out,
                start_epoch=time.time(),
                bindings=dashboard_recording.build_bindings(cat_long),
            )
            rec3.append(model, 0.0)
            rec3.append(model, 0.2)
            part_path = rec3.abort()
            assert part_path is not None
            self.assertTrue(dashboard_recording.channels_sidecar_path(part_path).is_file())

            recovered = Path(td) / "recovered.mlg"
            dashboard_recording.recover_recording(part_path, recovered)
            self.assertTrue(dashboard_recording.channels_sidecar_path(recovered).is_file())
            self.assertTrue(dashboard_recording.channels_sidecar_path(part_path).is_file())
            loaded_rec = dashboard_replay.load_mlg(recovered)
            self.assertIn(long_key, loaded_rec.columns)

            # 4. recover_recording(force=True) without source sidecar removes dst sidecar.
            dashboard_recording.recover_recording(mlg_path, recovered, force=True)
            self.assertFalse(dashboard_recording.channels_sidecar_path(recovered).exists())

    def test_protocol_gap_threshold_smoothing_and_quantization(self) -> None:
        from nulz._protocol_live_helpers import ProtocolSessionMeta

        host = _isolated_host()
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            try:
                ctrl._primary_protocol_session_id = "proto-1"
                ctrl._protocol_session_meta["proto-1"] = ProtocolSessionMeta(
                    session_id="proto-1",
                    target_id="mock.ecm",
                    display_name="Mock ECM",
                    protocol_id="mock_live",
                    is_primary=True,
                    poll_interval_s=0.05,
                )
                for _ in range(10):
                    ctrl._record_protocol_cycle_duration("proto-1", 0.05)
                self.assertEqual(ctrl.protocol_gap_threshold_s(), 0.5)
                # Single 2.0 s spike keeps last_cycle_s=2.0 without spiking threshold to 5.0 s.
                ctrl._record_protocol_cycle_duration("proto-1", 2.0)
                meta = ctrl.primary_protocol_meta()
                assert meta is not None
                self.assertAlmostEqual(meta.last_cycle_s, 2.0, places=3)
                thr = ctrl.protocol_gap_threshold_s()
                self.assertLessEqual(thr, 1.5)
                self.assertEqual(round(thr / 0.25) * 0.25, thr)
            finally:
                ctrl.close(timeout=2.0)

    def test_custom_plugin_reset_mode_and_provider_reset_modes(self) -> None:
        from nulz.protocols.obd2 import Obd2Protocol
        from nulz.protocols.ssm import SsmProtocol
        from nulz.protocols.uds import UdsProtocol

        class _CustomResetSession(_MockLiveSession):
            def supported_reset_modes(self) -> tuple[tuple[str, str], ...]:
                return (
                    ("learned", "Clear Learned"),
                    ("custom_learn", "Clear Custom Self-Learn"),
                )

            def perform_ecu_reset(self, *, mode: str = "learned", timeout_s: float = 2.0) -> str:
                del timeout_s
                self.reset_calls.append(mode)
                return f"Custom reset {mode} ok"

        conn = _FakeConn(TransportConfig(provider_id="mock-can", channel="m0"))
        conn.open()
        sess = _CustomResetSession(conn)
        sess.open()
        prov = EcuToolsProvider(sess)
        msg = prov.reset_ecu(mode="custom_learn", confirmed=True)
        self.assertEqual(msg, "Custom reset custom_learn ok")
        self.assertEqual(sess.reset_calls, ["custom_learn"])
        with self.assertRaises(ProtocolError):
            prov.reset_ecu(mode="unknown_mode", confirmed=True)

        self.assertEqual(
            [m for m, _ in UdsProtocol().supported_reset_modes()], ["learned", "soft", "hard"]
        )
        self.assertEqual([m for m, _ in Obd2Protocol().supported_reset_modes()], ["learned"])
        self.assertEqual([m for m, _ in SsmProtocol().supported_reset_modes()], ["learned"])

    def test_session_metadata_reads_do_not_block_on_io_lock(self) -> None:
        from nulz.protocols.uds import UdsDidSpec, UdsSession

        conn = _FakeConn(TransportConfig(provider_id="mock-can", channel="m0"))
        conn.open()
        uds = UdsSession(
            conn,
            dids=(UdsDidSpec(did=0x1001, key="rpm", label="RPM", length=2, scale=0.25),),
        )
        obd = Obd2Session(conn)
        ssm = SsmSession(conn)
        for sess in (uds, obd, ssm):
            with sess._lock:
                done = threading.Event()
                err: list[BaseException] = []

                def _reader(
                    s: ProtocolSession = sess,
                    ev: threading.Event = done,
                    errors: list[BaseException] = err,
                ) -> None:
                    try:
                        avail = s.available_parameters()
                        _ = s.default_poll_keys()
                        _ = s.selected_parameters()
                        if avail:
                            s.select_parameters([avail[0].key])
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)
                    finally:
                        ev.set()

                th = threading.Thread(target=_reader, daemon=True)
                th.start()
                self.assertTrue(done.wait(timeout=0.5), f"{sess.protocol_id} blocked on _lock")
                self.assertEqual(err, [])

    def test_connection_settings_persistence_excerpt_sidecar_mlg_case_and_guards(self) -> None:
        from nulz import excerpt as dashboard_excerpt
        from nulz import settings as dashboard_settings
        from nulz.channels import ChannelCatalog, ChannelSpec
        from nulz.model import TelemetryModel

        # 1. ConnectionSettings persists connect_mode/connect_target_id, never 'demo'.
        s_proto = dashboard_settings.Settings(
            connection=dashboard_settings.ConnectionSettings(
                provider_id="sm2",
                interface="can",
                channel="0",
                connect_mode="protocol",
                connect_target_id="builtin.obd2",
            )
        )
        raw = dashboard_settings.to_document(s_proto)
        restored = dashboard_settings.normalize_connection(raw["connection"])
        self.assertEqual(restored.connect_mode, "protocol")
        self.assertEqual(restored.connect_target_id, "builtin.obd2")
        demo_norm = dashboard_settings.normalize_connection(
            {"connect_mode": "demo", "connect_target_id": "builtin.obd2"}
        )
        self.assertEqual(demo_norm.connect_mode, "can")
        self.assertEqual(demo_norm.connect_target_id, "")

        # 2. MLG excerpt copies <stem>.channels.json, and load_mlg without sidecar preserves case
        #    and dotted plugin namespaces (e.g. ssm:P8, vendor.proto:rpm).
        long_key = "watch:very_long_canonical_channel_name_for_excerpt_test"
        with tempfile.TemporaryDirectory() as td:
            src_mlg = Path(td) / "source.mlg"
            cat = ChannelCatalog(
                (
                    ChannelSpec(key=long_key, label="Long", unit="V", group="Watch", digits=2),
                    ChannelSpec(key="ssm:P8", label="RPM", unit="rpm", group="SSM", digits=0),
                    ChannelSpec(
                        key="vendor.proto:rpm",
                        label="Proto RPM",
                        unit="rpm",
                        group="Proto",
                        digits=0,
                    ),
                )
            )
            model = TelemetryModel()
            rec = dashboard_recording.TelemetryMlgRecorder(
                src_mlg,
                start_epoch=time.time(),
                bindings=dashboard_recording.build_bindings(cat),
            )
            for i in range(4):
                model.ingest_protocol_sample(
                    {long_key: 1.0 + i, "ssm:P8": 900.0 + i, "vendor.proto:rpm": 900.0 + i},
                    timestamp=float(i) * 0.2,
                    received_monotonic=float(i) * 0.2,
                )
                rec.append(model, float(i) * 0.2)
            rec.close()

            tl = dashboard_replay.load_mlg(src_mlg)
            out_mlg = Path(td) / "cut.mlg"
            dashboard_excerpt.save_excerpt(tl, 0.0, 0.6, out_mlg)
            self.assertTrue(dashboard_recording.channels_sidecar_path(out_mlg).is_file())
            cut_tl = dashboard_replay.load_mlg(out_mlg)
            self.assertIn(long_key, cut_tl.columns)

            # Remove sidecar and verify ssm:P8 and vendor.proto:rpm survive verbatim.
            dashboard_recording.channels_sidecar_path(out_mlg).unlink()
            no_sc_tl = dashboard_replay.load_mlg(out_mlg)
            self.assertIn("ssm:P8", no_sc_tl.columns)
            self.assertIn("vendor.proto:rpm", no_sc_tl.columns)

        # 3. bus_exclusive blocks start_pcan(); connecting protocol blocks start_recording().
        open_entered = threading.Event()
        allow_open = threading.Event()
        host = _isolated_host()
        tp = _FakeTransportProvider(
            on_open=lambda _c: (open_entered.set(), allow_open.wait(timeout=3.0))
        )
        pp = _MockLiveProtocolProvider()
        host.transports.register(tp)
        host.protocols.register(pp)
        tgt = DiagnosticTargetSpec(
            target_id="mock.ecm.guard",
            name="Guard ECM",
            protocol_id="mock_live",
            transport_hint="can",
            supports_live_polling=True,
        )
        host.diagnostics.register(_MockDiagProvider((tgt,)))
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            try:
                ctrl.acquire_bus_exclusive("test_lock")
                self.assertFalse(ctrl.start_pcan("mock0", provider_id="mock-can", interface="can"))
                ctrl.release_bus_exclusive("test_lock")

                self.assertTrue(
                    ctrl.start_protocol_target(
                        tgt,
                        channel="mock0",
                        provider_id="mock-can",
                        interface="can",
                    )
                )
                self.assertTrue(open_entered.wait(timeout=2.0))
                self.assertFalse(ctrl.start_recording(Path(td) / "too_early.mlg"))
                self.assertIn("waiting", ctrl.record_status.lower())
            finally:
                allow_open.set()
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
