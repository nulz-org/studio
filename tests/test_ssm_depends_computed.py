"""Unit tests for RomRaider ``<depends>`` computed SSM2 parameters and E32 -> P200 fallback."""

from __future__ import annotations

import json
import struct
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, cast

from nulz.controller import DashboardController, PumpBudget
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.plugins import create_plugin_host
from nulz.plugins.subaru.plugin import SUBARU_SSM_ECU_TARGET
from nulz.protocols import (
    SSM_CMD_CAN_ECU_INIT,
    SSM_RESP_CAN_ECU_INIT,
    ProtocolSample,
    RomRaiderLoggerXmlProvider,
    SsmProtocol,
    parse_logger_xml_bytes,
)
from nulz.protocols.logger_xml_expr import compile_computed_expr
from nulz.rom import RomLiveTracker, RomSession
from nulz.rom.defs import AxisDef, RomDefinition, RomIdDef, ScalingDef, TableDef
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)
from tests._protocols_helpers import _IsoTpLoopbackEcuConnection

COMPUTED_LOGGER_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<logger version="370">
  <protocols>
    <protocol id="SSM" baud="4800">
      <parameters>
        <parameter id="P7" name="Manifold Absolute Pressure"
                   ecubyteindex="8" ecubit="7" target="1">
          <address>0x00000D</address>
          <conversions>
            <conversion units="kPa" expr="x" format="0" />
            <conversion units="bar" expr="x/100" format="0.000" />
            <conversion units="psi" expr="x*37/255" format="0.00" />
            <conversion units="inHg" expr="x*0.2953" format="0.00" />
            <conversion units="mmHg" expr="x*7.5" format="0" />
          </conversions>
        </parameter>
        <parameter id="P8" name="Engine Speed" ecubyteindex="8" ecubit="6" target="1">
          <address length="2">0x00000E</address>
          <conversions>
            <conversion units="rpm" expr="x/4" format="0" />
          </conversions>
        </parameter>
        <parameter id="P9" name="Vehicle Speed" ecubyteindex="8" ecubit="5" target="1">
          <address>0x000010</address>
          <conversions>
            <conversion units="km/h" expr="x" format="0" />
            <conversion units="mph" expr="x*0.621371192" format="0" />
          </conversions>
        </parameter>
        <parameter id="P12" name="Mass Airflow" ecubyteindex="8" ecubit="4" target="1">
          <address length="2">0x000013</address>
          <conversions>
            <conversion units="g/s" expr="x/100" format="0.00" />
            <conversion units="lb/min" expr="x/100*0.132277357" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P21" name="Fuel Injector #1 Pulse Width"
                   ecubyteindex="8" ecubit="3" target="1">
          <address>0x000020</address>
          <conversions>
            <conversion units="ms" expr="x*256/1000" format="0.00" />
            <conversion units="us" expr="x*256" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P24" name="Atmospheric Pressure"
                   ecubyteindex="8" ecubit="2" target="1">
          <address>0x000023</address>
          <conversions>
            <conversion units="kPa" expr="x" format="0" />
            <conversion units="bar" expr="x/100" format="0.000" />
            <conversion units="psi" expr="x*37/255" format="0.00" />
            <conversion units="inHg" expr="x*0.2953" format="0.00" />
            <conversion units="mmHg" expr="x*7.5" format="0" />
          </conversions>
        </parameter>
        <parameter id="P25" name="Manifold Relative Pressure"
                   ecubyteindex="8" ecubit="1" target="1">
          <address>0x000024</address>
          <conversions>
            <conversion units="kPa" expr="x-128" format="0" />
            <conversion units="bar" expr="(x-128)/100" format="0.000" />
            <conversion units="psi" expr="(x-128)*37/255" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P58" name="A/F Sensor #1" ecubyteindex="8" ecubit="0" target="1">
          <address>0x000046</address>
          <conversions>
            <conversion units="Lambda" expr="x/128" format="0.00" />
            <conversion units="AFR" expr="x/128*14.7" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P200" name="Engine Load (Calculated)" target="1">
          <depends>
            <ref parameter="P8" />
            <ref parameter="P12" />
          </depends>
          <conversions>
            <conversion units="g/rev" expr="(P12*60)/P8" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P201" name="Injector Duty Cycle" target="1">
          <depends>
            <ref parameter="P8" />
            <ref parameter="P21" />
          </depends>
          <conversions>
            <conversion units="%" expr="(P8*P21)/1200" format="0.00" />
          </conversions>
        </parameter>
        <parameter id="P202" name="Manifold Relative Pressure (Corrected)" target="1">
          <depends>
            <ref parameter="P7" />
            <ref parameter="P24" />
          </depends>
          <conversions>
            <conversion units="bar(g)" expr="[P7:bar]-[P24:bar]" format="0.000" />
            <conversion units="psi(g)" expr="[P7:psi]-[P24:psi]" format="0.00" />
            <conversion units="inHg" expr="[P7:inHg]-[P24:inHg]" format="0.00" />
            <conversion units="mmHg" expr="[P7:mmHg]-[P24:mmHg]" format="0" />
          </conversions>
        </parameter>
        <parameter id="P203" name="Fuel Consumption (Est.)" target="1">
          <depends>
            <ref parameter="P9" />
            <ref parameter="P12" />
            <ref parameter="P58" />
          </depends>
          <conversions>
            <conversion units="l/100km"
                        expr="(3600/[P9:km/h])*((P12/[P58:AFR])/761)*100" format="0.00" />
            <conversion units="km/l"
                        expr="([P9:km/h]/3600)/((P12/[P58:AFR])/761)" format="0.00" />
            <conversion units="mpg (US)"
                        expr="([P9:mph]/3600)/((P12/[P58:AFR])/2880)" format="0.00" />
          </conversions>
        </parameter>
      </parameters>
    </protocol>
  </protocols>
