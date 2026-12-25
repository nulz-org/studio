"""Tests for universal declarative telemetry engine (Layers 0-2, nulz.telemetry)."""

from __future__ import annotations

import unittest
from typing import Any

from nulz_studio_sdk import (
    TELEMETRY_DEF_SCHEMA,
    BitmaskCodec,
    ChannelDef,
    DynamicBinding,
    DynamicSignalCatalog,
    DynamicSignalDef,
    DynamicWatchCapabilities,
    DynamicWatchPlan,
    DynamicWatchStatus,
    EnumCodec,
    ExprCodec,
    LinearCodec,
    Lut1DCodec,
    PackedCodec,
    PluginManifest,
    TelemetryDefError,
    TelemetryFrameDecoder,
    codec_from_dict,
    codec_to_dict,
    compute_wire_crc16,
    decode_watch_group_payload,
    extract_bits,
    load_dynamic_catalog,
    load_telemetry_def,
    pack_dynamic_groups,
    resolve_variant,
)

from nulz.channels import ChannelCatalog
from nulz.plugins.dbc_can.parser import parse_dbc_text
from nulz.plugins.host import PluginHost
from nulz.telemetry import channel_def_to_spec


class BitExtractionAndCodecTest(unittest.TestCase):
    def test_extract_bits_byte_aligned_msb0_lsb0_and_dbc_motorola(self):
        # 0x180 style frame: rpm_raw=5600 (700 RPM), 12-bit a/b, 10-bit app=0x200.
        # bytes 0..1: 0x15E0 (5600)
        # bytes 2..4: a=0x123, b=0x456 -> 0x12, 0x34, 0x56
        # bytes 5..6: app=0x200 (512 -> 64.0%) -> 0x80, 0x00
        payload = bytes([0x15, 0xE0, 0x12, 0x34, 0x56, 0x80, 0x00, 0x00])
        self.assertEqual(extract_bits(payload, offset=0, width=2, byte_order="big"), 5600)
        self.assertEqual(
            extract_bits(
                payload, bit_offset=16, bit_length=12, byte_order="big", bit_numbering="msb0"
            ),
            0x123,
        )
        self.assertEqual(
            extract_bits(
                payload, bit_offset=28, bit_length=12, byte_order="big", bit_numbering="msb0"
            ),
            0x456,
        )
        self.assertEqual(
            extract_bits(
                payload, bit_offset=40, bit_length=10, byte_order="big", bit_numbering="msb0"
            ),
            0x200,
        )
        # Signed little-endian s16 (0x002 steering angle = -125 -> -12.5 deg)
        s16 = (-125).to_bytes(2, "little", signed=True)
        self.assertEqual(
            extract_bits(s16, offset=0, width=2, byte_order="little", signed=True), -125
        )
        self.assertEqual(
            extract_bits(
                s16,
                bit_offset=0,
                bit_length=16,
                byte_order="little",
                bit_numbering="lsb0",
                signed=True,
            ),
            -125,
        )
        # Out of bounds returns None
        self.assertIsNone(extract_bits(payload[:4], offset=4, width=2))
        self.assertIsNone(
            extract_bits(payload[:4], bit_offset=32, bit_length=8, bit_numbering="msb0")
        )

    def test_all_value_codecs_and_roundtrip_serialization(self):
        lin = LinearCodec(
            factor=0.125, offset=0.0, invalid_raw=frozenset({0xFFFF}), valid_range=(0, 65534)
        )
        lin_val = lin.decode(5600)
        assert isinstance(lin_val, float)
        self.assertAlmostEqual(lin_val, 700.0)
        self.assertIsNone(lin.decode(0xFFFF))
        self.assertEqual(codec_from_dict(codec_to_dict(lin)), lin)

        expr = ExprCodec(expr="110 - raw", invalid_raw=frozenset({255}))
        expr_val = expr.decode(95)
        assert isinstance(expr_val, float)
        self.assertAlmostEqual(expr_val, 15.0)
        self.assertIsNone(expr.decode(255))
        with self.assertRaises(ValueError):
            ExprCodec(expr="__import__('os').system('echo')")

        lut = Lut1DCodec(points=((0.0, -40.0), (100.0, 20.0), (200.0, 120.0)), clamp=True)
        lut_50 = lut.decode(50)
        lut_150 = lut.decode(150)
        lut_250 = lut.decode(250)
        assert (
            isinstance(lut_50, float) and isinstance(lut_150, float) and isinstance(lut_250, float)
        )
        self.assertAlmostEqual(lut_50, -10.0)
        self.assertAlmostEqual(lut_150, 70.0)
        self.assertAlmostEqual(lut_250, 120.0)
        self.assertEqual(codec_from_dict(codec_to_dict(lut)), lut)

        # Enum accepts both mapping and list-of-dicts JSON format
        enum_from_list = codec_from_dict(
            {
                "kind": "enum",
                "values": [{"value": 0, "name": "IDLE"}, {"value": 1, "name": "ACTIVE"}],
                "default": "0x{raw:02X}",
            }
        )
        self.assertIsInstance(enum_from_list, EnumCodec)
        self.assertEqual(enum_from_list.decode(1), "ACTIVE")
        self.assertEqual(enum_from_list.decode(0x2A), "0x2A")

        mask = BitmaskCodec(
            bits=((0, "CYL1"), (1, "CYL2"), (2, "CYL3")),
            zero_label="none",
            all_mask=0x07,
            all_label="all",
        )
        self.assertEqual(mask.decode(0), "none")
        self.assertEqual(mask.decode(0x05), "CYL1 | CYL3")
        self.assertEqual(mask.decode(0x07), "all")

        packed = PackedCodec(
            low=0,
            high=5,
            field_codec=LinearCodec(factor=1.0, offset=0.0),
            bits=((6, "ROLLING"), (7, "READY")),
        )
        self.assertEqual(packed.decode(0xC0 | 20), "20 | ROLLING | READY")
        self.assertEqual(packed.decode(15), "15")


