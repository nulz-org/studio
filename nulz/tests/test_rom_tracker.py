"""Toolkit-free tests for the live ROM map telemetry tracker (#224)."""

from __future__ import annotations

import csv
from pathlib import Path
import time
import unittest

from tools.can_dashboard.controller import DashboardController
from tools.can_dashboard.rom import (
    RomLiveTracker,
    RomSession,
    default_definition_pack_path,
    interpolate_map_output,
    load_definition_pack,
    project_axis,
)

ROOT = Path(__file__).resolve().parents[3]


def _stock_rom_path(rom_label: str) -> Path:
    registry = ROOT / "rom-images/roms.csv"
    with registry.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row.get("rom") == rom_label:
                return registry.parent / row["path"]
    raise KeyError(rom_label)


class AxisProjectionTest(unittest.TestCase):
    def test_ascending_axis_projects_and_clamps(self):
        bp = [1000.0, 2000.0, 3000.0, 4000.0]
        self.assertEqual(project_axis(500.0, bp), (0.0, 0))
        self.assertEqual(project_axis(5000.0, bp), (3.0, 3))
        fx, idx = project_axis(2250.0, bp)
        self.assertAlmostEqual(fx, 1.25)
        self.assertEqual(idx, 1)
        fx2, idx2 = project_axis(2750.0, bp)
        self.assertAlmostEqual(fx2, 1.75)
        self.assertEqual(idx2, 2)

    def test_descending_axis_projects_and_clamps(self):
        bp = [100.0, 60.0, 20.0, -20.0]
        self.assertEqual(project_axis(120.0, bp), (0.0, 0))
        self.assertEqual(project_axis(-50.0, bp), (3.0, 3))
        fx, idx = project_axis(40.0, bp)
        self.assertAlmostEqual(fx, 1.5)
        self.assertEqual(idx, 2)

    def test_bilinear_map_output_interpolation(self):
        mat = [
            [10.0, 20.0],
            [30.0, 50.0],
        ]
        self.assertAlmostEqual(interpolate_map_output(mat, 0.5, 0.5), 27.5)
        self.assertAlmostEqual(interpolate_map_output(mat, 0.0, 0.25), 12.5)
        self.assertAlmostEqual(interpolate_map_output(mat, 10.0, -5.0), 30.0)


class RomLiveTrackerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pack = load_definition_pack(default_definition_pack_path())
        cls.jk08a_stock = _stock_rom_path("JK08A")

    def test_trail_hits_overlay_and_selective_reset(self):
        session = RomSession.open_image(self.jk08a_stock, self.pack)
        tbl = session.definition.table_by_name("Map 1 - Exhaust CVTC Target - Main")
        assert tbl is not None
        tracker = RomLiveTracker(
            session,
            trail_length=12,
            move_threshold=0.05,
            hit_mode="cadence",
            hit_interval_s=0.1,
            default_overlay_channel="knock_timing_state",
        )
        tracker.watch_table(tbl.id)

        x_vals = [float(v) for v in session.read_axis_values(tbl.id, "x")]
        y_vals = [float(v) for v in session.read_axis_values(tbl.id, "y")]
        mid_x = x_vals[4]
        mid_y = y_vals[5]

        # Feed 20 samples moving across X; bounded trail must cap at 12.
        for i in range(20):
            xv = x_vals[0] + (x_vals[-1] - x_vals[0]) * (i / 19.0)
            tracker.observe(
                {
                    "normalized_load": xv,
                    "stock_rpm": mid_y,
                    "knock_timing_state": -2.0,
                },
                timestamp=i * 0.15,
            )
        state = tracker.state_for(tbl.id)
        self.assertEqual(len(state.trail), 12)
        self.assertIsNotNone(state.interpolated_output)

        # Hold on cell (5, 4) with two distinct knock readings.
        tracker.observe(
            {"normalized_load": mid_x, "stock_rpm": mid_y, "knock_timing_state": -1.0},
            timestamp=10.0,
        )
        tracker.observe(
            {"normalized_load": mid_x, "stock_rpm": mid_y, "knock_timing_state": -3.0},
            timestamp=10.2,
        )
        self.assertGreaterEqual(state.hits[5][4], 2)
        self.assertAlmostEqual(state.overlay_mean(5, 4), -2.0)

        # Reset trail only keeps hits & overlay intact.
        tracker.reset(tbl.id, scope="trail")
        self.assertEqual(len(state.trail), 0)
        self.assertGreaterEqual(state.hits[5][4], 2)
        self.assertAlmostEqual(state.overlay_mean(5, 4), -2.0)

        # Reset hits clears hits & overlay while keeping trail if any.
        tracker.observe(
            {"normalized_load": mid_x, "stock_rpm": mid_y, "knock_timing_state": -1.0},
            timestamp=11.0,
        )
        self.assertEqual(len(state.trail), 1)
        tracker.reset(tbl.id, scope="hits")
        self.assertEqual(len(state.trail), 1)
        self.assertEqual(state.hits[5][4], 0)
        self.assertIsNone(state.overlay_mean(5, 4))

        # Seek clears trail before appending the seek target point.
        tracker.observe(
            {"normalized_load": x_vals[1], "stock_rpm": y_vals[1]},
            timestamp=5.0,
            is_seek=True,
        )
        self.assertEqual(len(state.trail), 1)
        self.assertEqual((state.active_r, state.active_c), (1, 1))

    def test_on_entry_hit_mode_and_custom_binding(self):
        session = RomSession.open_image(self.jk08a_stock, self.pack)
        tbl = session.definition.table_by_name("Map 1 - Exhaust CVTC Target - Main")
        assert tbl is not None
        tracker = RomLiveTracker(session, hit_mode="on_entry")
        tracker.watch_table(tbl.id)
        tracker.set_binding(
            tbl.id,
            x_channel="fx:custom_load",
            y_channel="stock_rpm",
            overlay_channel="knock_timing_state",
        )
        x_vals = [float(v) for v in session.read_axis_values(tbl.id, "x")]
        y_vals = [float(v) for v in session.read_axis_values(tbl.id, "y")]
        for t in (0.1, 0.2, 0.3):
            tracker.observe(
                {"fx:custom_load": x_vals[2], "stock_rpm": y_vals[3]},
                timestamp=t,
            )
        state = tracker.state_for(tbl.id)
        self.assertEqual(state.hits[3][2], 1)

    def test_controller_live_demo_drives_tracker_without_blocking(self):
        session = RomSession.open_image(self.jk08a_stock, self.pack)
        tbl = session.definition.table_by_name("Map 1 - Exhaust CVTC Target - Main")
        assert tbl is not None
        tracker = RomLiveTracker(session)
        tracker.watch_table(tbl.id)

        controller = DashboardController(
            can_id=0x6F0,
            tick_divisor=1,
            settings_path=None,
        )
        tracker.attach_controller(controller)
        try:
            controller.start_demo(0x6F0)
            deadline = time.monotonic() + 2.0
            state = tracker.state_for(tbl.id)
            while time.monotonic() < deadline and state.active_r is None:
                controller.pump()
                time.sleep(0.01)
            self.assertIsNotNone(state.active_r)
            self.assertIsNotNone(state.active_c)
            self.assertGreaterEqual(len(state.trail), 1)
            self.assertGreater(state.max_hits(), 0)
        finally:
            tracker.detach_controller()
            controller.close()

    def test_qh0_fuel_compensation_and_torque_tables_bind_live_channels(self):
        session = RomSession.open_image(self.jk08a_stock, self.pack)
        tracker = RomLiveTracker(session)
        fc = session.definition.table_by_name("Map 2 - Fuel Compensation - Main")
        assert fc is not None
        fc_bind = tracker.binding_for(fc.id)
        self.assertEqual(fc_bind.x_channel, "alpha_n_flow")
        self.assertEqual(fc_bind.y_channel, "stock_rpm")
        self.assertAlmostEqual(fc_bind.x_scale, 100.0 / 256.0)
        tracker.watch_table(fc.id)
        tracker.observe({"alpha_n_flow": 128.0, "stock_rpm": 3200.0}, timestamp=1.0)
        fc_state = tracker.state_for(fc.id)
        self.assertIsNotNone(fc_state.active_r)
        self.assertIsNotNone(fc_state.active_c)
        self.assertAlmostEqual(fc_state.x_val, 50.0, places=3)
        self.assertAlmostEqual(fc_state.y_val, 3200.0, places=3)

        tq = session.definition.table_by_name("Requested Torque Conversion by QH0")
        assert tq is not None
        tq_bind = tracker.binding_for(tq.id)
        self.assertEqual(tq_bind.x_channel, "request_flow")
        self.assertEqual(tq_bind.y_channel, "stock_rpm")
        self.assertAlmostEqual(tq_bind.x_scale, 100.0 / 65536.0)

    def test_round2_tracker_reset_duplicate_bp_raw_scaling_and_overlay(self) -> None:
        # Duplicate trailing breakpoints should not teleport from col 2 to col 4 at 300.
        fx, col = project_axis(300.0, [100.0, 200.0, 300.0, 300.0, 300.0])
        self.assertAlmostEqual(fx, 2.0)
        self.assertEqual(col, 2)
        # Non-monotonic first==last and leading NaN fallback.
        self.assertEqual(project_axis(50.0, [0.0, 100.0, 50.0, 0.0]), (2.0, 2))
        self.assertEqual(project_axis(5.0, [float("nan"), 10.0, 20.0]), (1.0, 1))

        # reset(unwatched_table_id) must NOT wipe other tables' state; overlay-only set_binding
        # keeps auto x_scale tracking across scaling switches including raw.
        from tools.can_dashboard.rom.defs import AxisDef, RomDefinition, RomIdDef, ScalingDef, TableDef
        from tools.can_dashboard.rom.engine import RomSession

        sc_pct = ScalingDef(units="QH0 Flow Quantity [%]", expression="x*100/256", to_raw="x*256/100")
        sc_raw = ScalingDef(units="QH0 Flow Quantity [raw]", expression="x", to_raw="x")
        ax_x = AxisDef(
            kind="rom", name="QH0", address=0x10, storage_type="uint8", endian="big",
            length=4, scaling=sc_pct, static_values=None, scalings=(sc_pct, sc_raw),
        )
        t1 = TableDef(
            id="t1", type="2D", name="T1", category="Fuel", description="",
            address=0x20, storage_type="uint8", endian="big", size_x=4, size_y=1,
            scaling=ScalingDef(), x_axis=ax_x,
        )
        t2 = TableDef(
            id="t2", type="2D", name="T2", category="Fuel", description="",
            address=0x24, storage_type="uint8", endian="big", size_x=4, size_y=1,
            scaling=ScalingDef(), x_axis=ax_x,
        )
        buf = bytearray(0x40)
        buf[0x10:0x14] = bytes([0, 64, 128, 255])
        sess = RomSession(
            RomDefinition(
                rom_id=RomIdDef(xmlid="TK1", internal_id_address=0, internal_id_string="", file_size=0x40),
                checksum_layout=None,
                tables=(t1, t2),
            ),
            bytes(buf),
        )
        tr = RomLiveTracker(sess)
        tr.watch_table("t1")
        tr.observe({"alpha_n_flow": 128.0}, 1.0)
        self.assertEqual(sum(sum(r) for r in tr.state_for("t1").hits), 1)
        tr.reset("t2", scope="all")
        self.assertEqual(sum(sum(r) for r in tr.state_for("t1").hits), 1)

        from tools.can_dashboard.rom.tracker import convert_axis_live_value

        tr.set_binding("t1", overlay_channel="afr_b1", keep_unset=True)
        sess.set_axis_scaling("t1", "x", "raw")
        b = tr.binding_for("t1")
        self.assertEqual(b.x_channel, "alpha_n_flow")
        self.assertAlmostEqual(b.x_scale, 100.0 / 256.0)
        tr.observe({"alpha_n_flow": 128.0}, 2.0)
        st_raw = tr.state_for("t1")
        self.assertAlmostEqual(st_raw.fx or -1.0, 2.0, places=4)
        disp_raw, disp_u = convert_axis_live_value(
            st_raw.x_val or 0.0, sc_pct, sess.active_axis_scaling("t1", "x")
        )
        self.assertAlmostEqual(disp_raw, 128.0, places=4)
        self.assertIn("raw", disp_u.lower())

    def test_round3_watch_guard_qh0_scale_crosshair_reset_and_nonfinite(self) -> None:
        from tools.can_dashboard.rom.defs import AxisDef, RomDefinition, RomIdDef, ScalingDef, TableDef
        from tools.can_dashboard.rom.engine import RomSession

        sc_pct = ScalingDef(units="QH0 Flow Quantity [%]", expression="x*100/256", to_raw="x*256/100")
        ax_x = AxisDef(
            kind="rom", name="QH0", address=0x10, storage_type="uint8", endian="big",
            length=4, scaling=sc_pct, static_values=None,
        )
        t1 = TableDef(
            id="t1", type="2D", name="Fuel Comp", category="Fuel", description="",
            address=0x20, storage_type="uint8", endian="big", size_x=4, size_y=1,
            scaling=ScalingDef(), x_axis=ax_x,
        )
        buf = bytearray(0x40)
        buf[0x10:0x14] = bytes([0, 64, 128, 255])
        sess = RomSession(
            RomDefinition(RomIdDef("T3", 0, "", file_size=0x40), None, (t1,)),
            bytes(buf),
        )
        tr = RomLiveTracker(sess)

        # watch_table with unknown table_id must not poison _tracked_tables or observe().
        with self.assertRaises(KeyError):
            tr.watch_table("nonexistent")
        self.assertEqual(tr.tracked_table_ids(), ())
        tr.watch_table("t1")
        tr.observe({"alpha_n_flow": 128.0}, 1.0)
        self.assertEqual(sum(sum(r) for r in tr.state_for("t1").hits), 1)

        # set_binding preserving same auto channel retains QH0 x_scale (100/256).
        b0 = tr.binding_for("t1")
        self.assertAlmostEqual(b0.x_scale, 100.0 / 256.0)
        b1 = tr.set_binding("t1", x_channel=b0.x_channel, y_channel=b0.y_channel, overlay_channel="afr_b1")
        self.assertAlmostEqual(b1.x_scale, 100.0 / 256.0)

        # Changing/clearing axis channel resets stale crosshair coordinates.
        tr.observe({"alpha_n_flow": 128.0}, 2.0)
        self.assertIsNotNone(tr.state_for("t1").fx)
        tr.set_binding("t1", x_channel=None, y_channel=None, overlay_channel=None)
        st = tr.state_for("t1")
        self.assertIsNone(st.fx)
        self.assertIsNone(st.active_c)
        self.assertIsNone(st.interpolated_output)

        # Non-finite project_axis / interpolate_map_output / observe timestamp / set_hit_mode.
        self.assertEqual(project_axis(float("nan"), [1000.0, 2000.0, 3000.0]), (0.0, 0))
        self.assertEqual(project_axis(float("inf"), [2000.0, 1000.0, 3000.0]), (2.0, 2))
        self.assertEqual(project_axis(float("-inf"), [2000.0, 1000.0, 3000.0]), (1.0, 1))
        self.assertIsNone(interpolate_map_output([[10.0, 20.0], [30.0, 40.0]], float("nan"), 0.5))

        tr.set_binding("t1", x_channel="alpha_n_flow", y_channel=None, overlay_channel=None)
        tr.observe({"alpha_n_flow": 128.0}, float("nan"))
        tr.observe({"alpha_n_flow": 128.0}, 10.0)
        tr.observe({"alpha_n_flow": 128.0}, 11.0)
        self.assertEqual(sum(sum(r) for r in tr.state_for("t1").hits), 2)
        with self.assertRaises(ValueError):
            tr.set_hit_mode("cadence", interval_s=float("inf"))

    def test_axis_unit_switch_preserves_live_projection_and_converts_readout(self) -> None:
        from tools.can_dashboard.rom.defs import AxisDef, RomDefinition, RomIdDef, ScalingDef, TableDef
        from tools.can_dashboard.rom.engine import RomSession
        from tools.can_dashboard.rom.tracker import convert_axis_live_value

        sc_c = ScalingDef(name="C", units="C", expression="x-50", to_raw="x+50")
        sc_f = ScalingDef(name="F", units="F", expression="(x-50)*1.8+32", to_raw="(x-32)/1.8+50")
        ax_ect = AxisDef(
            kind="rom", name="ECT", address=0x10, storage_type="uint8", endian="big",
            length=4, scaling=sc_c, static_values=None, scalings=(sc_c, sc_f), channel_key="coolant",
        )
        t_ect = TableDef(
            id="t_ect", type="2D", name="ECT Comp", category="Fuel", description="",
            address=0x20, storage_type="uint8", endian="big", size_x=4, size_y=1,
            scaling=ScalingDef(), x_axis=ax_ect,
        )
        buf = bytearray(0x40)
        buf[0x10:0x14] = bytes([40, 60, 70, 100])  # -10C, 10C, 20C, 50C
        buf[0x20:0x24] = bytes([10, 20, 30, 40])
        sess = RomSession(
            RomDefinition(RomIdDef("ECT1", 0, "", file_size=0x40), None, (t_ect,)),
            bytes(buf),
        )
        tr = RomLiveTracker(sess)
        tr.watch_table("t_ect")
        tr.observe({"coolant": 20.0}, 1.0)
        self.assertAlmostEqual(tr.state_for("t_ect").fx or -1.0, 2.0, places=4)
        self.assertEqual(tr.state_for("t_ect").active_c, 2)

        # Switch X axis display to F and raw: projection must remain locked on index 2 (20 C = 68 F = raw 70).
        sess.set_axis_scaling("t_ect", "x", "F")
        tr.observe({"coolant": 20.0}, 2.0)
        self.assertAlmostEqual(tr.state_for("t_ect").fx or -1.0, 2.0, places=4)
        self.assertEqual(tr.state_for("t_ect").active_c, 2)
        disp_f, u_f = convert_axis_live_value(20.0, sc_c, sess.active_axis_scaling("t_ect", "x"))
        self.assertAlmostEqual(disp_f, 68.0, places=4)
        self.assertEqual(u_f, "F")

        sess.set_axis_scaling("t_ect", "x", "raw")
        tr.observe({"coolant": 20.0}, 3.0)
        self.assertAlmostEqual(tr.state_for("t_ect").fx or -1.0, 2.0, places=4)
        self.assertEqual(tr.state_for("t_ect").active_c, 2)
        disp_r, u_r = convert_axis_live_value(20.0, sc_c, sess.active_axis_scaling("t_ect", "x"))
        self.assertAlmostEqual(disp_r, 70.0, places=4)
        self.assertEqual(u_r, "raw")

    def test_qh0_axis_unit_switch_pause_custom_scaling_and_channel_key(self) -> None:
        import struct
        from tools.can_dashboard.rom.defs import AxisDef, RomDefinition, RomIdDef, ScalingDef, TableDef
        from tools.can_dashboard.rom.engine import RomSession
        from tools.can_dashboard.rom.tracker import convert_axis_live_value

        sc_pct = ScalingDef(
            name="QH0 %",
            units="QH0 Flow Potential [%]",
            expression="x*100/65536",
            to_raw="x*65536/100",
        )
        sc_frac = ScalingDef(
            name="QH0 frac",
            units="QH0 Flow Potential [frac]",
            expression="x/65536",
            to_raw="x*65536",
        )
        ax_qh0 = AxisDef(
            kind="rom", name="QH0", address=0x10, storage_type="uint16", endian="big",
            length=4, scaling=sc_pct, static_values=None, scalings=(sc_pct, sc_frac),
        )
        ax_qh0_ck = AxisDef(
            kind="rom", name="QH0_CK", address=0x10, storage_type="uint16", endian="big",
            length=4, scaling=sc_pct, static_values=None, scalings=(sc_pct, sc_frac),
            channel_key="qh0_pct_ch",
        )
        t_qh0 = TableDef(
            id="t_qh0", type="2D", name="Req Torque", category="Torque", description="",
            address=0x20, storage_type="uint8", endian="big", size_x=4, size_y=1,
            scaling=ScalingDef(), x_axis=ax_qh0,
        )
        t_qh0_ck = TableDef(
            id="t_qh0_ck", type="2D", name="Req Torque CK", category="Torque", description="",
            address=0x24, storage_type="uint8", endian="big", size_x=4, size_y=1,
            scaling=ScalingDef(), x_axis=ax_qh0_ck,
        )
        buf = bytearray(0x40)
        struct.pack_into(">HHHH", buf, 0x10, 0, 16384, 32768, 65535)  # 0%, 25%, 50%, ~100%
        buf[0x20:0x28] = bytes([10, 20, 30, 40, 10, 20, 30, 40])
        sess = RomSession(
            RomDefinition(RomIdDef("QH0T", 0, "", file_size=0x40), None, (t_qh0, t_qh0_ck)),
            bytes(buf),
        )
        tr = RomLiveTracker(sess)
        tr.watch_table("t_qh0")
        tr.watch_table("t_qh0_ck")

        # Initial observation in base scaling (%): 32768 raw -> 50%, fx=2.0.
        tr.observe({"request_flow": 32768.0, "qh0_pct_ch": 50.0}, 1.0)
        st = tr.state_for("t_qh0")
        self.assertAlmostEqual(st.fx or -1.0, 2.0, places=4)
        self.assertAlmostEqual(st.x_val or -1.0, 50.0, places=4)

        # Switching axis to raw while paused converts displayed readout without waiting for a new frame.
        sess.set_axis_scaling("t_qh0", "x", "raw")
        disp_raw, u_raw = convert_axis_live_value(st.x_val or 0.0, sc_pct, sess.active_axis_scaling("t_qh0", "x"))
        self.assertAlmostEqual(disp_raw, 32768.0, places=2)
        self.assertEqual(u_raw, "raw")

        # Switching to custom fractional scaling keeps projection pinned at index 2 and converts readout to 0.5.
        sess.set_axis_scaling("t_qh0", "x", "QH0 frac")
        tr.observe({"request_flow": 32768.0}, 2.0)
        st2 = tr.state_for("t_qh0")
        self.assertAlmostEqual(st2.fx or -1.0, 2.0, places=4)
        disp_fr, u_fr = convert_axis_live_value(st2.x_val or 0.0, sc_pct, sess.active_axis_scaling("t_qh0", "x"))
        self.assertAlmostEqual(disp_fr, 0.5, places=4)
        self.assertEqual(u_fr, "QH0 Flow Potential [frac]")

        # Explicit channel_key on a QH0 axis keeps projection locked on base scaling across unit switches.
        sess.set_axis_scaling("t_qh0_ck", "x", "raw")
        tr.observe({"qh0_pct_ch": 50.0}, 3.0)
        self.assertAlmostEqual(tr.state_for("t_qh0_ck").fx or -1.0, 2.0, places=4)


if __name__ == "__main__":
    unittest.main()
