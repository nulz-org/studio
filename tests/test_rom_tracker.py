"""Toolkit-free tests for the live ROM map telemetry tracker."""

from __future__ import annotations

import struct
import time
import unittest

from nulz.controller import DashboardController
from nulz.plugins import AxisBindingRegistry, AxisBindingRule
from nulz.rom import (
    RomLiveTracker,
    RomSession,
    interpolate_map_output,
    project_axis,
)
from nulz.rom.defs import AxisDef, RomDefinition, RomIdDef, ScalingDef, TableDef
from nulz.rom.tracker import convert_axis_live_value


def _make_synthetic_rom_session() -> tuple[RomSession, AxisBindingRegistry]:
    """Build a compact in-memory synthetic ROM with 3D timing/fuel/torque maps."""
    sc_load = ScalingDef(units="Load (%)", expression="x", to_raw="x", format="0.0")
    sc_rpm = ScalingDef(units="RPM", expression="x*50", to_raw="x/50", format="0")
    sc_deg = ScalingDef(units="deg", expression="x*0.5", to_raw="x*2", format="0.0")
    sc_flow_pct = ScalingDef(
        units="Flow Quantity [%]",
        expression="x*100/256",
        to_raw="x*256/100",
        format="0.0",
    )
    sc_flow_pot = ScalingDef(
        units="Flow Potential [%]",
        expression="x*100/65536",
        to_raw="x*65536/100",
        format="0.0",
    )

    ax_load = AxisDef(
        kind="rom",
        name="Engine Load",
        address=0x00,
        storage_type="uint8",
        endian="big",
        length=8,
        scaling=sc_load,
        static_values=None,
        channel_key="engine_load_pct",
    )
    ax_rpm = AxisDef(
        kind="rom",
        name="Engine RPM",
        address=0x10,
        storage_type="uint8",
        endian="big",
        length=8,
        scaling=sc_rpm,
        static_values=None,
        channel_key="engine_rpm",
    )
    ax_flow_u8 = AxisDef(
        kind="rom",
        name="Flow Qty",
        address=0x20,
        storage_type="uint8",
        endian="big",
        length=4,
        scaling=sc_flow_pct,
        static_values=None,
    )
    ax_flow_u16 = AxisDef(
        kind="rom",
        name="Flow Pot",
        address=0x30,
        storage_type="uint16",
        endian="big",
        length=4,
        scaling=sc_flow_pot,
        static_values=None,
    )

    tbl_main = TableDef(
        id="tbl_main_3d",
        type="3D",
        name="Main Timing Target",
        category="Ignition",
        description="Synthetic 8x8 timing table",
        address=0x40,
        storage_type="uint8",
        endian="big",
        size_x=8,
        size_y=8,
        scaling=sc_deg,
        x_axis=ax_load,
        y_axis=ax_rpm,
    )
    tbl_fuel = TableDef(
        id="tbl_fuel_comp",
        type="3D",
        name="Fuel Compensation - Main",
        category="Fuel",
        description="Synthetic flow-based fuel compensation",
        address=0x80,
        storage_type="uint8",
        endian="big",
        size_x=4,
        size_y=8,
        scaling=ScalingDef(units="raw", expression="x", to_raw="x"),
        x_axis=ax_flow_u8,
        y_axis=ax_rpm,
    )
    tbl_torque = TableDef(
        id="tbl_req_torque",
        type="3D",
        name="Requested Torque Conversion",
        category="Torque",
        description="Synthetic 16-bit flow potential torque map",
        address=0xA0,
        storage_type="uint8",
        endian="big",
        size_x=4,
        size_y=8,
        scaling=ScalingDef(units="raw", expression="x", to_raw="x"),
        x_axis=ax_flow_u16,
        y_axis=ax_rpm,
    )

    buf = bytearray(0x100)
    buf[0x00:0x08] = bytes([10, 20, 30, 40, 50, 60, 70, 80])  # Load 10..80%
    buf[0x10:0x18] = bytes([16, 24, 32, 48, 64, 80, 100, 120])  # RPM 800..6000
    buf[0x20:0x24] = bytes([0, 64, 128, 255])  # 0..~100%
    struct.pack_into(">HHHH", buf, 0x30, 0, 16384, 32768, 65535)
    for idx in range(64):
        buf[0x40 + idx] = 20 + (idx % 32)
    for idx in range(32):
        buf[0x80 + idx] = 100 + idx
        buf[0xA0 + idx] = 50 + idx

    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="SYNTH_TRK",
            internal_id_address=0,
            internal_id_string="",
            file_size=len(buf),
        ),
        checksum_layout=None,
        tables=(tbl_main, tbl_fuel, tbl_torque),
    )
    rules = AxisBindingRegistry(
        (
            AxisBindingRule(
                rule_id="test.flow_qty_pct",
                channel_key="alpha_n_flow",
                units_all=("flow quantity", "%"),
                scale_expr="100 / 256",
                priority=10,
            ),
            AxisBindingRule(
                rule_id="test.flow_pot_pct",
                channel_key="request_flow",
                units_all=("flow potential", "%"),
                scale_expr="100 / 65536",
                priority=10,
            ),
        )
    )
    return RomSession(rom_def, bytes(buf)), rules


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
        v1 = interpolate_map_output(mat, 0.5, 0.5)
        v2 = interpolate_map_output(mat, 0.0, 0.25)
        v3 = interpolate_map_output(mat, 10.0, -5.0)
        assert v1 is not None and v2 is not None and v3 is not None
        self.assertAlmostEqual(v1, 27.5)
        self.assertAlmostEqual(v2, 12.5)
        self.assertAlmostEqual(v3, 30.0)