class TelemetryDefMultiPlatformTest(unittest.TestCase):
    def _sample_oem_doc(self) -> dict[str, Any]:
        return {
            "schema": TELEMETRY_DEF_SCHEMA,
            "id": "oem.can_stream.v3_test",
            "display_name": "OEM High-Rate CAN Stream v3 + Stock Bus",
            "transport": "can",
            "byte_order": "big",
            "base_can_id": "0x6F0",
            "wire_identity": {
                "algorithm": "crc16_ccitt_false",
                "protocol_version": 3,
                "frame_group": "ecu_stream",
            },
            "control": {
                "can_id_offset": "0x0F",
                "commands": {"start": "0100000000004BB0", "stop": "0200000000008550"},
            },
            "frames": [
                {
                    "id": "ecu_0",
                    "group": "ecu_stream",
                    "can_id_offset": 0,
                    "dlc_exact": 8,
                    "rate_div": 1,
                    "phase": 0,
                    "signals": [
                        {
                            "key": "stft_b1",
                            "offset": 0,
                            "width": 2,
                            "signed": False,
                            "codec": {"kind": "linear", "factor": 0.00390625, "offset": -100.0},
                            "channel": {
                                "label": "STFT B1",
                                "group": "Fuel trims",
                                "unit": "%",
                                "semantics": ["stft_b1"],
                            },
                        },
                        {
                            "key": "ltft_b1",
                            "offset": 2,
                            "width": 2,
                            "signed": False,
                            "codec": {"kind": "linear", "factor": 0.00390625, "offset": -100.0},
                            "channel": {
                                "label": "LTFT B1",
                                "group": "Fuel trims",
                                "unit": "%",
                                "semantics": ["ltft_b1"],
                            },
                        },
                        {
                            "key": "af_state_factor",
                            "offset": 4,
                            "width": 2,
                            "signed": False,
                            "codec": {"kind": "linear", "factor": 0.0078125, "offset": 0.0},
                            "channel": {
                                "label": "AF state factor",
                                "group": "Air and fuel",
                                "unit": "",
                            },
                        },
                        {
                            "key": "measured_afr_b1",
                            "offset": 6,
                            "width": 2,
                            "signed": False,
                            "codec": {"kind": "linear", "factor": 0.01, "offset": 0.0},
                            "channel": {
                                "label": "Measured AFR B1",
                                "group": "Air and fuel",
                                "unit": "AFR",
                                "semantics": ["afr_b1"],
                            },
                        },
                    ],
                },
                {
                    "id": "ecu_8",
                    "group": "ecu_stream",
                    "can_id_offset": 8,
                    "dlc_exact": 8,
                    "rate_div": 8,
                    "phase": 7,
                    "signals": [
                        {
                            "key": "protocol_version",
                            "offset": 0,
                            "width": 1,
                            "signed": False,
                            "channel": {"label": "Protocol version"},
                        },
                        {
                            "key": "schema_crc16",
                            "offset": 2,
                            "width": 2,
                            "signed": False,
                            "channel": {"label": "Schema CRC16"},
                        },
                    ],
                },
                {
                    "id": "stock_180",
                    "group": "stock_bus",
                    "can_id": "0x180",
                    "dlc_min": 5,
                    "signals": [
                        {
                            "key": "rpm",
                            "offset": 0,
                            "width": 2,
                            "signed": False,
                            "codec": {
                                "kind": "linear",
                                "factor": 0.125,
                                "offset": 0.0,
                                "invalid_raw": [65535],
                            },
                            "channel": {
                                "label": "Engine speed",
                                "group": "Engine",
                                "unit": "RPM",
                                "digits": 0,
                                "semantics": ["engine_speed"],
                            },
                        },
                        {
                            "key": "can_actual_torque",
                            "bit_offset": 16,
                            "bit_length": 12,
                            "byte_order": "big",
                            "bit_numbering": "msb0",
                            "signed": False,
                            "codec": {
                                "kind": "linear",
                                "factor": 1.0,
                                "offset": 0.0,
                                "invalid_raw": [4095],
                            },
                            "channel": {"label": "CAN actual torque", "group": "Torque"},
                        },
                        {
                            "key": "app_180_pct",
                            "dlc_min": 7,
                            "bit_offset": 40,
                            "bit_length": 10,
                            "byte_order": "big",
                            "bit_numbering": "msb0",
                            "signed": False,
                            "codec": {"kind": "linear", "factor": 0.125, "offset": 0.0},
                            "channel": {"label": "APP 0x180", "group": "Throttle", "unit": "%"},
                        },
                    ],
                },
                {
                    "id": "stock_280",
                    "group": "stock_bus",
                    "can_id": "0x280",
                    "dlc_min": 6,
                    "signals": [
                        {
                            "key": "vehicle_speed_kmh",
                            "offset": 4,
                            "width": 2,
                            "signed": False,
                            "codec": {
                                "kind": "linear",
                                "factor": 0.01,
                                "offset": 0.0,
                                "invalid_raw": [65535],
                            },
                            "channel": {
                                "label": "Vehicle speed",
                                "group": "Vehicle",
                                "unit": "km/h",
                                "semantics": ["vehicle_speed"],
                            },
                        }
                    ],
                },
                {
                    "id": "stock_421",
                    "group": "stock_bus",
                    "can_id": "0x421",
                    "dlc_min": 1,
                    "signals": [
                        {
                            "key": "gear",
                            "offset": 0,
                            "width": 1,
                            "signed": False,
                            "codec": {
                                "kind": "enum",
                                "values": {"8": "P", "32": "D", "128": "M1"},
                                "default": "TRANSITION",
                            },
                            "channel": {
                                "label": "Selector",
                                "group": "Transmission",
                                "kind": "enum",
                            },
                        }
                    ],
                },
            ],
            "variants": [
                {
                    "id": "seven_speed_at",
                    "match": {"ecu_family": ["family_b", "family_c"], "transmission": ["7AT"]},
                    "overrides": {
                        "signals": {
                            "gear": {
                                "codec": {
                                    "kind": "enum",
                                    "values": {"8": "P", "32": "D", "168": "M6", "176": "M7"},
                                    "default": "TRANSITION",
                                }
                            }
                        }
                    },
                }
            ],
            "derived": [
                {
                    "key": "total_fuel_trim_b1_pct",
                    "formula": "stft_b1 + ltft_b1",
                    "channel": {
                        "label": "Total fuel trim B1",
                        "group": "Fuel trims",
                        "unit": "%",
                        "semantics": ["total_fuel_trim_b1"],
                    },
                },
                {
                    "key": "target_afr",
                    "formula": "if(af_state_factor > 0.1, 14.7 / af_state_factor, null)",
                    "channel": {
                        "label": "Target AFR",
                        "group": "Air and fuel",
                        "unit": "AFR",
                        "semantics": ["target_afr"],
                    },
                },
                {
                    "key": "lambda_error_b1_pct",
                    "formula": (
                        "if(target_afr > 1.0, "
                        "(measured_afr_b1 - target_afr) / target_afr * 100.0, null)"
                    ),
                    "channel": {"label": "Lambda error B1", "group": "Air and fuel", "unit": "%"},
                },
                {
                    "key": "longitudinal_g",
                    "formula": "ema(deriv(vehicle_speed_kmh, 0.25) / 3.6 / 9.80665, 0.2)",
                    "channel": {
                        "label": "Longitudinal G",
                        "group": "Vehicle dynamics",
                        "unit": "g",
                        "semantics": ["longitudinal_g"],
                    },
                },
            ],
        }

    def test_wire_identity_crc_isolated_from_stock_derived_and_variants(self):
        doc = self._sample_oem_doc()
        tdef = load_telemetry_def(doc)
        crc1 = compute_wire_crc16(tdef)

        # Adding derived channels, variants, or modifying stock_bus must not alter wire CRC
        doc2 = self._sample_oem_doc()
        doc2["derived"].append(
            {"key": "rpm_k", "formula": "rpm / 1000.0", "channel": {"label": "kRPM"}}
        )
        doc2["frames"][2]["signals"][0]["channel"]["description"] = "Updated text"
        tdef2 = load_telemetry_def(doc2)
        self.assertEqual(compute_wire_crc16(tdef2), crc1)

        # Locking expected_crc16 validates on load and rejects mismatches
        doc["wire_identity"]["expected_crc16"] = f"0x{crc1:04X}"
        locked = load_telemetry_def(doc)
        self.assertEqual(compute_wire_crc16(locked), crc1)

        doc_bad = self._sample_oem_doc()
        doc_bad["wire_identity"]["expected_crc16"] = f"0x{(crc1 ^ 1):04X}"
        with self.assertRaises(TelemetryDefError):
            load_telemetry_def(doc_bad)

    def test_oem_decoder_wire_stock_derived_stateful_and_variants(self):
        doc = self._sample_oem_doc()
        tdef = load_telemetry_def(doc)
        crc = compute_wire_crc16(tdef)
        doc["wire_identity"]["expected_crc16"] = crc
        locked = load_telemetry_def(doc)

        dec = TelemetryFrameDecoder(locked)
        self.assertEqual(dec.derived_errors, {})

        # Verify wire_identity handshake on 0x6F8
        f8 = bytes([3, 0, (crc >> 8) & 0xFF, crc & 0xFF, 0, 0, 0, 0])
        dec.decode_frame(0x6F8, f8, timestamp=0.05)
        self.assertTrue(dec.schema_verified)
        self.assertEqual(dec.reported_identity, (3, crc))

        # Nominal STFT/LTFT raw = 0x6400 (0.0%), af_state=128 (1.0), afr=14.70.
        f0 = (
            (25600).to_bytes(2, "big")
            + (25600).to_bytes(2, "big")
            + (128).to_bytes(2, "big")
            + (1470).to_bytes(2, "big")
        )
        out = dec.decode_frame(0x6F0, f0, timestamp=0.10)
        self.assertIsNotNone(out)
        assert out is not None
        self.assertAlmostEqual(out["stft_b1"], 0.0, places=6)
        self.assertAlmostEqual(out["ltft_b1"], 0.0, places=6)
        self.assertAlmostEqual(out["total_fuel_trim_b1_pct"], 0.0, places=6)
        self.assertAlmostEqual(out["target_afr"], 14.7, places=4)
        self.assertAlmostEqual(out["lambda_error_b1_pct"], 0.0, places=4)

        # Stock 0x180 with 700 RPM, invalid torque 0x0FFF -> None, APP 64.0%
        f180 = bytes([0x15, 0xE0, 0xFF, 0xF0, 0x00, 0x80, 0x00, 0x00])
        out180 = dec.decode_frame(0x180, f180, timestamp=0.11)
        assert out180 is not None
        self.assertAlmostEqual(out180["rpm"], 700.0)
        self.assertIsNone(out180["can_actual_torque"])
        self.assertAlmostEqual(out180["app_180_pct"], 64.0)

        # Stateful longitudinal_g via deriv() + ema(): +3.6 km/h per 0.1 s = +10 m/s^2 (~1.02 g).
        expected_g = 10.0 / 9.80665
        last_g = None
        for step in range(1, 20):
            t = step * 0.1
            vss_raw = round((step * 3.6) * 100)
            f280 = bytes(4) + vss_raw.to_bytes(2, "big")
            res = dec.decode_frame(0x280, f280, timestamp=t)
            if res is not None and "longitudinal_g" in res:
                last_g = res["longitudinal_g"]
        self.assertIsNotNone(last_g)
        assert isinstance(last_g, float)
        self.assertAlmostEqual(last_g, expected_g, delta=0.05)

        # Variant resolution for 7AT exposes M6/M7
        dec_7at = TelemetryFrameDecoder(
            locked, variant_context={"ecu_family": "family_b", "transmission": "7AT"}
        )
        out_7at = dec_7at.decode_frame(0x421, bytes([168]))
        out_base = dec.decode_frame(0x421, bytes([168]))
        assert out_7at is not None and out_base is not None
        self.assertEqual(out_7at["gear"], "M6")
        self.assertEqual(out_base["gear"], "TRANSITION")

    def test_standalone_dbc_to_telemetry_def_parity_and_mux(self):
        dbc_text = """
BO_ 2147484672 ECU_EXT: 8 ECU
 SG_ MuxSel M : 0|8@1+ (1,0) [0|255] "" Vector__XXX
 SG_ EngineRPM m0 : 8|16@1+ (0.5,0) [0|16000] "RPM" Vector__XXX
 SG_ CoolantTemp m1 : 8|8@1- (1,-40) [-40|215] "degC" Vector__XXX

BO_ 768 CHASSIS_MOT: 8 ABS
 SG_ YawRate : 7|16@0- (0.1,0) [-3276.8|3276.7] "deg/s" Vector__XXX
"""
        db = parse_dbc_text(dbc_text, source_name="standalone_demo.dbc")
        tdef = db.to_telemetry_def()
        dec = TelemetryFrameDecoder(tdef)

        # Extended 29-bit frame (0x400), mux=0 -> EngineRPM = 4000 (raw 8000 = 0x1F40 LE)
        p_mux0 = bytes([0x00, 0x40, 0x1F, 0, 0, 0, 0, 0])
        dbc_vals0, _ = db.decode_frame(0x400, p_mux0, is_extended_id=True)
        dec_vals0 = dec.decode_frame(0x400, p_mux0, is_extended_id=True)
        assert dec_vals0 is not None
        self.assertEqual(dec_vals0, dbc_vals0)
        self.assertAlmostEqual(dec_vals0["dbc:ecu_ext.enginerpm"], 4000.0)
        self.assertNotIn("dbc:ecu_ext.coolanttemp", dec_vals0)

        # Extended 29-bit frame (0x400), mux=1 -> CoolantTemp raw=120 -> 80 degC
        p_mux1 = bytes([0x01, 120, 0, 0, 0, 0, 0, 0])
        dbc_vals1, _ = db.decode_frame(0x400, p_mux1, is_extended_id=True)
        dec_vals1 = dec.decode_frame(0x400, p_mux1, is_extended_id=True)
        assert dec_vals1 is not None
        self.assertEqual(dec_vals1, dbc_vals1)
        self.assertAlmostEqual(dec_vals1["dbc:ecu_ext.coolanttemp"], 80.0)

        # Motorola big-endian signed signal on standard 0x300 (-150 -> -15.0 deg/s)
        p_mot = (-150).to_bytes(2, "big", signed=True) + bytes(6)
        dbc_mot, _ = db.decode_frame(0x300, p_mot)
        dec_mot = dec.decode_frame(0x300, p_mot)
        assert dec_mot is not None
        self.assertEqual(dec_mot, dbc_mot)
        self.assertAlmostEqual(dec_mot["dbc:chassis_mot.yawrate"], -15.0)


