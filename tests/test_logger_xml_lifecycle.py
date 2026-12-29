"""Unit tests for RomRaider logger.xml autoload, clearing, units, filtering, and set_logger_def."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from nulz import replay
from nulz import settings as dashboard_settings
from nulz.controller import DashboardController, PumpBudget
from nulz.diagnostics import DiagnosticTargetSpec
from nulz.plugins import create_plugin_host
from nulz.plugins.subaru.plugin import SUBARU_SSM_ECU_TARGET
from nulz.protocols import (
    SSM_CMD_CAN_ECU_INIT,
    SSM_RESP_CAN_ECU_INIT,
    Obd2Protocol,
    ProtocolSample,
    RomRaiderLoggerXmlProvider,
    SsmProtocol,
    format_logger_xml_summary,
)
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)
from tests._protocols_helpers import SAMPLE_LOGGER_XML, _IsoTpLoopbackEcuConnection

NO_DTC_LOGGER_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<logger>
  <protocols>
    <protocol id="SSM">
      <parameters>
        <parameter id="P8" name="Engine Speed" ecubyteindex="8" ecubit="6" target="1">
          <address length="2">0x00000E</address>
          <conversions>
            <conversion units="rpm" expr="x/4" format="0" />
          </conversions>
        </parameter>
        <parameter id="P29" name="Fuel Economy" ecubyteindex="8" ecubit="7" target="1">
          <address length="1">0x000029</address>
          <conversions>
            <conversion units="L/100km" expr="x/10" format="0.0" />
            <conversion units="mpg" expr="x/5" format="0.0" />
          </conversions>
        </parameter>
      </parameters>
    </protocol>
  </protocols>
</logger>
"""


def _isolated_subaru_host():
    return create_plugin_host(
        include_entry_points=False,
        plugin_dirs=(),
        enabled_ids=("subaru",),
    )


def _make_ssm_can_handler(ram_map: dict[int, int], *, cap_bytes: bytes = bytes([0xF0])):
    init_body = bytes.fromhex("123456") + bytes.fromhex("4B12784007") + cap_bytes

    def handler(req: bytes) -> bytes:
        cmd = req[0]
        if cmd == SSM_CMD_CAN_ECU_INIT:
            return bytes([SSM_RESP_CAN_ECU_INIT]) + init_body
        if cmd == 0xA8:
            addrs = [int.from_bytes(req[pos : pos + 3], "big") for pos in range(2, len(req), 3)]
            return bytes([0xE8]) + bytes(ram_map.get(a, 0) for a in addrs)
        return bytes([0x7F, cmd, 0x11])

    return handler


class _SimIsoTpProvider(TransportProvider):
    provider_id = "sim-isotp-lxml"
    name = "Sim ISO-TP"
    capabilities = TransportCapabilities(can_frames=True, isotp_native=False, kline_bytes=False)

    def __init__(
        self,
        handler: Any,
        *,
        on_open_entered: threading.Event | None = None,
        allow_open: threading.Event | None = None,
    ) -> None:
        self._handler = handler
        self._on_open_entered = on_open_entered
        self._allow_open = allow_open

    def probe_devices(self):
        return ()

    def open(self, config: TransportConfig) -> TransportConnection:
        del config
        if self._on_open_entered is not None:
            self._on_open_entered.set()
        if self._allow_open is not None:
            self._allow_open.wait(timeout=3.0)
        return _IsoTpLoopbackEcuConnection(self._handler)