class RomLiveTrackerTest(unittest.TestCase):
    def test_trail_hits_overlay_and_selective_reset(self):
        session, rules = _make_synthetic_rom_session()
        tbl = session.definition.table_by_name("Main Timing Target")
        assert tbl is not None
        tracker = RomLiveTracker(
            session,
            trail_length=12,
            move_threshold=0.05,
            hit_mode="cadence",
            hit_interval_s=0.1,
            default_overlay_channel="knock_retard",
            axis_bindings=rules,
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
                    "engine_load_pct": xv,
                    "engine_rpm": mid_y,
                    "knock_retard": -2.0,
                },
                timestamp=i * 0.15,
            )
        state = tracker.state_for(tbl.id)
        self.assertEqual(len(state.trail), 12)
        self.assertIsNotNone(state.interpolated_output)

        # Hold on cell (5, 4) with two distinct knock readings.
        tracker.observe(
            {"engine_load_pct": mid_x, "engine_rpm": mid_y, "knock_retard": -1.0},
            timestamp=10.0,
        )
        tracker.observe(
            {"engine_load_pct": mid_x, "engine_rpm": mid_y, "knock_retard": -3.0},
            timestamp=10.2,
        )
        self.assertGreaterEqual(state.hits[5][4], 2)
        mean1 = state.overlay_mean(5, 4)
        assert mean1 is not None
        self.assertAlmostEqual(mean1, -2.0)

        # Reset trail only keeps hits & overlay intact.
        tracker.reset(tbl.id, scope="trail")
        self.assertEqual(len(state.trail), 0)
        self.assertGreaterEqual(state.hits[5][4], 2)
        mean2 = state.overlay_mean(5, 4)
        assert mean2 is not None
        self.assertAlmostEqual(mean2, -2.0)

        # Reset hits clears hits & overlay while keeping trail if any.
        tracker.observe(
            {"engine_load_pct": mid_x, "engine_rpm": mid_y, "knock_retard": -1.0},
            timestamp=11.0,
        )
        self.assertEqual(len(state.trail), 1)
        tracker.reset(tbl.id, scope="hits")
        self.assertEqual(len(state.trail), 1)
        self.assertEqual(state.hits[5][4], 0)
        self.assertIsNone(state.overlay_mean(5, 4))

        # Seek clears trail before appending the seek target point.
        tracker.observe(
            {"engine_load_pct": x_vals[1], "engine_rpm": y_vals[1]},
            timestamp=5.0,
            is_seek=True,
        )
        self.assertEqual(len(state.trail), 1)
        self.assertEqual((state.active_r, state.active_c), (1, 1))

    def test_on_entry_hit_mode_and_custom_binding(self):
        session, rules = _make_synthetic_rom_session()
        tbl = session.definition.table_by_name("Main Timing Target")
        assert tbl is not None
        tracker = RomLiveTracker(session, hit_mode="on_entry", axis_bindings=rules)
        tracker.watch_table(tbl.id)
        tracker.set_binding(
            tbl.id,
            x_channel="fx:custom_load",
            y_channel="engine_rpm",
            overlay_channel="knock_retard",
        )
        x_vals = [float(v) for v in session.read_axis_values(tbl.id, "x")]
        y_vals = [float(v) for v in session.read_axis_values(tbl.id, "y")]
        for t in (0.1, 0.2, 0.3):
            tracker.observe(
                {"fx:custom_load": x_vals[2], "engine_rpm": y_vals[3]},
                timestamp=t,
            )
        state = tracker.state_for(tbl.id)
        self.assertEqual(state.hits[3][2], 1)

    def test_controller_live_demo_drives_tracker_without_blocking(self):
        session, rules = _make_synthetic_rom_session()
        tbl = session.definition.table_by_name("Main Timing Target")
        assert tbl is not None
        tracker = RomLiveTracker(session, axis_bindings=rules)
        tracker.watch_table(tbl.id)

        controller = DashboardController(settings_path=None)
        tracker.attach_controller(controller)
        try:
            controller.start_demo()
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

    def test_plugin_axis_binding_rules_scale_flow_and_torque_tables(self):
        session, rules = _make_synthetic_rom_session()
        tracker = RomLiveTracker(session, axis_bindings=rules)
        fc = session.definition.table_by_name("Fuel Compensation - Main")
        assert fc is not None
        fc_bind = tracker.binding_for(fc.id)
        self.assertEqual(fc_bind.x_channel, "alpha_n_flow")
        self.assertEqual(fc_bind.y_channel, "engine_rpm")
        self.assertAlmostEqual(fc_bind.x_scale, 100.0 / 256.0)
        tracker.watch_table(fc.id)
        tracker.observe({"alpha_n_flow": 128.0, "engine_rpm": 3200.0}, timestamp=1.0)
        fc_state = tracker.state_for(fc.id)
        self.assertIsNotNone(fc_state.active_r)
        self.assertIsNotNone(fc_state.active_c)
        assert fc_state.x_val is not None and fc_state.y_val is not None
        self.assertAlmostEqual(fc_state.x_val, 50.0, places=3)
        self.assertAlmostEqual(fc_state.y_val, 3200.0, places=3)

        tq = session.definition.table_by_name("Requested Torque Conversion")
        assert tq is not None
        tq_bind = tracker.binding_for(tq.id)
        self.assertEqual(tq_bind.x_channel, "request_flow")
        self.assertEqual(tq_bind.y_channel, "engine_rpm")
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
        sc_pct = ScalingDef(units="Flow Quantity [%]", expression="x*100/256", to_raw="x*256/100")
        sc_raw = ScalingDef(units="Flow Quantity [raw]", expression="x", to_raw="x")
        ax_x = AxisDef(
            kind="rom",
            name="Flow",
            address=0x10,
            storage_type="uint8",
            endian="big",
            length=4,
            scaling=sc_pct,
            static_values=None,
            scalings=(sc_pct, sc_raw),
        )
        t1 = TableDef(
            id="t1",
            type="2D",
            name="T1",
            category="Fuel",
            description="",
            address=0x20,
            storage_type="uint8",
            endian="big",
            size_x=4,
            size_y=1,
            scaling=ScalingDef(),
            x_axis=ax_x,
        )
        t2 = TableDef(
            id="t2",
            type="2D",
            name="T2",
            category="Fuel",
            description="",
            address=0x24,
            storage_type="uint8",
            endian="big",
            size_x=4,
            size_y=1,
            scaling=ScalingDef(),
            x_axis=ax_x,
        )
        buf = bytearray(0x40)
        buf[0x10:0x14] = bytes([0, 64, 128, 255])
        sess = RomSession(
            RomDefinition(
                rom_id=RomIdDef(
                    xmlid="TK1", internal_id_address=0, internal_id_string="", file_size=0x40
                ),
                checksum_layout=None,
                tables=(t1, t2),
            ),
            bytes(buf),
        )
        rules = AxisBindingRegistry(
            (
                AxisBindingRule(
                    rule_id="test.flow_pct",
                    channel_key="alpha_n_flow",
                    units_all=("flow quantity", "%"),
                    scale_expr="100 / 256",
                ),
            )
        )
        tr = RomLiveTracker(sess, axis_bindings=rules)
        tr.watch_table("t1")
        tr.observe({"alpha_n_flow": 128.0}, 1.0)
        self.assertEqual(sum(sum(r) for r in tr.state_for("t1").hits), 1)
        tr.reset("t2", scope="all")
        self.assertEqual(sum(sum(r) for r in tr.state_for("t1").hits), 1)

        tr.set_binding("t1", overlay_channel="afr", keep_unset=True)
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

    def test_round3_watch_guard_scale_crosshair_reset_and_nonfinite(self) -> None:
        sc_pct = ScalingDef(units="Flow Quantity [%]", expression="x*100/256", to_raw="x*256/100")
        ax_x = AxisDef(
            kind="rom",
            name="Flow",
            address=0x10,
            storage_type="uint8",
            endian="big",
            length=4,
            scaling=sc_pct,
            static_values=None,
        )
        t1 = TableDef(
            id="t1",
            type="2D",
            name="Fuel Comp",
            category="Fuel",
            description="",
            address=0x20,
            storage_type="uint8",
            endian="big",
            size_x=4,
            size_y=1,
            scaling=ScalingDef(),
            x_axis=ax_x,
        )
        buf = bytearray(0x40)
        buf[0x10:0x14] = bytes([0, 64, 128, 255])
        sess = RomSession(
            RomDefinition(RomIdDef("T3", 0, "", file_size=0x40), None, (t1,)),
            bytes(buf),
        )
        rules = AxisBindingRegistry(
            (
                AxisBindingRule(
                    rule_id="test.flow_pct",
                    channel_key="alpha_n_flow",
                    units_all=("flow quantity", "%"),
                    scale_expr="100 / 256",
                ),
            )
        )
        tr = RomLiveTracker(sess, axis_bindings=rules)

        # watch_table with unknown table_id must not poison _tracked_tables or observe().
        with self.assertRaises(KeyError):
            tr.watch_table("nonexistent")
        self.assertEqual(tr.tracked_table_ids(), ())
        tr.watch_table("t1")
        tr.observe({"alpha_n_flow": 128.0}, 1.0)
        self.assertEqual(sum(sum(r) for r in tr.state_for("t1").hits), 1)

        # set_binding preserving same auto channel retains x_scale (100/256).
        b0 = tr.binding_for("t1")
        self.assertAlmostEqual(b0.x_scale, 100.0 / 256.0)
        b1 = tr.set_binding(
            "t1", x_channel=b0.x_channel, y_channel=b0.y_channel, overlay_channel="afr"
        )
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
        sc_c = ScalingDef(name="C", units="C", expression="x-50", to_raw="x+50")
        sc_f = ScalingDef(name="F", units="F", expression="(x-50)*1.8+32", to_raw="(x-32)/1.8+50")
        ax_ect = AxisDef(
            kind="rom",
            name="ECT",
            address=0x10,
            storage_type="uint8",
            endian="big",
            length=4,
            scaling=sc_c,
            static_values=None,
            scalings=(sc_c, sc_f),
            channel_key="coolant_temp_c",
        )
        t_ect = TableDef(
            id="t_ect",
            type="2D",
            name="ECT Comp",
            category="Fuel",
            description="",
            address=0x20,
            storage_type="uint8",
            endian="big",
            size_x=4,
            size_y=1,
            scaling=ScalingDef(),
            x_axis=ax_ect,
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
        tr.observe({"coolant_temp_c": 20.0}, 1.0)
        self.assertAlmostEqual(tr.state_for("t_ect").fx or -1.0, 2.0, places=4)
        self.assertEqual(tr.state_for("t_ect").active_c, 2)

        # Switch X axis display to F and raw: projection must stay locked on index 2
        # (20 C = 68 F = raw 70).
        sess.set_axis_scaling("t_ect", "x", "F")
        tr.observe({"coolant_temp_c": 20.0}, 2.0)
        self.assertAlmostEqual(tr.state_for("t_ect").fx or -1.0, 2.0, places=4)
        self.assertEqual(tr.state_for("t_ect").active_c, 2)
        disp_f, u_f = convert_axis_live_value(20.0, sc_c, sess.active_axis_scaling("t_ect", "x"))
        self.assertAlmostEqual(disp_f, 68.0, places=4)
        self.assertEqual(u_f, "F")

        sess.set_axis_scaling("t_ect", "x", "raw")
        tr.observe({"coolant_temp_c": 20.0}, 3.0)
        self.assertAlmostEqual(tr.state_for("t_ect").fx or -1.0, 2.0, places=4)
        self.assertEqual(tr.state_for("t_ect").active_c, 2)
        disp_r, u_r = convert_axis_live_value(20.0, sc_c, sess.active_axis_scaling("t_ect", "x"))
        self.assertAlmostEqual(disp_r, 70.0, places=4)
        self.assertEqual(u_r, "raw")

    def test_flow_axis_unit_switch_pause_custom_scaling_and_channel_key(self) -> None:
        sc_pct = ScalingDef(
            name="Flow %",
            units="Flow Potential [%]",
            expression="x*100/65536",
            to_raw="x*65536/100",
        )
        sc_frac = ScalingDef(
            name="Flow frac",
            units="Flow Potential [frac]",
            expression="x/65536",
            to_raw="x*65536",
        )
        ax_flow = AxisDef(
            kind="rom",
            name="Flow",
            address=0x10,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=sc_pct,
            static_values=None,
            scalings=(sc_pct, sc_frac),
        )
        ax_flow_ck = AxisDef(
            kind="rom",
            name="Flow_CK",
            address=0x10,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=sc_pct,
            static_values=None,
            scalings=(sc_pct, sc_frac),
            channel_key="flow_pct_ch",
        )
        t_flow = TableDef(
            id="t_flow",
            type="2D",
            name="Req Torque",
            category="Torque",
            description="",
            address=0x20,
            storage_type="uint8",
            endian="big",
            size_x=4,
            size_y=1,
            scaling=ScalingDef(),
            x_axis=ax_flow,
        )
        t_flow_ck = TableDef(
            id="t_flow_ck",
            type="2D",
            name="Req Torque CK",
            category="Torque",
            description="",
            address=0x24,
            storage_type="uint8",
            endian="big",
            size_x=4,
            size_y=1,
            scaling=ScalingDef(),
            x_axis=ax_flow_ck,
        )
        buf = bytearray(0x40)
        struct.pack_into(">HHHH", buf, 0x10, 0, 16384, 32768, 65535)  # 0%, 25%, 50%, ~100%
        buf[0x20:0x28] = bytes([10, 20, 30, 40, 10, 20, 30, 40])
        sess = RomSession(
            RomDefinition(RomIdDef("FLWT", 0, "", file_size=0x40), None, (t_flow, t_flow_ck)),
            bytes(buf),
        )
        rules = AxisBindingRegistry(
            (
                AxisBindingRule(
                    rule_id="test.flow_pot",
                    channel_key="request_flow",
                    units_all=("flow potential", "%"),
                    scale_expr="100 / 65536",
                ),
            )
        )
        tr = RomLiveTracker(sess, axis_bindings=rules)
        tr.watch_table("t_flow")
        tr.watch_table("t_flow_ck")

        # Initial observation in base scaling (%): 32768 raw -> 50%, fx=2.0.
        tr.observe({"request_flow": 32768.0, "flow_pct_ch": 50.0}, 1.0)
        st = tr.state_for("t_flow")
        self.assertAlmostEqual(st.fx or -1.0, 2.0, places=4)
        self.assertAlmostEqual(st.x_val or -1.0, 50.0, places=4)

        # Switching axis to raw while paused converts displayed readout without a new frame.
        sess.set_axis_scaling("t_flow", "x", "raw")
        disp_raw, u_raw = convert_axis_live_value(
            st.x_val or 0.0, sc_pct, sess.active_axis_scaling("t_flow", "x")
        )
        self.assertAlmostEqual(disp_raw, 32768.0, places=2)
        self.assertEqual(u_raw, "raw")

        # Switching to custom fractional scaling keeps projection pinned at index 2 and
        # converts readout to 0.5.
        sess.set_axis_scaling("t_flow", "x", "Flow frac")
        tr.observe({"request_flow": 32768.0}, 2.0)
        st2 = tr.state_for("t_flow")
        self.assertAlmostEqual(st2.fx or -1.0, 2.0, places=4)
        disp_fr, u_fr = convert_axis_live_value(
            st2.x_val or 0.0, sc_pct, sess.active_axis_scaling("t_flow", "x")
        )
        self.assertAlmostEqual(disp_fr, 0.5, places=4)
        self.assertEqual(u_fr, "Flow Potential [frac]")

        # Explicit channel_key keeps projection locked on base scaling across unit switches.
        sess.set_axis_scaling("t_flow_ck", "x", "raw")
        tr.observe({"flow_pct_ch": 50.0}, 3.0)
        self.assertAlmostEqual(tr.state_for("t_flow_ck").fx or -1.0, 2.0, places=4)

    def test_e32_to_p200_fallback_alias_precedence_and_narrowness(self) -> None:
        sc_load = ScalingDef(units="g/rev", expression="x/100", to_raw="x*100", format="0.00")
        sc_rpm = ScalingDef(units="RPM", expression="x", to_raw="x", format="0")
        ax_e32 = AxisDef(
            kind="rom",
            name="Engine Load",
            address=0x10,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=sc_load,
            static_values=None,
            logparam="E32",
        )
        ax_e56 = AxisDef(
            kind="rom",
            name="Requested Torque",
            address=0x10,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=sc_load,
            static_values=None,
            logparam="E56",
        )
        ax_rpm = AxisDef(
            kind="rom",
            name="Engine Speed",
            address=0x20,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=sc_rpm,
            static_values=None,
            logparam="P8",
        )
        t_load = TableDef(
            id="t_e32",
            type="3D",
            name="Primary Fuel",
            category="Fuel",
            description="",
            address=0x40,
            storage_type="uint8",
            endian="big",
            size_x=4,
            size_y=4,
            scaling=ScalingDef(),
            x_axis=ax_e32,
            y_axis=ax_rpm,
        )
        t_other = TableDef(
            id="t_e56",
            type="3D",
            name="Torque Map",
            category="Torque",
            description="",
            address=0x40,
            storage_type="uint8",
            endian="big",
            size_x=4,
            size_y=4,
            scaling=ScalingDef(),
            x_axis=ax_e56,
            y_axis=ax_rpm,
        )
        buf = bytearray(0x80)
        struct.pack_into(">HHHH", buf, 0x10, 50, 100, 150, 200)  # 0.50 .. 2.00 g/rev
        struct.pack_into(">HHHH", buf, 0x20, 1000, 2000, 3000, 4000)
        for i in range(16):
            buf[0x40 + i] = 10 + i
        sess = RomSession(
            RomDefinition(RomIdDef("E32T", 0, "", file_size=0x80), None, (t_load, t_other)),
            bytes(buf),
        )
        tr = RomLiveTracker(sess)
        tr.watch_table("t_e32")
        tr.watch_table("t_e56")
        self.assertEqual(tr.binding_for("t_e32").x_channel, "E32")

        # 1. When E32 is absent and P200 is present, E32 falls back to P200.
        tr.observe({"P200": 1.50, "P8": 3000.0}, 1.0)
        st = tr.state_for("t_e32")
        self.assertEqual((st.active_r, st.active_c), (2, 2))
        self.assertAlmostEqual(st.x_val or 0.0, 1.50, places=4)
        # Unrelated E* axis (E56) must NOT fall back to P200.
        self.assertIsNone(tr.state_for("t_e56").active_c)

        # 2. When both E32 and P200 are present, E32 always takes precedence.
        tr.observe({"E32": 0.50, "P200": 2.00, "P8": 2000.0}, 2.0)
        self.assertEqual((st.active_r, st.active_c), (1, 0))
        self.assertAlmostEqual(st.x_val or 0.0, 0.50, places=4)

        # 3. Prefixed ssm:E32 binding falls back to ssm:P200 when absent.
        tr.set_binding("t_e32", x_channel="ssm:E32", y_channel="P8", overlay_channel=None)
        tr.observe({"ssm:P200": 2.00, "P8": 4000.0}, 3.0)
        self.assertEqual((st.active_r, st.active_c), (3, 3))
        self.assertAlmostEqual(st.x_val or 0.0, 2.00, places=4)

        # 4. Catalog-backed lookup: values containing only ssm:P200 (no bare P200) still resolve
        #    for logparam="E32" via catalog.resolve_logparam("P200").
        from nulz.channels import ChannelCatalog, ChannelSpec

        class _CatalogOnlyCtrl:
            def __init__(self, cat: ChannelCatalog) -> None:
                self.catalog = cat

            def add_snapshot_listener(self, listener) -> None:
                del listener

            def remove_snapshot_listener(self, listener) -> None:
                del listener

        cat = ChannelCatalog(
            (
                ChannelSpec(
                    key="ssm:P200",
                    label="Engine Load (Calculated)",
                    group="SSM Parameters",
                    unit="g/rev",
                    base_unit="g/rev",
                    digits=2,
                    numeric=True,
                    logparam="P200",
                ),
                ChannelSpec(
                    key="ssm:P8",
                    label="Engine Speed",
                    group="SSM Parameters",
                    unit="RPM",
                    base_unit="RPM",
                    digits=0,
                    numeric=True,
                    logparam="P8",
                ),
            )
        )
        tr_cat = RomLiveTracker(sess)
        tr_cat.attach_controller(_CatalogOnlyCtrl(cat))
        tr_cat.watch_table("t_e32")
        tr_cat.observe({"ssm:P200": 1.00, "ssm:P8": 2000.0}, 1.0)
        st_cat = tr_cat.state_for("t_e32")
        self.assertEqual((st_cat.active_r, st_cat.active_c), (1, 1))
        self.assertAlmostEqual(st_cat.x_val or 0.0, 1.00, places=4)


if __name__ == "__main__":
    unittest.main()