class DynamicWatchLayer2Test(unittest.TestCase):
    def test_catalog_packing_decoding_and_plugin_host_registration(self):
        cat = load_dynamic_catalog(
            {
                "catalog_id": "ecu_family_a_watch",
                "ecu_families": ["family_a"],
                "rom_ids": ["ECU_A"],
                "signals": [
                    {
                        "channel": {
                            "key": "lc_phase",
                            "label": "LC Phase",
                            "group": "Launch",
                            "kind": "enum",
                        },
                        "codec": {
                            "kind": "enum",
                            "values": {"0": "IDLE", "1": "ACTIVE", "2": "COOLDOWN"},
                        },
                        "binding": {"kind": "ram", "address": "0xFFFF5D40", "width": 1},
                    },
                    {
                        "channel": {
                            "key": "lc_target_rpm",
                            "label": "LC Target RPM",
                            "group": "Launch",
                            "unit": "RPM",
                        },
                        "codec": {"kind": "linear", "factor": 12.5, "offset": 0.0},
                        "binding": {"kind": "ram", "address": "0xFFFF5D54", "width": 2},
                    },
                    {
                        "channel": {
                            "key": "event_counter",
                            "label": "Event counter",
                            "group": "Launch",
                        },
                        "codec": {"kind": "linear", "factor": 1.0, "offset": 0.0},
                        "binding": {"kind": "ram", "address": "0xFFFF6108", "width": 4},
                    },
                ],
            }
        )
        self.assertTrue(cat.matches_identity({"rom_id": "ECU_A"}))
        self.assertFalse(cat.matches_identity({"rom_id": "ECU_B", "ecu_family": "family_b"}))

        caps = DynamicWatchCapabilities(
            supported_binding_kinds=frozenset({"ram"}),
            max_groups=4,
            max_bytes_per_group=7,
            max_slots_per_group=7,
            allowed_widths=(1, 2, 4),
            allowed_dividers=(1, 2, 4, 8),
            base_rate_hz=97.65625,
            address_alignment_required=True,
            address_range=(0xFF000000, 0xFFFFFFFF),
        )
        plan = pack_dynamic_groups(cat.signals, caps, divider=1, generation=5)
        # 4 + 2 + 1 = 7 bytes -> fits in 1 single 97.66 Hz group
        self.assertEqual(len(plan.groups), 1)
        self.assertEqual(plan.bytes_used, 7)
        assert plan.estimated_rate_hz is not None
        self.assertAlmostEqual(plan.estimated_rate_hz, 97.65625, places=3)

        # Decode packed group payload through ValueCodec (engineering values, not raw ints)
        # Group order is FFD by width: event_counter (4B), lc_target_rpm (2B), lc_phase (1B)
        raw_payload = (42).to_bytes(4, "big") + (320).to_bytes(2, "big") + bytes([1])
        decoded = decode_watch_group_payload(plan.groups[0], raw_payload)
        self.assertEqual(decoded["watch:event_counter"], 42.0)
        lc_rpm = decoded["watch:lc_target_rpm"]
        assert isinstance(lc_rpm, float)
        self.assertAlmostEqual(lc_rpm, 4000.0)
        self.assertEqual(decoded["watch:lc_phase"], "ACTIVE")

        # Unaligned RAM address rejected
        bad_sig = DynamicSignalDef(
            channel=ChannelDef(key="unaligned", label="Bad"),
            codec=LinearCodec(),
            binding=DynamicBinding(kind="ram", address=0xFFFF5D41, width=2),
        )
        with self.assertRaises(ValueError):
            pack_dynamic_groups([bad_sig], caps)

        # PluginHost registration + cleanup
        class _DummyWatchProvider:
            provider_id = "test.watch"
            display_name = "Test Watch"

            def capabilities(self) -> DynamicWatchCapabilities:
                return caps

            def catalog_for(self, ecu_identity=None) -> DynamicSignalCatalog | None:
                return cat if cat.matches_identity(ecu_identity) else None

            def plan(self, signals, *, divider: int = 1) -> DynamicWatchPlan:
                return pack_dynamic_groups(signals, caps, divider=divider)

            def apply(self, connection, plan: DynamicWatchPlan) -> DynamicWatchStatus:
                del connection
                return DynamicWatchStatus(
                    active=True, generation=plan.generation, group_count=len(plan.groups)
                )

            def clear(self, connection) -> DynamicWatchStatus:
                del connection
                return DynamicWatchStatus(active=False)

            def status(self) -> DynamicWatchStatus:
                return DynamicWatchStatus()

        class _DummyPlugin:
            manifest = PluginManifest(plugin_id="test.watch_plugin", name="Watch", version="1.0.0")

            def register_core(self, ctx) -> None:
                ctx.register_dynamic_watch(_DummyWatchProvider())

        host = PluginHost()
        host.register_builtin(_DummyPlugin())
        host.load_core(include_entry_points=False)
        self.assertIsNotNone(host.dynamic_watch.get("test.watch"))
        host.unload_plugin("test.watch_plugin")
        self.assertIsNone(host.dynamic_watch.get("test.watch"))

    def test_dynamic_identity_address_end_and_binding_offset(self):
        # Catalog scoped to specific ROM must NOT match another ROM of the same family
        cat = load_dynamic_catalog(
            {
                "catalog_id": "rom_specific",
                "ecu_families": ["family_a"],
                "rom_ids": ["ECU_A"],
                "signals": [
                    {
                        "channel": {"key": "did_val", "label": "DID Val"},
                        "codec": {"kind": "linear", "factor": 0.5, "offset": 0.0},
                        "binding": {"kind": "did", "address": "0x2201", "offset": 2, "width": 2},
                    }
                ],
            }
        )
        self.assertTrue(cat.matches_identity({"ecu_family": "family_a", "rom_id": "ECU_A"}))
        self.assertFalse(cat.matches_identity({"ecu_family": "family_a", "rom_id": "ECU_B"}))
        self.assertFalse(cat.matches_identity({"ecu_family": "family_a"}))
        self.assertFalse(cat.matches_identity(None))

        # decode_bytes honors binding.offset inside a DID payload
        sig = cat.get("did_val")
        assert sig is not None
        decoded = sig.decode_bytes(bytes([0xAA, 0xBB, 0x00, 0x14]))
        assert isinstance(decoded, (int, float))
        self.assertAlmostEqual(decoded, 10.0)

        # pack_dynamic_groups checks end address (address + width - 1 <= hi)
        caps = DynamicWatchCapabilities(
            supported_binding_kinds=frozenset({"ram"}),
            address_alignment_required=False,
            address_range=(0xFFFF0000, 0xFFFFBFFF),
        )
        edge_ok = DynamicSignalDef(
            channel=ChannelDef(key="edge_ok", label="Edge OK"),
            codec=LinearCodec(),
            binding=DynamicBinding(kind="ram", address=0xFFFFBFFC, width=4),
        )
        edge_over = DynamicSignalDef(
            channel=ChannelDef(key="edge_over", label="Edge Over"),
            codec=LinearCodec(),
            binding=DynamicBinding(kind="ram", address=0xFFFFBFFE, width=4),
        )
        self.assertEqual(len(pack_dynamic_groups([edge_ok], caps).groups), 1)
        with self.assertRaises(ValueError):
            pack_dynamic_groups([edge_over], caps)


