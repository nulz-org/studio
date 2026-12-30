"""Unit tests for serial K-Line, external sensors, timeline merge, and MLG recording."""

from __future__ import annotations

import json
import socket
import struct
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, cast

from nulz import settings as dashboard_settings
from nulz.controller import DashboardController, PumpBudget
from nulz.formats import mlvlg
from nulz.model import FrameRecord
from nulz.sources import PcanConfiguration
from nulz.transport import (
    AemUegoSerialParser,
    AemXSeriesCanParser,
    ExternalSensorConnection,
    ExternalSensorSample,
    ExternalSensorTransport,
    InnovateMtsParser,
    NmeaGpsParser,
    PythonCanTransport,
    SerialKlineTransport,
    TransportConfig,
    TransportError,
    UdpJsonSensorParser,
)
from tests.test_transport import _FakeCanModule


class _MockSerialPort:
    """Deterministic half-duplex K-Line serial stub with optional automatic TX echo."""

    def __init__(self, port: str, baudrate: int, timeout: float, *, echo: bool = True) -> None:
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.echo = echo
        self.closed = False
        self.break_history: list[bool] = []
        self._break_condition = False
        self.on_break_count_reply: tuple[int, bytes] | None = None
        self.tx_log: list[bytes] = []
        self.rx_buf = bytearray()

    @property
    def break_condition(self) -> bool:
        return self._break_condition

    @break_condition.setter
    def break_condition(self, value: bool) -> None:
        self._break_condition = bool(value)
        self.break_history.append(self._break_condition)
        if self._break_condition:
            # Emulate single-wire K-Line break framing noise (0x00) that flush() must discard.
            self.rx_buf.append(0x00)
        if (
            self.on_break_count_reply is not None
            and len(self.break_history) == self.on_break_count_reply[0]
        ):
            # Pending reply arrives after stop-bit flush (emulated via sleep callback in test).
            pass

    def write(self, data: bytes) -> int:
        raw = bytes(data)
        self.tx_log.append(raw)
        if self.echo:
            self.rx_buf = bytearray(raw) + self.rx_buf
        return len(raw)

    def read(self, n: int) -> bytes:
        chunk = bytes(self.rx_buf[:n])
        del self.rx_buf[:n]
        return chunk

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        self.rx_buf.clear()

    def reset_output_buffer(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class SerialKlineTransportTests(unittest.TestCase):
    """Tests for SerialKlineTransport discovery, echo stripping, fast init, and 5-baud init."""

    def test_serial_kline_echo_strip_fast_init_and_five_baud_init(self) -> None:
        created: list[_MockSerialPort] = []

        def _factory(port: str, baud: int, timeout: float) -> _MockSerialPort:
            sp = _MockSerialPort(port, baud, timeout, echo=True)
            created.append(sp)
            return sp

        prov = SerialKlineTransport(
            serial_factory=_factory,
            port_lister=lambda: [("/dev/ttyUSB0", "FT232R USB UART")],
        )
        devs = prov.discover()
        self.assertEqual(len(devs), 1)
        self.assertEqual(devs[0].channel, "/dev/ttyUSB0")

        # Default bitrate normalizes 500000 CAN default to 4800 (ssm) or 10400 (iso9141).
        cfg_default = TransportConfig(
            provider_id="serial-kline", interface="iso9141", channel="/dev/ttyUSB0"
        )
        with prov.open(cfg_default) as conn_iso:
            self.assertEqual(conn_iso.config.bitrate, 10_400)

        cfg = TransportConfig(
            provider_id="serial-kline", interface="ssm", channel="/dev/ttyUSB0", bitrate=4800
        )
        conn = prov.open(cfg)
        sp = created[-1]
        sleep_calls: list[float] = []

        def _fake_sleep(dt: float) -> None:
            sleep_calls.append(dt)

        orig_reset_input = sp.reset_input_buffer

        def _reset_and_reply() -> None:
            orig_reset_input()
            if (
                sp.on_break_count_reply is not None
                and len(sp.break_history) == sp.on_break_count_reply[0]
            ):
                sp.rx_buf.extend(sp.on_break_count_reply[1])
                sp.on_break_count_reply = None

        sp.reset_input_buffer = _reset_and_reply  # type: ignore[method-assign]

        conn._sleep = _fake_sleep
        try:
            # Write with automatic single-wire echo stripping leaves ECU reply intact.
            sp.rx_buf.extend(b"\x80\xf0\x10\x02\xff\x12\x93")
            self.assertEqual(conn.write_bytes(b"\x80\x10\xf0\x01\xbf\x40", strip_echo=True), 6)
            reply = conn.read_bytes(7, timeout_s=0.1)
            self.assertEqual(reply, b"\x80\xf0\x10\x02\xff\x12\x93")

            # Fast init toggles break_condition True -> False and flushes break 0x00 noise.
            conn.fast_init()
            self.assertEqual(sp.break_history[-2:], [True, False])
            self.assertEqual(bytes(sp.rx_buf), b"")

            # 5-baud init flushes noise, waits W4, sends ~KB2, consumes ~addr, returns [KB1, KB2].
            sp.break_history.clear()
            sp.on_break_count_reply = (10, b"\x55\x08\x08" + bytes([0x33 ^ 0xFF]))
            kb = conn.five_baud_init(0x33)
            self.assertEqual(kb, b"\x08\x08")
            self.assertEqual(len(sp.break_history), 10)
            self.assertEqual(sp.tx_log[-1], bytes([0x08 ^ 0xFF]))
            self.assertEqual(bytes(sp.rx_buf), b"")

            # Echo mismatch or total echo timeout raises TransportError.
            sp.echo = False
            sp.rx_buf.extend(b"\xde\xad")
            with self.assertRaises(TransportError):
                conn.write_bytes(b"\xaa\xbb", strip_echo=True)
            sp.rx_buf.clear()
            with self.assertRaises(TransportError):
                conn.write_bytes(b"\xaa\xbb", strip_echo=True)
        finally:
            conn.close()
        self.assertTrue(sp.closed)


class ExternalSensorsAndTimelineMergeTests(unittest.TestCase):
    """Tests for Innovate/AEM wideband, GPS NMEA, UDP input, and shared timeline + MLG."""

    def test_parsers_innovate_aem_nmea_and_udp(self) -> None:
        # 1. Innovate MTS ISP2 packet: 0xB2 (R=1) and 0xA2 (R=0), LC-1 signature bit (0x42),
        # resync on corrupted high-bit payload byte, and NaN clear on status != 0.
        af_mult = 147  # 0b10010011 -> bit7=1 (in d0 bit0), bits6..0=0x13 (in d1)
        d0 = 0x42 | ((af_mult >> 7) & 0x01)
        d1 = af_mult & 0x7F
        raw_lam = 500  # (500 + 500) / 1000 = 1.000
        d2 = (raw_lam >> 7) & 0x3F
        d3 = raw_lam & 0x7F
        pkt_r1 = bytes([0xB2, 0x82, d0, d1, d2, d3])
        pkt_r0 = bytes([0xA2, 0x82, d0, d1, d2, d3])
        d0_freeair = 0x42 | (1 << 2) | ((af_mult >> 7) & 0x01)
        pkt_dfco = bytes([0xB2, 0x82, d0_freeair, d1, d2, d3])
        innov = InnovateMtsParser()
        # Prefix with a false header then a real packet (bit7=1 in payload must resync).
        s_in = innov.feed_bytes(b"\xb2\x82" + pkt_r1 + pkt_r0 + pkt_dfco, now=1.0)
        self.assertEqual(len(s_in), 3)
        self.assertAlmostEqual(s_in[0].values["ext:wb_lambda"], 1.0, places=3)
        self.assertAlmostEqual(s_in[0].values["ext:wb_afr"], 14.7, places=2)
        self.assertAlmostEqual(s_in[1].values["ext:wb_lambda"], 1.0, places=3)
        self.assertEqual(s_in[2].values["ext:wb_status"], 1.0)
        self.assertTrue(s_in[2].values["ext:wb_lambda"] != s_in[2].values["ext:wb_lambda"])  # NaN

        # 2. AEM UEGO ASCII serial.
        aem_ser = AemUegoSerialParser()
        s_as = aem_ser.feed_bytes(b"12.5\r\n12.8\r\n", now=2.0)
        self.assertEqual(len(s_as), 2)
        self.assertAlmostEqual(s_as[0].values["ext:wb_afr"], 12.5, places=2)
        self.assertAlmostEqual(s_as[1].values["ext:wb_lambda"], 12.8 / 14.7, places=3)

        # 3. AEM X-Series CAN (29-bit 0x00000180): lambda=0.85, O2=0.0%, vbat=13.8V (138*0.1).
        aem_can = AemXSeriesCanParser()
        data_ok = struct.pack(">HhBBBB", 8500, 0, 138, 0, 0x80, 0x00)
        # Standard 11-bit frame 0x180 MUST be ignored.
        self.assertEqual(
            aem_can.feed_can_frame(FrameRecord(0x180, data_ok, 0.0, 2.9, is_extended_id=False)),
            [],
        )
        s_ac = aem_can.feed_can_frame(FrameRecord(0x180, data_ok, 0.0, 3.0, is_extended_id=True))
        self.assertEqual(len(s_ac), 1)
        self.assertAlmostEqual(s_ac[0].values["ext:wb_lambda"], 0.85, places=4)
        self.assertAlmostEqual(s_ac[0].values["ext:wb_afr"], 0.85 * 14.7, places=2)
        self.assertAlmostEqual(s_ac[0].values["ext:wb_vbat"], 13.8, places=2)
        # Fault bit set -> emits NaN clear for lambda/AFR so stale values do not freeze.
        data_fault = struct.pack(">HhBBBB", 8500, 0, 138, 0, 0x80, 0x40)
        s_fault = aem_can.feed_can_frame(
            FrameRecord(0x180, data_fault, 0.0, 3.1, is_extended_id=True)
        )
        self.assertEqual(len(s_fault), 1)
        self.assertTrue(s_fault[0].values["ext:wb_lambda"] != s_fault[0].values["ext:wb_lambda"])
        # config.channel="0x181" configures CAN ID on ExternalSensorConnection.
        aem_conn = ExternalSensorTransport().open(
            TransportConfig(
                provider_id="external-sensor", interface="aem_xseries_can", channel="0x181"
            )
        )
        self.assertEqual(getattr(aem_conn.parser, "can_id", None), 0x181)
        aem_conn.close()

        # 4. GPS NMEA 0183 RMC + GGA with XOR checksum validation.
        def _nmea(body: str) -> bytes:
            cs = 0
            for c in body:
                cs ^= ord(c)
            return f"${body}*{cs:02X}\r\n".encode("ascii")

        gps = NmeaGpsParser()
        rmc = _nmea("GPRMC,123519,A,3540.8000,N,13945.9000,E,54.0,84.4,230326,003.1,W")
        gga = _nmea("GPGGA,123519,3540.8000,N,13945.9000,E,1,09,0.9,42.5,M,39.0,M,,")
        bad = b"$GPRMC,123519,A,3540.8000,N,13945.9000,E,54.0,84.4,230326,003.1,W*00\r\n"
        s_gps = gps.feed_bytes(bad + rmc + gga, now=4.0)
        self.assertEqual(len(s_gps), 2)
        self.assertAlmostEqual(s_gps[0].values["ext:gps_lat"], 35.68, places=4)
        self.assertAlmostEqual(s_gps[0].values["ext:gps_lon"], 139.765, places=4)
        self.assertAlmostEqual(s_gps[0].values["ext:gps_speed_kmh"], 54.0 * 1.852, places=2)
        self.assertAlmostEqual(s_gps[1].values["ext:gps_alt_m"], 42.5, places=1)
        self.assertEqual(s_gps[1].values["ext:gps_sats"], 9.0)

        # 5. UDP JSON and key=value parser.
        udp_p = UdpJsonSensorParser()
        s_u1 = udp_p.parse_datagram(b'{"wb_afr": 11.9, "fuel_psi": 51.5}', now=5.0)
        self.assertIsNotNone(s_u1)
        assert s_u1 is not None
        self.assertAlmostEqual(s_u1.values["ext:wb_afr"], 11.9)
        self.assertAlmostEqual(s_u1.values["ext:fuel_psi"], 51.5)
        s_u2 = udp_p.parse_datagram(b"oil_psi=62.4, ethanol_pct=85", now=5.1)
        self.assertIsNotNone(s_u2)
        assert s_u2 is not None
        self.assertAlmostEqual(s_u2.values["ext:oil_psi"], 62.4)
        self.assertAlmostEqual(s_u2.values["ext:ethanol_pct"], 85.0)

    def test_udp_sensor_merges_onto_shared_timeline_and_records_in_mlg(self) -> None:
        prov = ExternalSensorTransport()
        conn = prov.open(
            TransportConfig(
                provider_id="external-sensor", interface="udp_json", channel="127.0.0.1:0"
            )
        )
        self.assertIsNotNone(conn.bound_port)
        port = conn.bound_port
        assert port is not None

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json")
            mlg_path = Path(td) / "merged.mlg"
            try:
                sid = ctrl.attach_external_sensor(
                    conn.config,
                    sensor_id="udp-wb",
                    connection=conn,
                    start_thread=True,
                )
                self.assertIn(sid, ctrl.active_external_sensors())

                # Send a real UDP datagram including a >33-byte key to verify MLG label truncation.
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                    datagram = (
                        b'{"wb_afr": 12.45, "gps_speed_kmh": 98.5, '
                        b'"boost_pressure_manifold_absolute_kpa": 120.5}'
                    )
                    sender.sendto(datagram, ("127.0.0.1", port))

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    ctrl.pump()
                    if "ext:wb_afr" in ctrl.model.external_values:
                        break
                    time.sleep(0.01)

                self.assertAlmostEqual(ctrl.model.value("ext:wb_afr"), 12.45, places=3)
                gps_speed = ctrl.metric_value("ext:gps_speed_kmh")
                assert isinstance(gps_speed, float)
                self.assertAlmostEqual(gps_speed, 98.5, places=3)
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ext:wb_afr"))
                self.assertIsNotNone(ctrl.catalog.get("ext:gps_speed_kmh"))

                # External channels appear on the shared live TimeSeriesBuffer timeline.
                win = ctrl.series_window(("ext:wb_afr", "ext:gps_speed_kmh"))
                self.assertTrue(win.times)
                wb_last = win.series["ext:wb_afr"][-1]
                assert wb_last is not None
                self.assertAlmostEqual(wb_last, 12.45, places=3)

                # Record ECU demo snapshots + merged external sensor channels into one .mlg file.
                self.assertTrue(ctrl.start_demo())
                self.assertTrue(ctrl.start_recording(mlg_path))
                rec_deadline = time.monotonic() + 2.5
                while time.monotonic() < rec_deadline:
                    ctrl.pump()
                    if ctrl.model.stats().completed_groups >= 3:
                        break
                    time.sleep(0.01)
                ctrl.stop_recording()
                ctrl.stop_source()
                ctrl.detach_external_sensor(sid)
                # Detaching clears stale values and catalog entries, allowing re-attach.
                self.assertNotIn("ext:wb_afr", ctrl.model.external_values)
                assert ctrl.catalog is not None
                self.assertIsNone(ctrl.catalog.get("ext:wb_afr"))
                self.assertTrue(ctrl.drain_until_idle(timeout=3.0))
            finally:
                ctrl.close(timeout=2.0)

            self.assertTrue(mlg_path.is_file())
            val = mlvlg.validate_mlg(mlg_path)
            self.assertGreaterEqual(val.data_records, 1)
            # Confirm recorded MLG fields and rows include both ECU and external sensor channels.
            fields = mlvlg.read_fields(mlg_path)
            field_names = [f.name for f in fields]
            self.assertIn("ext:wb_afr", field_names)
            self.assertIn("ext:gps_speed_kmh", field_names)
            raw_mlg = mlg_path.read_bytes()
            data_begin, rec_len, parsed_fields = mlvlg.parse_header_and_fields(mlg_path, raw_mlg)
            afr_offset = mlvlg.record_length(parsed_fields[: field_names.index("ext:wb_afr")])
            pos = data_begin
            recorded_afrs: list[float] = []
            while pos < len(raw_mlg):
                blk_type = raw_mlg[pos]
                if blk_type == 0:
                    payload = raw_mlg[pos + 4 : pos + 4 + rec_len]
                    recorded_afrs.append(struct.unpack_from(">f", payload, afr_offset)[0])
                    pos += 4 + rec_len + 1
                elif blk_type == 1:
                    pos += 54
                else:
                    break
            self.assertTrue(any(abs(v - 12.45) < 1e-3 for v in recorded_afrs))

    def test_transport_keys_never_persisted_to_settings_json(self) -> None:
        injected = {
            "version": 2,
            "theme": "dark",
            "provider": "j2534",
            "provider_id": "j2534",
            "interface": "iso15765",
            "j2534_dll": r"C:\Windows\SysWOW64\op20pt32.dll",
            "serial_port": "COM4",
            "baudrate": 4800,
            "external_sensors": [{"interface": "udp_json"}],
        }
        parsed = dashboard_settings.normalize(injected)
        doc = dashboard_settings.to_document(parsed)
        for key in dashboard_settings.FORBIDDEN_PERSISTED_KEYS:
            self.assertNotIn(key, doc)

    def test_mcp_discover_adapters_returns_registered_providers_and_devices(self) -> None:
        from nulz.mcp.bridge import HeadlessWorkbenchBridge
        from nulz.mcp.grants import AuthStore
        from nulz.mcp.server import DashboardMcpServer
        from nulz.mcp.tools_can import _IsoTpCollector
        from nulz.raw_bus import RawCanFrame

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s_mcp.json")
            try:
                # 1. PcanConfiguration is hashable; non-CAN providers do not stop active source.
                self.assertIsInstance(hash(PcanConfiguration()), int)
                self.assertTrue(ctrl.start_demo())
                self.assertFalse(
                    ctrl.start_transport(
                        TransportConfig(
                            provider_id="serial-kline",
                            interface="ssm",
                            channel="/dev/ttyUSB0",
                            bitrate=0,
                        ),
                    )
                )
                self.assertTrue(ctrl.source_is_active())
                self.assertEqual(ctrl.bitrate, 500_000)

                # 2. _IsoTpCollector preserves OVERFLOW Flow Control (0x32) instead of CTS (0x30).
                coll = _IsoTpCollector()
                ov_ff = RawCanFrame(
                    seq=1,
                    direction="rx",
                    arbitration_id=0x7E8,
                    data=b"\x10\x00\x00\x00\x20\x00\xaa\xbb",
                    dlc=8,
                    timestamp=0.0,
                    received_monotonic=1.0,
                )
                self.assertTrue(coll.feed(ov_ff))
                self.assertIsNotNone(coll.error)
                self.assertIsNotNone(coll.last_flow_control_frame)
                assert coll.last_flow_control_frame is not None
                self.assertEqual(coll.last_flow_control_frame[0], 0x32)

                bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=Path(td) / "art")
                server = DashboardMcpServer(
                    bridge,
                    auth=AuthStore(config_dir=Path(td) / "cfg"),
                    port=0,
                    write_runtime_file=False,
                    auto_register_repo_proxies=False,
                )
                # 3. Read-only discover_can_adapters works under default read_only=True policy.
                resp_ro = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "discover_can_adapters", "arguments": {}},
                    },
                    read_only=True,
                )
                self.assertIsNotNone(resp_ro)
                assert isinstance(resp_ro, dict)
                res = cast("dict[str, Any]", resp_ro["result"])
                self.assertFalse(res.get("isError", False))
                body = json.loads(res["content"][0]["text"])
                pids = [p["provider_id"] for p in body["providers"]]
                self.assertIn("python-can", pids)
                self.assertIn("j2534", pids)
                self.assertIn("serial-kline", pids)
                self.assertIn("external-sensor", pids)
                self.assertTrue(isinstance(body["devices"], list))
                self.assertTrue(any(d["provider_id"] == "python-can" for d in body["devices"]))

                # 4. control_can_connection rejects non-CAN interface, requires confirmation for
                # J2534 (hardware_listen_only=False), and revokes prior session TX grants.
                resp_bad = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "control_can_connection",
                            "arguments": {
                                "action": "connect",
                                "provider": "j2534",
                                "interface": "iso15765",
                                "channel": "m.dll",
                            },
                        },
                    },
                    read_only=False,
                )
                assert isinstance(resp_bad, dict)
                self.assertTrue(cast("dict[str, Any]", resp_bad["result"]).get("isError", False))

                # J2534 CAN with listen_only=True still requires rationale/confirmation.
                resp_j2534_no_rat = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "control_can_connection",
                            "arguments": {
                                "action": "connect",
                                "provider": "j2534",
                                "interface": "can",
                                "channel": "m.dll",
                                "listen_only": True,
                            },
                        },
                    },
                    read_only=False,
                )
                assert isinstance(resp_j2534_no_rat, dict)
                self.assertTrue(
                    cast("dict[str, Any]", resp_j2534_no_rat["result"]).get("isError", False)
                )

                # Session TX grants from a previous bus are revoked on connect.
                from nulz.mcp.bridge import (
                    CanTxApprovalDecision,
                    CanTxConfirmationRequest,
                )

                grant_req = CanTxConfirmationRequest(
                    kind="send_frames",
                    action="send_can_frames",
                    rationale="seed session grant",
                    interface="python-can:virtual:vcan0",
                    bitrate=500_000,
                    ack_mode=True,
                    tx_ids=(0x7E0,),
                    allow_session_grant=True,
                )
                bridge.can_tx_gate().evaluate(
                    grant_req,
                    lambda _r: CanTxApprovalDecision("approve_session_ids"),
                )
                self.assertIn(0x7E0, bridge.can_tx_gate().granted_tx_ids())
                ctrl.transport_registry.register(PythonCanTransport(can_module=_FakeCanModule))
                resp_conn = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "control_can_connection",
                            "arguments": {
                                "action": "connect",
                                "provider": "python-can",
                                "interface": "virtual",
                                "channel": "vcan_revoke_test",
                                "listen_only": True,
                            },
                        },
                    },
                    read_only=False,
                )
                assert isinstance(resp_conn, dict)
                conn_res = cast("dict[str, Any]", resp_conn["result"])
                self.assertFalse(conn_res.get("isError", False))
                conn_body = json.loads(conn_res["content"][0]["text"])
                self.assertEqual(conn_body["revoked_tx_grants"], ["0x7E0"])
                self.assertEqual(bridge.can_tx_gate().granted_tx_ids(), ())
            finally:
                ctrl.close(timeout=2.0)

    def test_external_sensor_reattach_same_port_and_model_namespace_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s_reattach.json")
            try:
                # Re-attaching same sensor_id on the same UDP port must not raise EADDRINUSE.
                prov = ExternalSensorTransport()
                c1 = prov.open(
                    TransportConfig(
                        provider_id="external-sensor", interface="udp_json", channel="127.0.0.1:0"
                    )
                )
                port = c1.bound_port
                assert port is not None
                ctrl.attach_external_sensor(
                    c1.config, sensor_id="udp-re", connection=c1, start_thread=False
                )
                cfg_same = TransportConfig(
                    provider_id="external-sensor", interface="udp_json", channel=f"127.0.0.1:{port}"
                )
                ctrl.attach_external_sensor(cfg_same, sensor_id="udp-re", start_thread=False)
                self.assertEqual(ctrl.active_external_sensors(), ("udp-re",))

                # External sample is normalized under ext: and cannot clobber built-in rpm.
                ctrl.model.set_value("engine_rpm", 2500.0)
                ctrl.ingest_external_sample(
                    ExternalSensorSample("wb", 10.0, {"rpm": 9999.0}),
                    now=10.0,
                )
                self.assertEqual(ctrl.model.value("engine_rpm"), 2500.0)
                self.assertIsNone(ctrl.model.value("rpm"))
                self.assertEqual(ctrl.model.numeric_values().get("engine_rpm"), 2500.0)
                self.assertEqual(ctrl.model.value("ext:rpm"), 9999.0)
                self.assertIsNotNone(ctrl.model.field_age("ext:rpm", now=11.5))
                self.assertAlmostEqual(
                    ctrl.model.field_age("ext:rpm", now=11.5) or 0.0, 1.5, places=3
                )
                # clear_external_values removes the stale external key.
                self.assertTrue(ctrl.model.clear_external_values(("ext:rpm",)))
                self.assertNotIn("ext:rpm", ctrl.model.external_values)
            finally:
                ctrl.close(timeout=2.0)

    def test_python_can_and_gs_usb_skip_tx_echo_is_rx_false(self) -> None:
        from nulz.transport import GsUsbTransport

        class _FakeGsBus:
            def __init__(self, **_kwargs: Any) -> None:
                self.rx: list[Any] = []

            def recv(self, timeout: float | None = None) -> Any:
                del timeout
                return self.rx.pop(0) if self.rx else None

            def shutdown(self) -> None:
                pass

        gs_prov = GsUsbTransport(bus_factory=_FakeGsBus)
        with gs_prov.open(
            TransportConfig(provider_id="gs_usb", interface="can", channel="0", listen_only=False)
        ) as conn:
            echo = _FakeCanModule.Message(
                arbitration_id=0x7E0, data=b"\x02\x3e\x00\x00\x00\x00\x00\x00"
            )
            echo.is_rx = False
            reply = _FakeCanModule.Message(
                arbitration_id=0x7E8, data=b"\x02\x7e\x00\x00\x00\x00\x00\x00"
            )
            reply.is_rx = True
            conn.bus.rx.extend([echo, reply])
            frame = conn.recv_frame(timeout_s=0.0)
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertEqual(frame.arbitration_id, 0x7E8)
            self.assertFalse(conn.supports_nonblocking_burst_drain)

        prov = PythonCanTransport(can_module=_FakeCanModule)
        with prov.open(
            TransportConfig(
                provider_id="python-can", interface="pcan", channel="PCAN_USBBUS1", listen_only=True
            )
        ) as pcan_conn:
            echo = _FakeCanModule.Message(
                arbitration_id=0x7E0, data=b"\x02\x3e\x00\x00\x00\x00\x00\x00"
            )
            echo.is_rx = False
            reply = _FakeCanModule.Message(
                arbitration_id=0x7E8, data=b"\x02\x7e\x00\x00\x00\x00\x00\x00"
            )
            reply.is_rx = True
            pcan_conn.bus._rx.extend([echo, reply])
            pcan_frame = pcan_conn.recv_frame(timeout_s=0.0)
            self.assertIsNotNone(pcan_frame)
            assert pcan_frame is not None
            self.assertEqual(pcan_frame.arbitration_id, 0x7E8)
            self.assertTrue(pcan_conn.supports_nonblocking_burst_drain)

    def test_python_can_socketcan_accepts_local_is_rx_false_frames(self) -> None:
        prov = PythonCanTransport(can_module=_FakeCanModule)
        # Linux SocketCAN sets MSG_DONTROUTE (python-can is_rx=False) on frames
        # sent by other local processes (including vcan0 traffic), while
        # CAN_RAW_RECV_OWN_MSGS=0 already filters this socket's own TX frames.
        with prov.open(
            TransportConfig(
                provider_id="python-can",
                interface="socketcan",
                channel="vcan0",
                listen_only=False,
            )
        ) as sock_conn:
            local_frame = _FakeCanModule.Message(
                arbitration_id=0x7E8, data=b"\x02\x7e\x00\x00\x00\x00\x00\x00"
            )
            local_frame.is_rx = False
            sock_conn.bus._rx.append(local_frame)
            received = sock_conn.recv_frame(timeout_s=0.0)
            self.assertIsNotNone(received)
            assert received is not None
            self.assertEqual(received.arbitration_id, 0x7E8)
            self.assertEqual(received.data, b"\x02\x7e\x00\x00\x00\x00\x00\x00")

        # Non-SocketCAN backends such as PCAN must continue skipping is_rx=False echoes.
        with prov.open(
            TransportConfig(
                provider_id="python-can",
                interface="pcan",
                channel="PCAN_USBBUS1",
                listen_only=False,
            )
        ) as pcan_conn:
            echo = _FakeCanModule.Message(
                arbitration_id=0x7E0, data=b"\x02\x3e\x00\x00\x00\x00\x00\x00"
            )
            echo.is_rx = False
            reply = _FakeCanModule.Message(
                arbitration_id=0x7E8, data=b"\x02\x7e\x00\x00\x00\x00\x00\x00"
            )
            reply.is_rx = True
            pcan_conn.bus._rx.extend([echo, reply])
            pcan_frame = pcan_conn.recv_frame(timeout_s=0.0)
            self.assertIsNotNone(pcan_frame)
            assert pcan_frame is not None
            self.assertEqual(pcan_frame.arbitration_id, 0x7E8)
            pcan_conn.bus._rx.append(echo)
            self.assertIsNone(pcan_conn.recv_frame(timeout_s=0.0))

    def test_inbox_external_worker_exited_and_poll_crash_and_rollback(self) -> None:
        from nulz.inbox import Inbox, Origin, WorkerExited
        from nulz.transport.external_sensors import ExternalChannelDef

        inbox = Inbox(frame_limit=1)
        port = inbox.producer(Origin("external", 1, 0))
        self.assertEqual(
            port.post(ExternalSensorSample("s1", 1.0, {"ext:wb_afr": 14.7})),
            "accepted",
        )
        self.assertEqual(port.post(WorkerExited(at=1.1, detail="eof")), "accepted")

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s_crash.json")
            try:
                # 1. thread_factory failure must not leak channel defs / catalog / MLG bindings.
                c_fail = ExternalSensorTransport(
                    serial_factory=lambda port, baud, timeout: _MockSerialPort(
                        port, baud, timeout, echo=False
                    )
                ).open(
                    TransportConfig(
                        provider_id="external-sensor", interface="nmea_gps", channel="COM9"
                    )
                )
                orig_tf = ctrl.thread_factory
                ctrl.thread_factory = lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[assignment]
                with self.assertRaises(RuntimeError):
                    ctrl.attach_external_sensor(
                        c_fail.config, sensor_id="gps-fail", connection=c_fail, start_thread=True
                    )
                ctrl.thread_factory = orig_tf
                self.assertEqual(ctrl.active_external_sensors(), ())
                self.assertEqual(ctrl.external_sensor_channels(), ())
                assert ctrl.catalog is not None
                self.assertIsNone(ctrl.catalog.get("ext:gps_lat"))

                # 2. poll_samples() failure posts WorkerExited and pump_step() auto-detaches.
                class _FailingConn(ExternalSensorConnection):
                    def __init__(self) -> None:
                        super().__init__(
                            TransportConfig(
                                provider_id="external-sensor",
                                interface="udp_json",
                                channel="127.0.0.1:0",
                            )
                        )
                        self._open = True
                        self._calls = 0

                    def open(self) -> None:
                        self._open = True

                    def close(self) -> None:
                        self._open = False

                    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
                        return (ExternalChannelDef("ext:wb_afr", "Wideband AFR", "AFR", 2),)

                    def poll_samples(self, timeout_s: float = 0.05) -> list[ExternalSensorSample]:
                        self._calls += 1
                        if self._calls == 1:
                            return [
                                ExternalSensorSample("wb", time.monotonic(), {"ext:wb_afr": 14.2})
                            ]
                        raise TransportError("usb disconnected")

                fconn = _FailingConn()
                sid = ctrl.attach_external_sensor(
                    fconn.config, sensor_id="wb-crash", connection=fconn, start_thread=True
                )
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and sid in ctrl.active_external_sensors():
                    ctrl.pump_step(PumpBudget(max_ns=0))
                    time.sleep(0.01)
                self.assertNotIn(sid, ctrl.active_external_sensors())
                self.assertNotIn("ext:wb_afr", ctrl.model.external_values)
            finally:
                ctrl.close(timeout=2.0)

    def test_mlg_fit_ascii_expansion_and_protocol_validation_preserves_active_source(self) -> None:
        from nulz import recording
        from nulz.formats import mlvlg
        from nulz.transport.external_sensors import ExternalChannelDef

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s_proto.json")
            try:
                ext_ch = ExternalChannelDef(
                    key="ext:egt_1",
                    label="Exhaust Gas Temp Sensor 1 (°C) X",
                    unit="123456°C",
                    digits=1,
                    group="External Exhaust Sensors (°C) Extra",
                )
                bindings = recording.build_bindings(external_channels=(ext_ch,))
                ext_b = [b for b in bindings if b.source_kind == "external"]
                self.assertEqual(len(ext_b), 1)
                # Must encode cleanly without raising MlvlgError after ° -> deg expansion.
                encoded = mlvlg.encode_field(ext_b[0].spec)
                self.assertEqual(len(encoded), mlvlg.MLG_FIELD_SIZE)

                self.assertTrue(ctrl.start_demo())
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and ctrl.source_state != "connected":
                    ctrl.pump_step(PumpBudget(max_ns=0))
                    time.sleep(0.01)
                self.assertEqual(ctrl.source_state, "connected")
                # J2534 protocol="iso15765" is rejected without clobbering active source_state.
                ok = ctrl.start_transport(
                    TransportConfig(
                        provider_id="j2534", interface="can", protocol="iso15765", channel="m.dll"
                    ),
                )
                self.assertFalse(ok)
                self.assertTrue(ctrl.source_is_active())
                self.assertEqual(ctrl.source_state, "connected")
                notices = ctrl.drain_notices()
                self.assertTrue(
                    any(n.severity == "error" and "iso15765" in n.detail for n in notices)
                )
            finally:
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
