"""Tests for MLG markers, event detection, sidecars, custom timers, history, and CSV export."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from nulz import (
    acceleration,
    channels,
    controller,
    events,
    excerpt,
    model,
    presets,
    recording,
    replay,
    settings,
)
from nulz.plugins import create_plugin_host
from nulz.plugins.api import EventRule, EventRuleProvider, EventRuleRegistry


class _HighRpmRule(EventRule):
    rule_id = "test.high_rpm"
    kind = "Threshold"

    def __init__(self, threshold: float = 4000.0) -> None:
        self._threshold = threshold
        self._active = False

    def reset(self) -> None:
        self._active = False

    def observe(self, time_s: float, model) -> tuple[events.EventRecord, ...]:
        rpm = model.value("engine_rpm")
        if rpm is None:
            return ()
        over = float(rpm) >= self._threshold
        if over and not self._active:
            self._active = True
            return (
                events.EventRecord(
                    time=time_s,
                    kind="Threshold",
                    label=f"RPM >= {int(self._threshold)}",
                    source="auto",
                ),
            )
        if not over:
            self._active = False
        return ()


class _HighRpmProvider(EventRuleProvider):
    provider_id = "test.high_rpm"
    display_name = "High RPM Rule"
    event_kinds = ("Threshold",)

    def create_rules(self) -> tuple[EventRule, ...]:
        return (_HighRpmRule(),)


class FakeClock:
    def __init__(self, now: float = 100.0, wall: float = 1_776_000_000.0) -> None:
        self._now = now
        self._wall = wall

    def monotonic(self) -> float:
        return self._now

    def wall_time(self) -> float:
        return self._wall

    def strftime(self, fmt: str) -> str:
        return "2026-12-01_00-00-00"

    def advance(self, seconds: float) -> float:
        self._now += seconds
        self._wall += seconds
        return self._now


class EventsAndSidecarTest(unittest.TestCase):
    def test_sidecar_round_trip_and_merge_dedup_with_renames(self):
        with tempfile.TemporaryDirectory() as directory:
            rec_path = Path(directory) / "drive.trc"
            mlg_m = events.EventRecord(
                1.25, "Manual", "Marker 1", source="mlg", original_label="Marker 1"
            )
            side_dup = events.EventRecord(
                1.255, "Manual", "Marker 1", source="sidecar", original_label="Marker 1"
            )
            side_extra = events.EventRecord(
                3.5, "Manual", "Pull 2", source="sidecar", original_label="Pull 2"
            )
            auto = events.EventRecord(2.0, "Threshold", "RPM >= 4000", source="auto")

            saved = events.save_sidecar(
                rec_path,
                [side_dup, side_extra],
                {mlg_m.rename_key: "Renamed Pull 1"},
            )
            self.assertEqual(saved, Path(directory) / "drive.events.json")
            loaded_markers, loaded_renames = events.load_sidecar(rec_path)
            self.assertEqual(len(loaded_markers), 2)
            self.assertEqual(loaded_renames[mlg_m.rename_key], "Renamed Pull 1")

            merged = events.merge_events(
                mlg_markers=[mlg_m],
                sidecar_markers=loaded_markers,
                auto_events=[auto],
                renames=loaded_renames,
            )
            self.assertEqual(len(merged), 3)
            self.assertEqual(merged[0].label, "Renamed Pull 1")
            self.assertEqual(merged[0].source, "mlg")
            self.assertEqual(merged[1].kind, "Threshold")
            self.assertEqual(merged[2].label, "Pull 2")

    def test_time_series_buffer_window_stats_and_minmax_decimation(self):
        buf = events.TimeSeriesBuffer(window_seconds=10.0, max_samples=500)
        for idx in range(100):
            t = idx * 0.2  # 0..19.8s, trims older than 9.8s
            val = 1000.0 + (500.0 if idx == 70 else idx)
            buf.append(t, {"engine_rpm": val, "afr": 14.0 + (idx % 5) * 0.1})
        earliest = buf.earliest_time
        assert earliest is not None
        self.assertGreaterEqual(earliest, 9.7)
        win = buf.query(["engine_rpm"], 10.0, 20.0, max_points=10)
        self.assertLessEqual(len(win.times), 10)
        # Peak at idx=70 (1500.0) must survive min/max decimation.
        self.assertIn(1500.0, win.series["engine_rpm"])
        # Multi-channel query must also honor max_points and keep alignment.
        multi = buf.query(["engine_rpm", "afr"], 10.0, 20.0, max_points=12)
        self.assertLessEqual(len(multi.times), 12)
        self.assertEqual(len(multi.series["engine_rpm"]), len(multi.times))
        self.assertEqual(len(multi.series["afr"]), len(multi.times))
        # Peak-preserving multi-channel sparklines must cap points and preserve sharp peaks.
        sparks = buf.sparklines(["engine_rpm", "afr"], 10.0, 20.0, max_points=10)
        self.assertLessEqual(len(sparks["engine_rpm"]), 10)
        self.assertIn(1500.0, sparks["engine_rpm"])
        stats = buf.stats(["engine_rpm"], 10.0, 20.0)
        self.assertEqual(stats["engine_rpm"].maximum, 1500.0)
        self.assertGreater(stats["engine_rpm"].count, 40)


class CustomAccelerationRangesTest(unittest.TestCase):
    def test_custom_range_60_130_and_selective_reset(self):
        timer = acceleration.AccelerationTimer(((0.0, 100.0), (60.0, 130.0)))
        t = 0.0
        while t <= 16.0:
            speed = 0.0 if t < 1.0 else min(150.0, (t - 1.0) * 10.0)
            timer.speed(t, speed)
            t = round(t + 0.02, 6)
        run_60_130 = timer.run("60-130")
        self.assertIsNotNone(run_60_130.last)
        assert run_60_130.last is not None
        self.assertAlmostEqual(run_60_130.last.seconds, 7.0, places=2)
        self.assertIsNotNone(timer.run("0-100").last)

        timer.reset_results(names=("60-130",))
        self.assertIsNone(timer.run("60-130").last)
        self.assertIsNotNone(timer.run("0-100").last)

        added = timer.ensure_ranges(((80.0, 160.0),))
        self.assertTrue(added)
        self.assertEqual(timer.run("80-160").start_kmh, 80.0)
        self.assertEqual(timer.run("80-160").end_kmh, 160.0)


class LiveMarkerReplayAndCsvExportTest(unittest.TestCase):
    def _write_demo_mlg_with_markers_and_events(self, path: Path) -> None:
        generator = model.DemoGenerator(period_seconds=12.0)
        source = model.TelemetryModel()
        catalog = channels.ChannelCatalog.default()
        rec = recording.TelemetryMlgRecorder(path, 1_776_000_000, channels=tuple(catalog))
        # Span 10 seconds so the pull phase crosses >= 4000 RPM.
        for step in range(1, 101):
            elapsed = (step - 1) * 0.1
            snap = generator.next_snapshot(timestamp=elapsed, received_monotonic=elapsed)
            source.ingest_snapshot(snap)
            rec.append(source, elapsed)
            if step == 10:
                rec.append_marker("Pull Start", elapsed + 0.02)
            elif step == 30:
                rec.append_marker("Mid Run", elapsed + 0.01)
        summary = rec.close()
        self.assertEqual(summary.marker_records, 2)

    def test_mlg_markers_auto_events_excerpt_and_csv_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mlg_path = root / "session.mlg"
            self._write_demo_mlg_with_markers_and_events(mlg_path)

            rule_registry = EventRuleRegistry()
            rule_registry.register(_HighRpmProvider())

            timeline = replay.load_timeline(mlg_path, rule_registry=rule_registry)
            self.assertEqual(len(timeline.mlg_markers), 2)
            self.assertEqual(timeline.mlg_markers[0].label, "Pull Start")
            self.assertAlmostEqual(timeline.mlg_markers[0].time, 0.92, places=3)
            self.assertEqual(timeline.mlg_markers[1].label, "Mid Run")
            self.assertAlmostEqual(timeline.mlg_markers[1].time, 2.91, places=3)

            kinds = {ev.kind for ev in timeline.events}
            self.assertIn("Manual", kinds)
            self.assertIn("Threshold", kinds)

            # Rename a marker via sidecar without mutating the .mlg file.
            before_bytes = mlg_path.read_bytes()
            renamed = timeline.rename_marker(timeline.mlg_markers[0], "3rd Gear WOT")
            self.assertIsNotNone(renamed)
            self.assertEqual(mlg_path.read_bytes(), before_bytes)
            reloaded = replay.load_timeline(mlg_path, rule_registry=rule_registry)
            manual_labels = [ev.label for ev in reloaded.events if ev.is_manual]
            self.assertEqual(manual_labels, ["3rd Gear WOT", "Mid Run"])

            # Cut an MLG loop excerpt containing both markers; verify markers & rename survive.
            loop_mlg = root / "loop.mlg"
            saved_mlg = excerpt.save_excerpt(reloaded, 0.5, 3.5, loop_mlg, origin=0.5)
            self.assertGreater(saved_mlg.records, 0)
            loop_tl = replay.load_timeline(loop_mlg)
            self.assertEqual(len(loop_tl.mlg_markers), 2)
            self.assertAlmostEqual(loop_tl.mlg_markers[0].time, 0.42, places=3)
            self.assertEqual(
                [ev.label for ev in loop_tl.events if ev.is_manual],
                ["3rd Gear WOT", "Mid Run"],
            )

            # Export CSV loop with virtual (fx) parameters evaluated.
            loop_csv = root / "loop.csv"
            virtuals = presets.default_virtuals()
            saved_csv = excerpt.save_excerpt(
                reloaded,
                0.5,
                3.5,
                loop_csv,
                origin=0.5,
                virtuals=virtuals,
            )
            self.assertGreater(saved_csv.records, 0)
            with loop_csv.open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.reader(handle))
            header = rows[0]
            self.assertEqual(header[0], "time_s")
            self.assertIn("Total Fuel Trim", header)
            self.assertIn("Lambda", header)
            lambda_idx = header.index("Lambda")
            # At least one row should carry a finite numeric Lambda value.
            self.assertTrue(any(row[lambda_idx] != "" for row in rows[1:]))

    def test_controller_live_mark_now_writes_mlg_without_sidecar_and_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clock = FakeClock()
            ctrl = controller.DashboardController(
                clock=clock,
                settings=settings.Settings(record_trc=False),
                plugin_host=create_plugin_host(include_entry_points=False, plugin_dirs=()),
            )
            mlg_out = root / "live.mlg"
            self.assertTrue(ctrl.start_recording(mlg_out))

            generator = model.DemoGenerator()
            origin = controller.Origin("source", 1, ctrl.generation)
            port = ctrl.inbox.producer(origin)
            ctrl.active_source_port = port
            ctrl.set_source_status("connected", "test")
            ctrl.model.clock = model.FrameClock(clock.monotonic())

            for tick in range(1, 15):
                elapsed = (tick - 1) * 0.1
                now = clock.advance(0.1)
                snap = generator.next_snapshot(timestamp=elapsed, received_monotonic=now)
                port.post(snap)
                ctrl.pump(now=now)
                if tick == 6:
                    marker = ctrl.mark_now("Peak boost")
                    self.assertIsNotNone(marker)
                    assert marker is not None
                    self.assertEqual(marker.label, "Peak boost")

            # Live 30s history includes decoded and virtual fx channels.
            win = ctrl.series_window(["engine_rpm", "fx:lambda_eq"], window_seconds=30.0)
            self.assertGreater(len(win.times), 0)
            self.assertTrue(any(v is not None for v in win.series["fx:lambda_eq"]))
            stats = ctrl.range_stats(["engine_rpm"], window_seconds=30.0)
            self.assertGreater(stats["engine_rpm"].count, 0)

            ctrl.stop_recording()
            self.assertTrue(ctrl.drain_until_idle(timeout=5.0))
            ctrl.close(timeout=5.0)

            # Live capture stores manual markers natively in .mlg without creating a sidecar.
            self.assertTrue(mlg_out.is_file())
            sidecar = events.sidecar_path(mlg_out)
            self.assertFalse(sidecar.exists())
            tl = replay.load_timeline(mlg_out)
            self.assertEqual([m.label for m in tl.mlg_markers], ["Peak boost"])

            # Replay annotations create the sidecar lazily and remove it once cleared.
            tl.add_marker(0.25, "Replay note")
            self.assertTrue(sidecar.is_file())
            self.assertEqual(tl.clear_sidecar_markers(), 1)
            self.assertFalse(sidecar.exists())

    def test_controller_live_rename_marker_writes_renames_only_sidecar(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clock = FakeClock()
            ctrl = controller.DashboardController(
                clock=clock,
                settings=settings.Settings(record_trc=False),
                plugin_host=create_plugin_host(include_entry_points=False, plugin_dirs=()),
            )
            mlg_out = root / "live_rename.mlg"
            self.assertTrue(ctrl.start_recording(mlg_out))

            generator = model.DemoGenerator()
            origin = controller.Origin("source", 1, ctrl.generation)
            port = ctrl.inbox.producer(origin)
            ctrl.active_source_port = port
            ctrl.set_source_status("connected", "test")
            ctrl.model.clock = model.FrameClock(clock.monotonic())

            marker = None
            for tick in range(1, 10):
                elapsed = (tick - 1) * 0.1
                now = clock.advance(0.1)
                snap = generator.next_snapshot(timestamp=elapsed, received_monotonic=now)
                port.post(snap)
                ctrl.pump(now=now)
                if tick == 4:
                    marker = ctrl.mark_now("Marker 1")
                elif tick == 6 and marker is not None:
                    renamed = ctrl.rename_marker(marker, "3rd gear pull")
                    self.assertIsNotNone(renamed)
                    assert renamed is not None
                    self.assertEqual(renamed.label, "3rd gear pull")

            ctrl.stop_recording()
            self.assertTrue(ctrl.drain_until_idle(timeout=5.0))
            ctrl.close(timeout=5.0)

            sidecar = events.sidecar_path(mlg_out)
            self.assertTrue(sidecar.is_file())
            loaded_markers, loaded_renames = events.load_sidecar(sidecar)
            self.assertEqual(loaded_markers, ())
            self.assertEqual(list(loaded_renames.values()), ["3rd gear pull"])
            tl = replay.load_timeline(mlg_out)
            self.assertEqual([ev.label for ev in tl.events if ev.is_manual], ["3rd gear pull"])

    def test_decimate_minmax_anchored_is_phase_invariant_on_sliding_window(self):
        times = [i * 0.01 for i in range(4000)]
        vals = [
            750.0 + (20.0 if (i % 13 == 0) else 0.0) - (15.0 if (i % 17 == 0) else 0.0)
            for i in range(4000)
        ]
        # Window 1: [0.0 .. 30.0], Window 2: shifted forward by 7 samples [0.07 .. 30.07].
        t1, v1 = events.decimate_minmax_anchored(times[:3000], vals[:3000], 300, 0.0, 30.0)
        t2, v2 = events.decimate_minmax_anchored(times[7:3007], vals[7:3007], 300, 0.07, 30.07)
        # All interior bins in [1.0 .. 29.0] must emit identical (time, value) pairs.
        mid1 = [(t, v) for t, v in zip(t1, v1, strict=True) if 1.0 <= t <= 29.0]
        mid2 = [(t, v) for t, v in zip(t2, v2, strict=True) if 1.0 <= t <= 29.0]
        self.assertGreater(len(mid1), 20)
        self.assertEqual(mid1, mid2)


if __name__ == "__main__":
    unittest.main()