class AdversarialRegressionTest(unittest.TestCase):
    def test_timestamp_zero_and_stale_cache_clearing_on_null_and_invalid_raw(self):
        doc = {
            "schema": TELEMETRY_DEF_SCHEMA,
            "id": "regression.stale_and_t0",
            "frames": [
                {
                    "id": "f0",
                    "can_id": "0x100",
                    "signals": [
                        {
                            "key": "af_state",
                            "offset": 0,
                            "width": 2,
                            "codec": {
                                "kind": "linear",
                                "factor": 0.01,
                                "offset": 0.0,
                                "invalid_raw": [65535],
                            },
                            "channel": {"label": "AF State"},
                        },
                        {
                            "key": "afr",
                            "offset": 2,
                            "width": 2,
                            "codec": {"kind": "linear", "factor": 0.01, "offset": 0.0},
                            "channel": {"label": "AFR"},
                        },
                        {
                            "key": "vss",
                            "offset": 4,
                            "width": 2,
                            "codec": {"kind": "linear", "factor": 0.1, "offset": 0.0},
                            "channel": {"label": "VSS"},
                        },
                    ],
                }
            ],
            "derived": [
                {
                    "key": "target_afr",
                    "formula": "if(af_state > 0.1, 14.7 / af_state, null)",
                    "channel": {"label": "Target AFR"},
                },
                {
                    "key": "lambda_err",
                    "formula": (
                        "if(target_afr > 1.0, (afr - target_afr) / target_afr * 100.0, null)"
                    ),
                    "channel": {"label": "Lambda Err"},
                },
                {
                    "key": "dvss",
                    "formula": "deriv(vss, 0.2)",
                    "channel": {"label": "dVSS"},
                },
            ],
        }
        tdef = load_telemetry_def(doc)
        dec = TelemetryFrameDecoder(tdef)

        # Sample at t=0.0 MUST seed deriv() history (not treated as falsy!)
        p0 = (100).to_bytes(2, "big") + (1470).to_bytes(2, "big") + (0).to_bytes(2, "big")
        out0 = dec.decode_frame(0x100, p0, timestamp=0.0)
        assert out0 is not None
        self.assertAlmostEqual(out0["target_afr"], 14.7, places=4)
        self.assertAlmostEqual(out0["lambda_err"], 0.0, places=4)

        # Sample at t=0.1 computes deriv from t=0.0 -> 10.0 km/h / 0.1 s = 100.0
        p1 = (100).to_bytes(2, "big") + (1470).to_bytes(2, "big") + (100).to_bytes(2, "big")
        out1 = dec.decode_frame(0x100, p1, timestamp=0.1)
        assert out1 is not None
        self.assertAlmostEqual(out1["dvss"], 100.0, places=3)

        # Transition af_state -> 0.0 must clear target_afr and downstream lambda_err.
        p2 = (0).to_bytes(2, "big") + (1470).to_bytes(2, "big") + (100).to_bytes(2, "big")
        out2 = dec.decode_frame(0x100, p2, timestamp=0.2)
        assert out2 is not None
        self.assertIn("target_afr", out2)
        self.assertIsNone(out2["target_afr"])
        self.assertIn("lambda_err", out2)
        self.assertIsNone(out2["lambda_err"])

        # Re-establish valid values, then send invalid_raw (0xFFFF) on af_state
        dec.decode_frame(0x100, p1, timestamp=0.3)
        p3 = (0xFFFF).to_bytes(2, "big") + (1470).to_bytes(2, "big") + (100).to_bytes(2, "big")
        out3 = dec.decode_frame(0x100, p3, timestamp=0.4)
        assert out3 is not None
        self.assertIsNone(out3["af_state"])
        self.assertIsNone(out3["target_afr"])
        self.assertIsNone(out3["lambda_err"])

    def test_validation_guards_semantics_priority_and_variant_deep_merge(self):
        # Semantic priority sorting in ChannelCatalog
        ch_stock = channel_def_to_spec(
            ChannelDef(
                key="stock_rpm",
                label="Stock RPM",
                semantics=("engine_speed",),
                semantic_priority=100,
            )
        )
        ch_ecu = channel_def_to_spec(
            ChannelDef(
                key="ecu_rpm", label="ECU RPM", semantics=("engine_speed",), semantic_priority=10
            )
        )
        cat = ChannelCatalog((ch_stock, ch_ecu))
        sem = cat.find_by_semantic("engine_speed")
        assert sem is not None
        self.assertEqual(sem.key, "ecu_rpm")
        self.assertEqual([c.key for c in cat.by_semantic("engine_speed")], ["ecu_rpm", "stock_rpm"])

        # VirtualEngine rejects stateful deriv()/ema(); DerivedEngine allows them.
        from nulz.virtuals import FormulaError, VirtualEngine, VirtualParam, compile_formula

        with self.assertRaises(FormulaError):
            compile_formula("deriv(ecu_rpm, 0.2)", cat)
        ve = VirtualEngine(cat, [VirtualParam(id="vp-1", name="Bad", formula="ema(ecu_rpm, 0.2)")])
        self.assertIsNotNone(ve.error_for("fx:bad"))

        # extract_bits rejects contradictory bit_numbering / byte_order and mixed byte+bit args
        with self.assertRaises(ValueError):
            extract_bits(
                b"\x01\x02", bit_offset=0, bit_length=16, byte_order="little", bit_numbering="msb0"
            )
        with self.assertRaises(ValueError):
            extract_bits(b"\x01\x02", offset=0, width=2, bit_offset=0, bit_length=16)

        # PackedCodec returns None on invalid_raw with no flags and rejects out-of-range bits.
        packed = PackedCodec(
            low=0,
            high=3,
            field_codec=LinearCodec(invalid_raw=frozenset({0xF})),
            bits=((7, "READY"),),
        )
        self.assertIsNone(packed.decode(0x0F))
        self.assertEqual(packed.decode(0x8F), "READY")
        with self.assertRaises(ValueError):
            BitmaskCodec(bits=((-1, "BAD"),))

        # load_telemetry_def rejects broken derived formula eagerly
        bad_derived = {
            "schema": TELEMETRY_DEF_SCHEMA,
            "id": "bad.derived",
            "frames": [
                {
                    "id": "f0",
                    "can_id": "0x100",
                    "signals": [{"key": "a", "offset": 0, "width": 1}],
                }
            ],
            "derived": [{"key": "b", "formula": "a + nonexistent_chan"}],
        }
        with self.assertRaises(TelemetryDefError):
            load_telemetry_def(bad_derived)

        # Multi-variant deep-merge preserves channel attributes across matched rules
        multi_var = load_telemetry_def(
            {
                "schema": TELEMETRY_DEF_SCHEMA,
                "id": "multi.var",
                "frames": [
                    {
                        "id": "f0",
                        "can_id": "0x100",
                        "signals": [
                            {
                                "key": "boost",
                                "offset": 0,
                                "width": 2,
                                "channel": {"label": "Boost", "unit": "kPa", "digits": 1},
                            }
                        ],
                    }
                ],
                "variants": [
                    {
                        "id": "v1",
                        "match": {"region": ["eu"]},
                        "overrides": {"signals": {"boost": {"channel": {"unit": "bar"}}}},
                    },
                    {
                        "id": "v2",
                        "match": {"trim": ["sport"]},
                        "overrides": {"signals": {"boost": {"channel": {"digits": 3}}}},
                    },
                ],
            }
        )
        resolved = resolve_variant(multi_var, {"region": "eu", "trim": "sport"})
        ch = resolved.frames[0].signals[0].channel
        self.assertEqual(ch.unit, "bar")
        self.assertEqual(ch.digits, 3)


if __name__ == "__main__":
    unittest.main()
