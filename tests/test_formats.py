"""Unit tests for core workbench MLVLG v2, PEAK TRC 1.1, and LogFormatProvider layers."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, cast

from nulz import csv_log
from nulz.formats import (
    CandumpLogFormatProvider,
    MlvlgLogFormatProvider,
    PeakTrcLogFormatProvider,
    builtin_log_format_providers,
    mlvlg,
    trc,
)
from nulz.plugins import PluginContext, PluginHost, PluginManifest


class CoreMlvlgFormatTests(unittest.TestCase):
    def test_mlvlg_roundtrip_data_markers_and_prefix_recovery(self) -> None:
        fields = (
            mlvlg.FieldSpec("Time", "s", "Core", mlvlg.MLG_F32, digits=3),
            mlvlg.FieldSpec("RPM", "RPM", "Engine", mlvlg.MLG_U16, digits=0),
            mlvlg.FieldSpec("Load", "%", "Engine", mlvlg.MLG_S16, scale=0.1, digits=1),
        )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sample.mlg"
            with path.open("wb") as stream:
                writer = mlvlg.StreamWriter(stream, fields, start_timestamp=1_700_000_000)
                writer.write((0.0, 900, 250), 0.0)
                writer.write_marker("Pull start", 0.5)
                writer.write((1.0, 4500, 820), 1.0)

            summary = mlvlg.validate_mlg(path)
            self.assertEqual(summary.fields, 3)
            self.assertEqual(summary.data_records, 2)
            self.assertEqual(summary.marker_records, 1)

            prov = MlvlgLogFormatProvider()
            self.assertTrue(prov.matches_path(path))
            self.assertEqual(prov.validate(path), summary)

            # Truncated tail recovers valid prefix cleanly.
            raw = path.read_bytes()
            damaged = Path(td) / "truncated.mlg"
            damaged.write_bytes(raw + b"\x00\x01\x02")
            with self.assertRaises(mlvlg.MlvlgError):
                mlvlg.validate_mlg(damaged)
            prefix = prov.validate_prefix(damaged)
            self.assertEqual(prefix.validation, summary)
            self.assertEqual(prefix.valid_bytes, len(raw))
            self.assertIsNotNone(prefix.tail_error)

    def test_stream_writer_precompiled_packing_matches_reference_and_preserves_fallback(
        self,
    ) -> None:
        import io
        import math

        fields = (
            mlvlg.FieldSpec("U08", "", "T", mlvlg.MLG_U08, digits=0),
            mlvlg.FieldSpec("S08", "", "T", mlvlg.MLG_S08, digits=0),
            mlvlg.FieldSpec("U16", "", "T", mlvlg.MLG_U16, digits=0),
            mlvlg.FieldSpec("S16", "", "T", mlvlg.MLG_S16, digits=0),
            mlvlg.FieldSpec("U32", "", "T", mlvlg.MLG_U32, digits=0),
            mlvlg.FieldSpec("S32", "", "T", mlvlg.MLG_S32, digits=0),
            mlvlg.FieldSpec("S64", "", "T", mlvlg.MLG_S64, digits=0),
            mlvlg.FieldSpec("F32", "", "T", mlvlg.MLG_F32, digits=3),
        )
        row_int = (255, -120, 65000, -30000, 1_776_000_000, -100_000, -(1 << 40), 14.7)
        row_float_int = (
            255.0,
            -120.0,
            65000.0,
            -30000.0,
            1_776_000_000.0,
            -100_000.0,
            42.0,
            math.nan,
        )

        buf = io.BytesIO()
        writer = mlvlg.StreamWriter(buf, fields, start_timestamp=1_776_000_000)
        header_len = buf.tell()
        writer.write(row_int, 0.0)
        # Integral floats on integer fields must fall back cleanly instead of raising struct.error.
        writer.write(row_float_int, 0.05)

        expected = mlvlg.encode_data_block(fields, row_int, 0, 0.0) + mlvlg.encode_data_block(
            fields, row_float_int, 1, 0.05
        )
        self.assertEqual(buf.getvalue()[header_len:], expected)

        # Invalid values must raise MlvlgError (ValueError subclass), never raw struct.error.
        bad_rows = [
            (1.5, 0, 0, 0, 0, 0, 0, 0.0),  # non-integer float in U08
            (-1, 0, 0, 0, 0, 0, 0, 0.0),  # out-of-range U08
            (0, 0, 0, 0, 0, 0, 0, 1e300),  # float32 overflow
            (0, 0, 0),  # wrong length
            (0, 0, 0, 0, 0, 0, 0, "not-a-number"),  # type error
        ]
        for bad in bad_rows:
            with self.subTest(bad=bad), self.assertRaises(mlvlg.MlvlgError) as ctx:
                writer.write(cast("Any", bad), 0.1)
            self.assertIsInstance(ctx.exception, ValueError)


class CorePeakTrcFormatTests(unittest.TestCase):
    def test_trc_format_parse_extended_rtr_error_and_incomplete_tail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "capture.trc"
            content = (
                trc.format_header(1_700_000_000.0, generator="Workbench Test")
                + trc.format_row(
                    1, 0.001, arbitration_id=0x180, data=b"\x01\x02\x03\x04\x05\x06\x07\x08"
                )
                + trc.format_row(
                    2,
                    0.005,
                    arbitration_id=0x18DAF110,
                    data=b"\xaa\xbb",
                    is_extended_id=True,
                    direction="Tx",
                )
                + trc.format_row(
                    3, 0.010, arbitration_id=0x200, data=b"", dlc=4, is_remote_frame=True
                )
                + trc.format_row(
                    4, 0.015, arbitration_id=0x0008, data=b"\x00\x19\x08\x08", is_error_frame=True
                )
            )
            path.write_text(content, encoding="ascii")

            prov = PeakTrcLogFormatProvider()
            self.assertTrue(prov.matches_path(path))
            hdr = prov.read_header(path)
            self.assertEqual(hdr.file_version, "1.1")
            self.assertEqual(hdr.generator, "Workbench Test")
            self.assertAlmostEqual(hdr.unix_start_seconds, 1_700_000_000.0, places=3)

            trace = prov.load_trace(path)
            self.assertEqual(len(trace.frames), 3)
            self.assertEqual(len(trace.status_records), 1)
            self.assertFalse(trace.frames[0].extended)
            self.assertTrue(trace.frames[1].extended)
            self.assertEqual(trace.frames[1].direction, "Tx")
            self.assertTrue(trace.frames[2].remote)
            self.assertEqual(trace.frames[2].dlc, 4)
            self.assertEqual(trace.status_records[0].kind, "Error")

            # Cut last line without trailing newline warns and excludes incomplete tail.
            cut_path = Path(td) / "cut.trc"
            cut_path.write_text(content + "       5) 20.000000 Rx 0180 8 DE AD", encoding="ascii")
            with self.assertWarns(trc.IncompleteTailWarning):
                cut_trace = prov.load_trace(cut_path)
            self.assertEqual(len(cut_trace.frames), 3)
            self.assertIsNotNone(cut_trace.incomplete_tail)


class CoreLogFormatProvidersRegistrationTests(unittest.TestCase):
    def test_builtin_log_formats_register_through_plugin_host_and_default_registry(self) -> None:
        reg = csv_log.default_log_format_registry()
        self.assertIsInstance(reg.get("mlg"), MlvlgLogFormatProvider)
        self.assertIsInstance(reg.get("trc"), PeakTrcLogFormatProvider)
        self.assertIsInstance(reg.get("csv"), csv_log.CsvLogProvider)
        self.assertIsInstance(reg.get("candump"), CandumpLogFormatProvider)
        self.assertEqual(reg.replay_extensions(), (".mlg", ".trc", ".csv", ".tsv", ".log"))

        class _CoreFormatsPlugin:
            manifest = PluginManifest(
                plugin_id="core.formats",
                name="Core Log Formats",
                version="1.0.0",
                builtin=True,
            )

            def register_core(self, ctx: PluginContext) -> None:
                for provider in builtin_log_format_providers():
                    ctx.register_log_format(provider)

        host = PluginHost()
        host.register_builtin(_CoreFormatsPlugin())
        host.load_core(include_entry_points=False)
        self.assertEqual(host.loaded_plugin_ids(), ("core.formats",))
        self.assertIsInstance(host.log_formats.for_path("run.mlg"), MlvlgLogFormatProvider)
        self.assertIsInstance(host.log_formats.for_path("bus.trc"), PeakTrcLogFormatProvider)
        self.assertIsInstance(host.log_formats.for_path("pull.csv"), csv_log.CsvLogProvider)


if __name__ == "__main__":
    unittest.main()