</logger>
"""


def _make_ssm_can_handler(
    ram_map: dict[int, int],
    *,
    cap_byte8: int = 0xFF,
    ecu_id_hex: str = "5204144007",
    a8_calls: list[list[int]] | None = None,
):
    init_body = bytes.fromhex("A21011") + bytes.fromhex(ecu_id_hex) + bytes([cap_byte8])

    def handler(req: bytes) -> bytes:
        cmd = req[0]
        if cmd == SSM_CMD_CAN_ECU_INIT:
            return bytes([SSM_RESP_CAN_ECU_INIT]) + init_body
        if cmd == 0xA8:
            addrs = [int.from_bytes(req[pos : pos + 3], "big") for pos in range(2, len(req), 3)]
            if a8_calls is not None:
                a8_calls.append(addrs)
            return bytes([0xE8]) + bytes(ram_map.get(addr, 0) for addr in addrs)
        return bytes([0x7F, cmd, 0x11])

    return handler


def _make_e32_rom_session() -> RomSession:
    """Build a minimal 3D Subaru-style ROM map with X=E32 (g/rev) and Y=P8 (RPM)."""
    buf = bytearray(0x100)
    # X axis (Engine Load, g/rev): 0.50, 1.00, 1.50, 2.00 (uint16 / 100)
    struct.pack_into(">HHHH", buf, 0x10, 50, 100, 150, 200)
    # Y axis (Engine Speed, RPM): 1000, 2000, 3000, 4000 (uint16)
    struct.pack_into(">HHHH", buf, 0x20, 1000, 2000, 3000, 4000)
    # 4x4 ignition table values
    for i in range(16):
        buf[0x40 + i] = 10 + i

    sc_load = ScalingDef(units="g/rev", expression="x/100", to_raw="x*100", format="0.00")
    sc_rpm = ScalingDef(units="RPM", expression="x", to_raw="x", format="0")
    tbl = TableDef(
        id="base_timing_3d",
        type="3D",
        name="Base Timing A",
        category="Ignition",
        description="Primary 3D timing map indexed by E32 and P8",
        address=0x40,
        storage_type="uint8",
        endian="big",
        size_x=4,
        size_y=4,
        scaling=ScalingDef(units="deg", expression="x", to_raw="x", format="0.0"),
        x_axis=AxisDef(
            kind="rom",
            name="Engine Load",
            address=0x10,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=sc_load,
            static_values=None,
            logparam="E32",
        ),
        y_axis=AxisDef(
            kind="rom",
            name="Engine Speed",
            address=0x20,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=sc_rpm,
            static_values=None,
            logparam="P8",
        ),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(xmlid="CAN_SUB01", internal_id_address=0, internal_id_string="CAN_SUB01"),
        checksum_layout=None,
        tables=(tbl,),
    )
    return RomSession(rom_def, bytes(buf))


class _SimIsoTpProvider(TransportProvider):
    provider_id = "sim-isotp-111"
    name = "Sim ISO-TP 111"
    capabilities = TransportCapabilities(can_frames=True, isotp_native=False, kline_bytes=False)

    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def probe_devices(self):
        return ()

    def open(self, config: TransportConfig) -> TransportConnection:
        del config
        return _IsoTpLoopbackEcuConnection(self._handler)


class ComputedExprCompilerTests(unittest.TestCase):
    def test_compiles_bare_unit_qualified_and_jep_expressions(self) -> None:
        c200 = compile_computed_expr("(P12*60)/P8", ("P8", "P12"))
        self.assertEqual([r.param_id for r in c200.refs], ["P12", "P8"])
        self.assertAlmostEqual(c200.evaluate((60.0, 3000.0)), 1.2, places=6)

        c202 = compile_computed_expr("[P7:bar]-[P24:bar]", ("P7", "P24"))
        self.assertEqual([(r.param_id, r.unit) for r in c202.refs], [("P7", "bar"), ("P24", "bar")])
        self.assertAlmostEqual(c202.evaluate((2.0, 1.01)), 0.99, places=6)

        c203 = compile_computed_expr(
            "(3600/[P9:km/h])*((P12/[P58:AFR])/761)*100",
            ("P9", "P12", "P58"),
        )
        self.assertEqual(
            [(r.param_id, r.unit) for r in c203.refs],
            [("P9", "km/h"), ("P58", "AFR"), ("P12", None)],
        )
        expected = (3600.0 / 100.0) * ((20.0 / 14.7) / 761.0) * 100.0
        self.assertAlmostEqual(c203.evaluate((100.0, 14.7, 20.0)), expected, places=5)

        cjep = compile_computed_expr("if(P8 > 0 && !0, (P12*60)/P8 + 2^2, 0)", ("P8", "P12"))
        self.assertAlmostEqual(cjep.evaluate((3000.0, 60.0)), 5.2, places=6)
        self.assertAlmostEqual(cjep.evaluate((0.0, 60.0)), 0.0, places=6)

    def test_rejects_unsafe_or_malformed_computed_expressions(self) -> None:
        bad_exprs = (
            ("", ("P8",)),
            ("x", ("P8",)),
            ("unknown_var + P8", ("P8",)),
            ("__import__('os').system('id')", ("P8",)),
            ("__lr_0_ + [P7:bar]", ("P7",)),
            ("[P7:]", ("P7",)),
            ("[P7:bar", ("P7",)),
            ("P8 + [123]", ("P8",)),
            ("abs(x=P8)", ("P8",)),
            ("P8 ** 5000", ("P8",)),
        )
        for expr, deps in bad_exprs:
            if expr == "P8 ** 5000":
                compiled = compile_computed_expr(expr, deps)
                with self.assertRaises(ValueError):
                    compiled.evaluate((2.0,))
            else:
                with self.assertRaises(ValueError, msg=f"expected ValueError for {expr!r}"):
                    compile_computed_expr(expr, deps)


class SsmComputedDependsTests(unittest.TestCase):
    def test_catalog_exposes_only_computed_params_with_supported_dependencies(self) -> None:
        defn = RomRaiderLoggerXmlProvider().load_bytes(COMPUTED_LOGGER_XML)

        # Uninitialized session (capability_bytes=None): capability-gated deps are unavailable,
        # so computed params depending on them stay excluded.
        conn_uninit = _IsoTpLoopbackEcuConnection(_make_ssm_can_handler({}))
        with SsmProtocol().create_session(
            conn_uninit, logger_def=defn, transport_mode="can"
        ) as ssm_uninit:
            self.assertEqual(ssm_uninit.available_parameters(), ())

        # Partial capability bitmap: only P7 (bit7), P8 (bit6), P12 (bit4), P24 (bit2) supported.
        # P200 (P8+P12) and P202 (P7+P24) are exposed; P201 (needs P21) & P203 (needs P9,P58) not.
        partial_cap = 0b1101_0100
        conn_part = _IsoTpLoopbackEcuConnection(_make_ssm_can_handler({}, cap_byte8=partial_cap))
        with SsmProtocol().create_session(
            conn_part, logger_def=defn, transport_mode="can"
        ) as ssm_part:
            params = ssm_part.discover_parameters()
            keys = {p.key for p in params}
            self.assertEqual(
                keys,
                {"ssm:P7", "ssm:P8", "ssm:P12", "ssm:P24", "ssm:P200", "ssm:P202"},
            )
            self.assertNotIn("ssm:P201", keys)
            self.assertNotIn("ssm:P203", keys)
            # default_poll_keys includes P200 alongside P7/P8/P12 (0 extra wire bytes for P200).
            self.assertIn("ssm:P200", ssm_part.default_poll_keys())

        # Explicit include_computed=False continues to exclude computed parameters.
        init_bytes = bytes(8) + bytes([0xFF])
        no_comp_keys = {
            p.key
            for p in defn.parameters_for_ecu(capability_bytes=init_bytes, include_computed=False)
        }
        self.assertNotIn("ssm:P200", no_comp_keys)
        self.assertIn("ssm:P8", no_comp_keys)

    def test_auto_subscribes_base_addresses_and_evaluates_p200_p201_p202_p203(self) -> None:
        defn = RomRaiderLoggerXmlProvider().load_bytes(COMPUTED_LOGGER_XML)
        # P7=200 kPa (2.00 bar), P8=3000 rpm (raw 12000=0x2EE0), P9=100 km/h,
        # P12=60.0 g/s (raw 6000=0x1770), P21=50 -> 12.8 ms, P24=101 kPa (1.01 bar),
        # P58=128 -> Lambda=1.0, AFR=14.7.
        ram_map = {
            0x00000D: 200,
            0x00000E: 0x2E,
            0x00000F: 0xE0,
            0x000010: 100,
            0x000013: 0x17,
            0x000014: 0x70,
            0x000020: 50,
            0x000023: 101,
            0x000046: 128,
        }
        a8_calls: list[list[int]] = []
        conn = _IsoTpLoopbackEcuConnection(_make_ssm_can_handler(ram_map, a8_calls=a8_calls))
        with SsmProtocol().create_session(conn, logger_def=defn, transport_mode="can") as ssm:
            ssm.discover_parameters()

            # 1. Auto-subscription: selecting ONLY ssm:P200 polls P8 & P12 addresses automatically
            #    without leaking unselected base parameters into sample.values.
            ssm.select_parameters(["ssm:P200"])
            sample_p200 = ssm.poll_once()
            self.assertEqual(len(a8_calls), 1)
            self.assertEqual(set(a8_calls[0]), {0x00000E, 0x00000F, 0x000013, 0x000014})
            self.assertEqual(set(sample_p200.values), {"ssm:P200"})
            self.assertAlmostEqual(sample_p200.values["ssm:P200"], 1.20, places=4)
            self.assertAlmostEqual(sample_p200.logparam_values["P200"], 1.20, places=4)

            # 2. All computed params (P200, P201, P202, P203) + P8 deduplicate shared addresses.
            a8_calls.clear()
            ssm.select_parameters(["ssm:P8", "ssm:P200", "ssm:P201", "ssm:P202", "ssm:P203"])
            sample_all = ssm.poll_once()
            self.assertEqual(len(a8_calls), 1)
            # P8's addresses appear exactly once despite being selected AND referenced by P200/P201.
            self.assertEqual(a8_calls[0].count(0x00000E), 1)
            self.assertEqual(a8_calls[0].count(0x00000F), 1)
            self.assertAlmostEqual(sample_all.values["ssm:P8"], 3000.0, places=2)
            self.assertAlmostEqual(sample_all.values["ssm:P200"], 1.20, places=4)
            # P201 = (3000 * 12.8) / 1200 = 32.0%
            self.assertAlmostEqual(sample_all.values["ssm:P201"], 32.0, places=4)
            # P202 (metric) = 2.00 - 1.01 = 0.99 bar(g)
            self.assertAlmostEqual(sample_all.values["ssm:P202"], 0.99, places=4)
            # P203 = (3600 / 100) * ((60.0 / 14.7) / 761) * 100 = 19.3086 l/100km
            expected_p203 = (3600.0 / 100.0) * ((60.0 / 14.7) / 761.0) * 100.0
            self.assertAlmostEqual(sample_all.values["ssm:P203"], expected_p203, places=4)

        # 3. Imperial unit_system: P202 evaluates [P7:psi]-[P24:psi], P203 selects mpg (US)
        #    and evaluates ([P9:mph]/3600)/((P12/[P58:AFR])/2880), while bare P12 in P200/P203
        #    still evaluates in P12's primary g/s conversion.
        conn_imp = _IsoTpLoopbackEcuConnection(_make_ssm_can_handler(ram_map))
        with SsmProtocol().create_session(
            conn_imp, logger_def=defn, transport_mode="can", unit_system="imperial"
        ) as ssm_imp:
            imp_params = {p.key: p for p in ssm_imp.discover_parameters()}
            self.assertEqual(imp_params["ssm:P202"].unit, "psi(g)")
            self.assertEqual(imp_params["ssm:P203"].unit, "mpg (US)")
            ssm_imp.select_parameters(["ssm:P12", "ssm:P200", "ssm:P202", "ssm:P203"])
            sample_imp = ssm_imp.poll_once()
            self.assertAlmostEqual(sample_imp.values["ssm:P12"], 60.0 * 0.132277357, places=3)
            self.assertAlmostEqual(sample_imp.values["ssm:P200"], 1.20, places=4)
            expected_psi = (200.0 - 101.0) * 37.0 / 255.0
            self.assertAlmostEqual(sample_imp.values["ssm:P202"], expected_psi, places=4)
            expected_mpg = ((100.0 * 0.621371192) / 3600.0) / ((60.0 / 14.7) / 2880.0)
            self.assertAlmostEqual(sample_imp.values["ssm:P203"], expected_mpg, places=4)

    def test_zero_rpm_and_zero_speed_div_by_zero_safety(self) -> None:
        defn = RomRaiderLoggerXmlProvider().load_bytes(COMPUTED_LOGGER_XML)
        # Engine stopped (P8=0 RPM), vehicle stopped (P9=0 km/h), MAF non-zero.
        ram_map = {
            0x00000D: 101,
            0x00000E: 0x00,
            0x00000F: 0x00,
            0x000010: 0,
            0x000013: 0x00,
            0x000014: 0x64,  # 1.00 g/s
            0x000020: 10,
            0x000023: 101,
            0x000046: 128,
        }
        conn = _IsoTpLoopbackEcuConnection(_make_ssm_can_handler(ram_map))
        with SsmProtocol().create_session(conn, logger_def=defn, transport_mode="can") as ssm:
            ssm.discover_parameters()
            ssm.select_parameters(
                ["ssm:P8", "ssm:P12", "ssm:P200", "ssm:P201", "ssm:P202", "ssm:P203"]
            )
            sample_zero = ssm.poll_once()
            # P200 (div by P8=0) and P203 (div by P9=0) omitted without raising.
            self.assertNotIn("ssm:P200", sample_zero.values)
            self.assertNotIn("P200", sample_zero.logparam_values)
            self.assertNotIn("ssm:P203", sample_zero.values)
            # Other parameters in the same poll cycle remain intact.
            self.assertAlmostEqual(sample_zero.values["ssm:P8"], 0.0, places=4)
            self.assertAlmostEqual(sample_zero.values["ssm:P12"], 1.0, places=4)
            self.assertAlmostEqual(sample_zero.values["ssm:P201"], 0.0, places=4)
            self.assertAlmostEqual(sample_zero.values["ssm:P202"], 0.0, places=4)

            # Once RPM > 0 (800 RPM = raw 3200 = 0x0C80), P200 immediately resumes.
            ram_map[0x00000E] = 0x0C
            ram_map[0x00000F] = 0x80
            ram_map[0x000013] = 0x01
            ram_map[0x000014] = 0x90  # 4.00 g/s
            sample_idle = ssm.poll_once()
            self.assertAlmostEqual(sample_idle.values["ssm:P200"], 0.30, places=4)

    def test_chained_depends_unit_fallback_relative_pressure_and_cycle_rejection(self) -> None:
        custom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <logger><protocols><protocol id="SSM"><parameters>
          <parameter id="P7" name="MAP" target="1">
            <address>0x00000D</address>
            <conversions><conversion units="kPa" expr="x" format="0" /></conversions>
          </parameter>
          <parameter id="P24" name="Baro" target="1">
            <address>0x000023</address>
            <conversions><conversion units="kPa" expr="x" format="0" /></conversions>
          </parameter>
          <parameter id="P25" name="Manifold Relative Pressure" target="1">
            <address>0x000024</address>
            <conversions><conversion units="bar" expr="(x-128)/100" format="0.00" /></conversions>
          </parameter>
          <parameter id="P202" name="Boost Fallback Unit" target="1">
            <depends><ref parameter="P7"/><ref parameter="P24"/></depends>
            <conversions>
              <conversion units="bar(g)" expr="[P7:bar]-[P24:bar]" format="0.00" />
            </conversions>
          </parameter>
          <parameter id="P210" name="Chained Boost Double" target="1">
            <depends><ref parameter="P202"/></depends>
            <conversions><conversion units="bar(g)" expr="P202*2" format="0.00" /></conversions>
          </parameter>
          <parameter id="P211" name="Rel Pressure Ref" target="1">
            <depends><ref parameter="P25"/></depends>
            <conversions>
              <conversion units="bar(g)" expr="[P25:bar]*10" format="0.00" />
            </conversions>
          </parameter>
          <parameter id="P212" name="Bad Unit Ref" target="1">
            <depends><ref parameter="P7"/></depends>
            <conversions><conversion units="rpm" expr="[P7:rpm]" format="0" /></conversions>
          </parameter>
          <parameter id="P220" name="Cycle A" target="1">
            <depends><ref parameter="P221"/></depends>
            <conversions><conversion units="raw" expr="P221+1" format="0" /></conversions>
          </parameter>
          <parameter id="P221" name="Cycle B" target="1">
            <depends><ref parameter="P220"/></depends>
            <conversions><conversion units="raw" expr="P220+1" format="0" /></conversions>
          </parameter>
        </parameters></protocol></protocols></logger>"""
        defn = parse_logger_xml_bytes(custom_xml)
        ram_map = {0x00000D: 180, 0x000023: 100, 0x000024: 178}  # P25 = +0.50 bar(g)
        conn = _IsoTpLoopbackEcuConnection(_make_ssm_can_handler(ram_map))
        with SsmProtocol().create_session(conn, logger_def=defn, transport_mode="can") as ssm:
            keys = {p.key for p in ssm.discover_parameters()}
            self.assertIn("ssm:P202", keys)
            self.assertIn("ssm:P210", keys)
            self.assertIn("ssm:P211", keys)
            self.assertNotIn("ssm:P212", keys)  # incompatible unit conversion excluded
            self.assertNotIn("ssm:P220", keys)  # cycle excluded
            self.assertNotIn("ssm:P221", keys)  # cycle excluded

            ssm.select_parameters(["ssm:P210", "ssm:P211"])
            sample = ssm.poll_once()
            # P202 = (180 kPa -> 1.80 bar) - (100 kPa -> 1.00 bar) = 0.80 -> P210 = 1.60
            self.assertAlmostEqual(sample.values["ssm:P210"], 1.60, places=4)
            # P25 = +0.50 bar(g) without spurious +1 atm shift -> P211 = 5.00
            self.assertAlmostEqual(sample.values["ssm:P211"], 5.00, places=4)

    def test_end_to_end_live_ssm_can_tracks_e32_rom_map_via_p200_fallback(self) -> None:
        defn = RomRaiderLoggerXmlProvider().load_bytes(COMPUTED_LOGGER_XML)
        # ECU without E32 RAM reads: RPM=3000 (row 2), MAF=75.0 g/s -> P200=1.50 g/rev (col 2).
        ram_map = {
            0x00000E: 0x2E,
            0x00000F: 0xE0,  # 12000 / 4 = 3000 RPM
            0x000013: 0x1D,
            0x000014: 0x4C,  # 7500 / 100 = 75.0 g/s -> P200 = (75*60)/3000 = 1.50 g/rev
        }
        host = create_plugin_host(
            include_entry_points=False,
            plugin_dirs=(),
            enabled_ids=("subaru",),
        )
        host.transports.register(
            _SimIsoTpProvider(_make_ssm_can_handler(ram_map, cap_byte8=0b0101_0000))
        )
        rom_session = _make_e32_rom_session()
        tracker = RomLiveTracker(rom_session)
        tracker.watch_table("base_timing_3d")

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "settings.json", plugin_host=host)
            try:
                ctrl.load_logger_xml(defn)
                assert ctrl.catalog is not None
                self.assertEqual(ctrl.catalog.resolve_logparam("P200"), "ssm:P200")
                self.assertIsNone(ctrl.catalog.resolve_logparam("E32"))

                tracker.attach_controller(ctrl)
                self.assertTrue(
                    ctrl.start_protocol_target(
                        SUBARU_SSM_ECU_TARGET,
                        channel="sim0",
                        provider_id="sim-isotp-111",
                        interface="can",
                        poll_interval_s=0.01,
                    )
                )
                deadline = time.monotonic() + 3.0
                state = tracker.state_for("base_timing_3d")
                while time.monotonic() < deadline and state.active_c is None:
                    ctrl.pump_step(PumpBudget(max_ns=0))
                    time.sleep(0.01)

                self.assertEqual(state.active_r, 2)
                self.assertEqual(state.active_c, 2)
                self.assertAlmostEqual(state.x_val or 0.0, 1.50, places=2)
                self.assertAlmostEqual(state.y_val or 0.0, 3000.0, places=1)
                self.assertIsNotNone(state.interpolated_output)
                self.assertGreater(state.max_hits(), 0)
            finally:
                tracker.detach_controller()
                ctrl.close(timeout=2.0)

    def test_relative_pressure_fallback_conversions_avoid_atm_offset(self) -> None:
        # P25 defines only kPa (normalized to kPa(g)); P202 requests [P25:bar] (fallback
        # kPa(g) -> bar(g)) and P999 chains [P202:psi] (fallback bar(g) -> psi(g)).
        # Neither fallback may add +1 atm; explicit absolute [P25:bar(abs)] still converts to abs.
        rel_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <logger><protocols><protocol id="SSM"><parameters>
          <parameter id="P25" name="Manifold Relative Pressure" target="1">
            <address>0x000024</address>
            <conversions>
              <conversion units="kPa" expr="x-128" format="0" />
            </conversions>
          </parameter>
          <parameter id="P202" name="Manifold Relative Pressure (Corrected)" target="1">
            <depends><ref parameter="P25" /></depends>
            <conversions>
              <conversion units="bar(g)" expr="[P25:bar]" format="0.000" />
            </conversions>
          </parameter>
          <parameter id="P999" name="Chained Boost PSI" target="1">
            <depends><ref parameter="P202" /></depends>
            <conversions>
              <conversion units="psi(g)" expr="[P202:psi]" format="0.00" />
            </conversions>
          </parameter>
          <parameter id="P998" name="Explicit Absolute Bar" target="1">
            <depends><ref parameter="P25" /></depends>
            <conversions>
              <conversion units="bar" expr="[P25:bar(abs)]" format="0.000" />
            </conversions>
          </parameter>
        </parameters></protocol></protocols></logger>"""
        defn = parse_logger_xml_bytes(rel_xml)
        ram_map = {0x000024: 128}  # 0.0 kPa(g)
        conn = _IsoTpLoopbackEcuConnection(_make_ssm_can_handler(ram_map))
        with SsmProtocol().create_session(conn, logger_def=defn, transport_mode="can") as ssm:
            ssm.discover_parameters()
            ssm.select_parameters(["ssm:P202", "ssm:P999", "ssm:P998"])
            sample_zero = ssm.poll_once()
            self.assertAlmostEqual(sample_zero.values["ssm:P202"], 0.0, places=5)
            self.assertAlmostEqual(sample_zero.values["ssm:P999"], 0.0, places=4)
            self.assertAlmostEqual(sample_zero.values["ssm:P998"], 1.01325, places=4)

            ram_map[0x000024] = 228  # +100.0 kPa(g) == +1.0 bar(g) == +14.5038 psi(g)
            sample_boost = ssm.poll_once()
            self.assertAlmostEqual(sample_boost.values["ssm:P202"], 1.0, places=5)
            self.assertAlmostEqual(sample_boost.values["ssm:P999"], 14.50377, places=3)
            self.assertAlmostEqual(sample_boost.values["ssm:P998"], 2.01325, places=4)

    def test_mcp_correlate_shares_e32_to_p200_fallback_and_prefers_e32(self) -> None:
        defn = RomRaiderLoggerXmlProvider().load_bytes(COMPUTED_LOGGER_XML)
        rom_session = _make_e32_rom_session()

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ctrl = DashboardController(settings_path=td_path / "settings.json")
            tracker = RomLiveTracker(rom_session)
            try:
                ctrl.load_logger_xml(defn)
                tracker.attach_controller(ctrl)
                tracker.watch_table("base_timing_3d")

                t0 = ctrl.clock.monotonic()
                for idx in range(10):
                    ts = t0 + idx * 0.05
                    ctrl.ingest_protocol_sample(
                        ProtocolSample(
                            protocol_id="ssm",
                            timestamp=ts,
                            values={"ssm:P8": 3000.0, "ssm:P200": 1.50, "ssm:P12": 75.0},
                            logparam_values={"P8": 3000.0, "P200": 1.50, "P12": 75.0},
                        ),
                        now=ts,
                    )

                bridge = HeadlessWorkbenchBridge(
                    ctrl,
                    rom_session=rom_session,
                    rom_tracker=tracker,
                    artifacts_dir=td_path / "artifacts",
                )
                server = DashboardMcpServer(
                    bridge,
                    auth=AuthStore(config_dir=td_path / "cfg"),
                    port=0,
                    write_runtime_file=False,
                    auto_register_repo_proxies=False,
                )
                resp = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "correlate_replay_with_rom_table",
                            "arguments": {
                                "table_id": "base_timing_3d",
                                "target_channels": ["P12"],
                            },
                        },
                    }
                )
                assert isinstance(resp, dict)
                result = cast("dict[str, Any]", resp["result"])
                self.assertFalse(result.get("isError"), result)
                payload = json.loads(result["content"][0]["text"])
                self.assertEqual(payload["samples_matched"], 10)
                self.assertEqual(payload["hit_cells_count"], 1)
                self.assertEqual(payload["hits"][2][2], 10)
                self.assertIn(payload["axes"]["x_channel"], ("P200", "ssm:P200"))

                # When E32 samples are present, correlation prefers E32 over P200.
                t1 = t0 + 1.0
                ctrl.ingest_protocol_sample(
                    ProtocolSample(
                        protocol_id="ssm",
                        timestamp=t1,
                        values={"ssm:P8": 2000.0, "ssm:P200": 2.00, "ssm:E32": 0.50},
                        logparam_values={"P8": 2000.0, "P200": 2.00, "E32": 0.50},
                    ),
                    now=t1,
                )
                resp_e32 = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "correlate_replay_with_rom_table",
                            "arguments": {
                                "table_id": "base_timing_3d",
                                "target_channels": ["P12"],
                            },
                        },
                    }
                )
                assert isinstance(resp_e32, dict)
                result_e32 = cast("dict[str, Any]", resp_e32["result"])
                self.assertFalse(result_e32.get("isError"), result_e32)
                payload_e32 = json.loads(result_e32["content"][0]["text"])
                self.assertEqual(payload_e32["axes"]["x_channel"], "E32")
                self.assertEqual(payload_e32["samples_matched"], 1)
                self.assertEqual(payload_e32["hits"][1][0], 1)
            finally:
                tracker.detach_controller()
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