def _wait_until(ctrl: DashboardController, predicate: Any, *, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        ctrl.pump_step(PumpBudget(max_ns=0))
        if predicate():
            return True
        time.sleep(0.01)
    ctrl.pump_step(PumpBudget(max_ns=0))
    return bool(predicate())


class LoggerXmlLifecycleTests(unittest.TestCase):
    def test_format_logger_xml_summary_handles_version_and_zero_dtcs(self) -> None:
        defn_full = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        self.assertEqual(
            format_logger_xml_summary(defn_full),
            "SSM v370 \u00b7 4 params, 2 extended, 1 switch, 2 DTCs",
        )
        defn_no_dtc = RomRaiderLoggerXmlProvider().load_bytes(NO_DTC_LOGGER_XML)
        self.assertEqual(
            format_logger_xml_summary(defn_no_dtc),
            "SSM \u00b7 2 params, 0 extended, 0 switches, 0 DTCs",
        )

    def test_startup_autoload_valid_missing_and_invalid_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            settings_path = td_path / "settings.json"
            xml_path = td_path / "logger_STD_EN.xml"
            xml_path.write_bytes(SAMPLE_LOGGER_XML)

            # 1. Valid persisted path autoloads cleanly with zero warning notices.
            dashboard_settings.save(
                settings_path,
                dashboard_settings.Settings(logger_xml_path=str(xml_path)),
            )
            ctrl = DashboardController(settings_path=settings_path)
            try:
                self.assertIsNotNone(ctrl.logger_xml_definition)
                self.assertEqual(ctrl.logger_xml_error, "")
                self.assertEqual(ctrl.drain_notices(), ())
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P8"))
                self.assertIsNotNone(ctrl.catalog.get("ssm:P99"))
            finally:
                ctrl.close(timeout=2.0)

            # 2. Missing file degrades gracefully with non-fatal warning notice.
            missing_path = td_path / "missing_logger.xml"
            dashboard_settings.save(
                settings_path,
                dashboard_settings.Settings(logger_xml_path=str(missing_path)),
            )
            ctrl_missing = DashboardController(settings_path=settings_path)
            try:
                self.assertIsNone(ctrl_missing.logger_xml_definition)
                self.assertEqual(ctrl_missing.settings.logger_xml_path, str(missing_path))
                self.assertIn("not found", ctrl_missing.logger_xml_error.lower())
                notices = ctrl_missing.drain_notices()
                self.assertEqual(len(notices), 1)
                self.assertEqual(notices[0].kind, "settings")
                self.assertEqual(notices[0].severity, "warning")
                self.assertIn("missing_logger.xml", notices[0].detail)
            finally:
                ctrl_missing.close(timeout=2.0)

            # 3. Malformed / invalid XML degrades gracefully with non-fatal warning notice.
            bad_xml = td_path / "broken_logger.xml"
            bad_xml.write_text("<logger><unclosed>", encoding="utf-8")
            dashboard_settings.save(
                settings_path,
                dashboard_settings.Settings(logger_xml_path=str(bad_xml)),
            )
            ctrl_bad = DashboardController(settings_path=settings_path)
            try:
                self.assertIsNone(ctrl_bad.logger_xml_definition)
                self.assertTrue(ctrl_bad.logger_xml_error)
                notices = ctrl_bad.drain_notices()
                self.assertEqual(len(notices), 1)
                self.assertEqual(notices[0].severity, "warning")
                self.assertIn("broken_logger.xml", notices[0].detail)
            finally:
                ctrl_bad.close(timeout=2.0)

    def test_load_logger_xml_uses_settings_unit_system_and_resyncs_offline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            settings_path = td_path / "settings.json"
            dashboard_settings.save(
                settings_path,
                dashboard_settings.Settings(unit_system="imperial"),
            )
            ctrl = DashboardController(settings_path=settings_path)
            try:
                defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
                ctrl.load_logger_xml(defn)
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P2"].unit, "degF")
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P9"].unit, "mph")
                assert ctrl.catalog is not None
                self.assertEqual(ctrl.catalog.unit_for("ssm:P2"), "degF")
                self.assertEqual(ctrl.catalog.unit_for("ssm:P9"), "mph")

                # Offline switch back to metric re-projects logger.xml channel units cleanly.
                ctrl.set_unit_system("metric")
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P2"].unit, "degC")
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P9"].unit, "km/h")
                self.assertEqual(ctrl.catalog.unit_for("ssm:P2"), "degC")

                # Non-affine conversions (L/100km <-> mpg) also follow offline unit_system switches.
                ctrl.load_logger_xml(RomRaiderLoggerXmlProvider().load_bytes(NO_DTC_LOGGER_XML))
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P29"].unit, "L/100km")
                ctrl.set_unit_system("imperial")
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P29"].unit, "mpg")
            finally:
                ctrl.close(timeout=2.0)

    def test_clear_logger_xml_unloads_offline_catalog_and_stale_model_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "settings.json")
            try:
                defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
                ctrl.load_logger_xml(defn, ecu_id="4B12784007")
                ctrl.ingest_protocol_sample(
                    ProtocolSample(
                        protocol_id="ssm",
                        timestamp=1.0,
                        values={"ssm:P8": 2400.0},
                        logparam_values={"P8": 2400.0},
                    ),
                    now=1.0,
                )
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P8"))
                self.assertAlmostEqual(float(ctrl.model.value("ssm:P8") or 0.0), 2400.0)

                epoch_before = ctrl.data_epoch
                self.assertTrue(ctrl.clear_logger_xml())
                self.assertIsNone(ctrl.logger_xml_definition)
                self.assertEqual(ctrl.logger_xml_error, "")
                self.assertGreater(ctrl.data_epoch, epoch_before)
                assert ctrl.catalog is not None
                self.assertIsNone(ctrl.catalog.get("ssm:P8"))
                self.assertIsNone(ctrl.model.value("ssm:P8"))
                self.assertNotIn("P8", ctrl.model.logparam_values)
                # Second clear is a clean no-op returning False.
                self.assertFalse(ctrl.clear_logger_xml())
            finally:
                ctrl.close(timeout=2.0)

    def test_live_session_excludes_unfiltered_offline_logger_xml_and_supports_reload_clear(
        self,
    ) -> None:
        defn_full = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        defn_small = RomRaiderLoggerXmlProvider().load_bytes(NO_DTC_LOGGER_XML)
        ram_map = {
            0x000008: 128,  # 88 C
            0x00000E: 0x3E,
            0x00000F: 0x80,  # 4000 RPM
            0x000010: 60,  # 60 km/h
            0x000029: 85,  # 8.5 L/100km
            0xFF6000: 100,
            0xFF6001: 0,
            0x000061: 0x10,
        }
        host = _isolated_subaru_host()
        host.transports.register(_SimIsoTpProvider(_make_ssm_can_handler(ram_map)))

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "settings.json", plugin_host=host)
            try:
                # 1. Offline: unfiltered P99 is visible for offline browsing.
                ctrl.load_logger_xml(defn_full)
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P99"))

                # 2. Live initialized SSM session: catalog uses ONLY session.channel_defs()
                # (no unfiltered P99), while include_live_sessions=False keeps offline defs.
                self.assertTrue(
                    ctrl.start_protocol_target(
                        SUBARU_SSM_ECU_TARGET,
                        channel="sim0",
                        provider_id="sim-isotp-lxml",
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
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P8"))
                self.assertIsNotNone(ctrl.catalog.get("ssm:E2"))
                self.assertIsNone(ctrl.catalog.get("ssm:P99"))
                self.assertIsNone(ctrl.base_catalog(include_replay=False).get("ssm:P99"))
                self.assertIsNotNone(ctrl.base_catalog(include_live_sessions=False).get("ssm:P99"))

                # 3. Reloading logger.xml updates the active SsmSession cleanly without reconnect,
                # preserving still-valid selected keys and dropping removed ones.
                ctrl.load_logger_xml(defn_small)
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P8"))
                self.assertIsNotNone(ctrl.catalog.get("ssm:P29"))
                self.assertIsNone(ctrl.catalog.get("ssm:P2"))
                self.assertIsNone(ctrl.catalog.get("ssm:P99"))
                self.assertIsNone(ctrl.model.value("ssm:P2"))
                sess = ctrl.primary_protocol_session()
                assert sess is not None
                self.assertEqual(sess.selected_parameters(), ("ssm:P8",))
                sess.select_parameters(["ssm:P8", "ssm:P29"])
                self.assertTrue(_wait_until(ctrl, lambda: ctrl.model.value("ssm:P29") is not None))
                self.assertAlmostEqual(float(ctrl.model.value("ssm:P29") or 0.0), 8.5, places=2)

                # 4. Clearing logger.xml while connected unloads live channels and stale values.
                self.assertTrue(ctrl.clear_logger_xml())
                assert ctrl.catalog is not None
                self.assertIsNone(ctrl.catalog.get("ssm:P8"))
                self.assertIsNone(ctrl.catalog.get("ssm:P29"))
                self.assertIsNone(ctrl.model.value("ssm:P8"))
                sess = ctrl.primary_protocol_session()
                assert sess is not None
                self.assertEqual(sess.available_parameters(), ())
                self.assertEqual(sess.selected_parameters(), ())

                # 5. Re-loading logger.xml onto a connected session resumes live polling!
                ctrl.load_logger_xml(defn_full)
                self.assertTrue(_wait_until(ctrl, lambda: ctrl.model.value("ssm:P8") is not None))
                self.assertAlmostEqual(float(ctrl.model.value("ssm:P8") or 0.0), 4000.0, places=1)
                self.assertIsNone(ctrl.catalog.get("ssm:P99"))

                # 6. Disconnecting restores offline unfiltered catalog browsing (including P99).
                ctrl.stop_source()
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P99"))

                # 7. Active non-SSM session (OBD-II) also avoids unfiltered offline ssm:* overlay.
                obd_conn = _IsoTpLoopbackEcuConnection(lambda _r: b"\x41\x05\x7d")
                obd_sess = Obd2Protocol().create_session(obd_conn)
                sid = ctrl.attach_protocol_session(obd_sess, start_thread=False)
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("obd:ect"))
                self.assertIsNone(ctrl.catalog.get("ssm:P99"))
                ctrl.detach_protocol_session(sid)
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P99"))
            finally:
                ctrl.close(timeout=2.0)

    def test_ssm_session_set_logger_def_reconciles_selection_and_is_thread_safe(self) -> None:
        defn_full = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        defn_small = RomRaiderLoggerXmlProvider().load_bytes(NO_DTC_LOGGER_XML)
        ram_map = {
            0x000008: 128,
            0x00000E: 0x3E,
            0x00000F: 0x80,
            0x000010: 60,
            0x000029: 75,
        }
        conn = _IsoTpLoopbackEcuConnection(_make_ssm_can_handler(ram_map))
        ssm = SsmProtocol().create_session(conn, logger_def=None, transport_mode="can")

        with ssm:
            # Before ecu_init: set_logger_def never selects wildcard PIDs.
            ssm.set_logger_def(defn_full)
            self.assertEqual(ssm.selected_parameters(), ())

            # After ecu_init with logger_def=None -> set_logger_def auto-selects defaults.
            ssm.set_logger_def(None)
            ssm.ecu_init()
            self.assertEqual(ssm.available_parameters(), ())
            self.assertEqual(ssm.poll_once().values, {})

            avail = ssm.set_logger_def(defn_full)
            self.assertIn("ssm:P8", {p.key for p in avail})
            self.assertNotIn("ssm:P99", {p.key for p in avail})
            self.assertIn("ssm:P8", ssm.selected_parameters())

            # Custom selection keeps still-valid keys across reload and drops removed ones.
            ssm.select_parameters(["ssm:P8", "ssm:P2"])
            ssm.set_logger_def(defn_small)
            self.assertEqual(ssm.selected_parameters(), ("ssm:P8",))

            # Concurrency check: poll loop + rapid set_logger_def swaps + state readers.
            stop_ev = threading.Event()
            errors: list[Exception] = []

            def _poller() -> None:
                try:
                    while not stop_ev.is_set():
                        ssm.poll_once(timeout_s=0.2)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            def _reader() -> None:
                try:
                    while not stop_ev.is_set():
                        _ = ssm.available_parameters()
                        _ = ssm.selected_parameters()
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            t_poll = threading.Thread(target=_poller, daemon=True)
            t_read = threading.Thread(target=_reader, daemon=True)
            t_poll.start()
            t_read.start()
            try:
                for _ in range(25):
                    ssm.set_logger_def(defn_full)
                    ssm.set_logger_def(None)
                    ssm.set_logger_def(defn_small)
            finally:
                stop_ev.set()
                t_poll.join(timeout=2.0)
                t_read.join(timeout=2.0)

            self.assertEqual(errors, [])
            sample = ssm.poll_once()
            self.assertAlmostEqual(sample.values.get("ssm:P8", 0.0), 4000.0, places=1)

    def test_start_protocol_target_reconciles_mid_connect_logger_xml_and_explicit_override(
        self,
    ) -> None:
        defn_full = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        defn_small = RomRaiderLoggerXmlProvider().load_bytes(NO_DTC_LOGGER_XML)
        ram_map = {0x000008: 128, 0x00000E: 0x3E, 0x00000F: 0x80, 0x000010: 60, 0x000029: 85}
        entered = threading.Event()
        allow = threading.Event()
        host = _isolated_subaru_host()
        host.transports.register(
            _SimIsoTpProvider(
                _make_ssm_can_handler(ram_map),
                on_open_entered=entered,
                allow_open=allow,
            )
        )

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "settings.json", plugin_host=host)
            try:
                # 1. Start SSM connect with logger_xml_def=None, load XML while open() blocks.
                self.assertTrue(
                    ctrl.start_protocol_target(
                        SUBARU_SSM_ECU_TARGET,
                        channel="sim0",
                        provider_id="sim-isotp-lxml",
                        interface="can",
                        poll_interval_s=0.01,
                    )
                )
                self.assertTrue(entered.wait(timeout=2.0))
                ctrl.load_logger_xml(defn_full)
                allow.set()

                self.assertTrue(
                    _wait_until(
                        ctrl,
                        lambda: (
                            ctrl.primary_protocol_session() is not None
                            and ctrl.model.value("ssm:P8") is not None
                        ),
                    )
                )
                sess = ctrl.primary_protocol_session()
                assert sess is not None
                self.assertIs(getattr(sess, "logger_def", None), defn_full)
                self.assertGreater(len(sess.available_parameters()), 0)
                self.assertAlmostEqual(float(ctrl.model.value("ssm:P8") or 0.0), 4000.0, places=1)
                ctrl.stop_source()

                # 2. Target with explicit protocol_options["logger_def"] is NOT overwritten.
                explicit_target = DiagnosticTargetSpec(
                    target_id="test.ssm.explicit",
                    name="Explicit SSM",
                    protocol_id="ssm",
                    transport_hint="can",
                    supports_live_polling=True,
                    protocol_options={"logger_def": defn_small},
                )
                self.assertTrue(
                    ctrl.start_protocol_target(
                        explicit_target,
                        channel="sim0",
                        provider_id="sim-isotp-lxml",
                        interface="can",
                        poll_interval_s=0.01,
                    )
                )
                self.assertTrue(
                    _wait_until(
                        ctrl,
                        lambda: ctrl.primary_protocol_session() is not None,
                    )
                )
                sess2 = ctrl.primary_protocol_session()
                assert sess2 is not None
                self.assertIs(getattr(sess2, "logger_def", None), defn_small)
                ctrl.clear_logger_xml()
                self.assertIs(getattr(sess2, "logger_def", None), defn_small)
                self.assertIn("ssm:P29", {p.key for p in sess2.available_parameters()})
            finally:
                allow.set()
                ctrl.close(timeout=2.0)

    def test_inflight_samples_do_not_resurrect_cleared_or_dropped_channels(self) -> None:
        defn_full = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        defn_small = RomRaiderLoggerXmlProvider().load_bytes(NO_DTC_LOGGER_XML)
        ram_map = {0x000008: 128, 0x00000E: 0x3E, 0x00000F: 0x80, 0x000010: 60, 0x000029: 85}
        conn = _IsoTpLoopbackEcuConnection(_make_ssm_can_handler(ram_map))
        ssm = SsmProtocol().create_session(conn, logger_def=defn_full, transport_mode="can")

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "settings.json")
            try:
                ctrl.load_logger_xml(defn_full)
                ssm.open()
                ssm.discover_parameters()
                sid = ctrl.attach_protocol_session(ssm, start_thread=True, poll_interval_s=60.0)
                port = ctrl._protocol_sessions[sid][3]
                assert port is not None

                # Queue an in-flight sample containing P8, P2, and a dynamic watch:* key,
                # then reload a narrower logger.xml dropping P2 before pumping the inbox.
                port.post(
                    ProtocolSample(
                        protocol_id="ssm",
                        timestamp=10.0,
                        values={"ssm:P8": 4000.0, "ssm:P2": 90.0, "watch:fbkc": -1.4},
                        logparam_values={"P8": 4000.0, "P2": 90.0},
                    )
                )
                ctrl.load_logger_xml(defn_small)
                deadline = time.monotonic() + 2.0
                res = ctrl.pump_step(PumpBudget(max_ns=0))
                while res.more_work and time.monotonic() < deadline:
                    time.sleep(0.001)
                    res = ctrl.pump_step(PumpBudget(max_ns=0))
                self.assertFalse(res.more_work)
                self.assertIsNone(ctrl.model.value("ssm:P2"))
                self.assertNotIn("P2", ctrl.model.logparam_values)
                self.assertAlmostEqual(float(ctrl.model.value("ssm:P8") or 0.0), 4000.0, places=1)
                self.assertAlmostEqual(
                    float(ctrl.model.logparam_values.get("P8", 0.0)), 4000.0, places=1
                )
                self.assertAlmostEqual(float(ctrl.model.value("watch:fbkc") or 0.0), -1.4, places=2)

                # Queue another in-flight sample, clear logger.xml, and verify zero resurrection.
                port.post(
                    ProtocolSample(
                        protocol_id="ssm",
                        timestamp=11.0,
                        values={"ssm:P8": 4200.0},
                        logparam_values={"P8": 4200.0},
                    )
                )
                ctrl.clear_logger_xml()
                deadline = time.monotonic() + 2.0
                res = ctrl.pump_step(PumpBudget(max_ns=0))
                while res.more_work and time.monotonic() < deadline:
                    time.sleep(0.001)
                    res = ctrl.pump_step(PumpBudget(max_ns=0))
                self.assertFalse(res.more_work)
                self.assertIsNone(ctrl.model.value("ssm:P8"))
                self.assertNotIn("P8", ctrl.model.logparam_values)
            finally:
                ctrl.close(timeout=2.0)

    def test_offline_unit_resync_across_session_detach_unrelated_values_and_deferred_clear(
        self,
    ) -> None:
        defn_small = RomRaiderLoggerXmlProvider().load_bytes(NO_DTC_LOGGER_XML)
        defn_full = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        ram_map = {0x000008: 128, 0x00000E: 0x3E, 0x00000F: 0x80, 0x000029: 85}
        conn = _IsoTpLoopbackEcuConnection(_make_ssm_can_handler(ram_map))
        ssm = SsmProtocol().create_session(conn, logger_def=defn_small, transport_mode="can")

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "settings.json")
            try:
                # 1. Switch unit_system while SsmSession is attached, then detach -> offline P29
                #    reflects imperial ("mpg"), not stale metric ("L/100km").
                ctrl.load_logger_xml(defn_small)
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P29"].unit, "L/100km")
                ssm.open()
                ssm.discover_parameters()
                sid = ctrl.attach_protocol_session(ssm, start_thread=False)
                ctrl.set_unit_system("imperial")
                ctrl.detach_protocol_session(sid)
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P29"].unit, "mpg")
                assert ctrl.catalog is not None
                self.assertEqual(ctrl.catalog.unit_for("ssm:P29"), "mpg")

                # 2. Unrelated protocol_values (obd:ect) must NOT block offline logger.xml resync.
                ctrl.ingest_protocol_sample(
                    ProtocolSample(protocol_id="obd2", timestamp=1.0, values={"obd:ect": 90.0}),
                    now=1.0,
                )
                ctrl.set_unit_system("metric")
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P29"].unit, "L/100km")
                self.assertEqual(ctrl.catalog.unit_for("ssm:P29"), "L/100km")

                # 3. Active offline ssm:P2 sample defers reprojection (preserving 100 C -> 212 F),
                #    then resyncs once model.protocol_values is cleared and rebuilt.
                ctrl.load_logger_xml(defn_full)
                ctrl.ingest_protocol_sample(
                    ProtocolSample(protocol_id="ssm", timestamp=2.0, values={"ssm:P2": 100.0}),
                    now=2.0,
                )
                ctrl.set_unit_system("imperial")
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P2"].unit, "degC")
                val_f = ctrl.metric_value("ssm:P2")
                assert isinstance(val_f, (int, float))
                self.assertAlmostEqual(float(val_f), 212.0, places=1)
                ctrl.model.clear_protocol_values()
                ctrl._rebuild_protocol_channel_defs()
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P2"].unit, "degF")
            finally:
                ctrl.close(timeout=2.0)

    def test_reload_and_clear_logger_xml_during_replay_preserve_replay_logparams(self) -> None:
        defn_full = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
        defn_small = RomRaiderLoggerXmlProvider().load_bytes(NO_DTC_LOGGER_XML)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            csv_path = td_path / "romraider_log.csv"
            csv_path.write_text(
                "Time (msec),Engine Speed (rpm),Coolant Temperature (C)\n0,3000,88\n500,4500,90\n",
                encoding="utf-8",
            )
            ctrl = DashboardController(settings_path=td_path / "settings.json")
            try:
                ctrl.load_logger_xml(defn_full)
                tl = replay.load_timeline(csv_path, catalog=ctrl.base_catalog())
                ctrl.open_replay(tl)
                ctrl.replay_seek(0.5)
                self.assertIn("P8", ctrl._replay_logparam_aliases)
                self.assertAlmostEqual(
                    float(ctrl.model.logparam_values.get("P8", 0.0)), 4500.0, places=1
                )

                # Reloading a narrower logger.xml and clearing logger.xml during replay must NOT
                # wipe active replay values or logparam_values.
                ctrl.load_logger_xml(defn_small)
                self.assertAlmostEqual(
                    float(ctrl.model.logparam_values.get("P8", 0.0)), 4500.0, places=1
                )
                self.assertAlmostEqual(
                    float(ctrl.model.logparam_values.get("P2", 0.0)), 90.0, places=1
                )

                ctrl.clear_logger_xml()
                self.assertAlmostEqual(
                    float(ctrl.model.logparam_values.get("P8", 0.0)), 4500.0, places=1
                )
                self.assertAlmostEqual(
                    float(ctrl.model.logparam_values.get("P2", 0.0)), 90.0, places=1
                )
            finally:
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
