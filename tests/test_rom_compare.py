"""Unit tests for ROM compare resolution, scaling matching, delta formatting, and flash compare."""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

from nulz.controller import DashboardController
from nulz.flashing import FlashCapabilities, FlashStateMachine
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.plugins.api import FlashResult
from nulz.rom import (
    AxisDef,
    BitDef,
    RomDefinition,
    RomDefinitionPack,
    RomIdDef,
    RomSession,
    ScalingDef,
    SwitchStateDef,
    TableDef,
    compare_table_availability,
    compute_compare_counts,
    compute_diff_summary,
    compute_view_matrix,
    copy_selection_tsv,
    copy_table_from_compare,
    format_delta_value,
    read_compare_axis_values,
    read_param_compare_info,
)
from nulz.rom.codec import match_compatible_scaling


def _build_pair_pack() -> tuple[RomDefinitionPack, bytes, bytes]:
    sc_ign_a = ScalingDef(name="deg", units="deg", expression="x", to_raw="x", format="0.0")
    sc_ign_b = ScalingDef(
        name="deg_half", units="deg", expression="x*0.5", to_raw="x*2", format="0.0"
    )
    sc_ratio = ScalingDef(
        name="ratio", units="ratio", expression="x*0.01", to_raw="x*100", format="0.00"
    )
    sc_ratio_cand = ScalingDef(
        name="ratio_cand",
        units="ratio [cand]",
        expression="x*0.01",
        to_raw="x*100",
        format="0.00",
    )
    sc_rpm = ScalingDef(name="rpm", units="RPM", expression="x*50", to_raw="x/50", format="0")
    sc_x = ScalingDef(name="x", units="RPM", expression="x*100", to_raw="x/100", format="0")

    def_a = RomDefinition(
        rom_id=RomIdDef("CMPA", 0, "CMPA", file_size=0x100),
        checksum_layout=None,
        tables=(
            TableDef(
                id="a_ign",
                type="3D",
                name="Main Ignition",
                category="Ignition",
                description="",
                address=0x10,
                storage_type="uint8",
                endian="big",
                size_x=2,
                size_y=2,
                scaling=sc_ign_a,
                scalings=(sc_ign_a,),
                x_axis=AxisDef(
                    name="RPM",
                    kind="rom",
                    length=2,
                    address=0x18,
                    storage_type="uint8",
                    endian="big",
                    scaling=sc_x,
                    static_values=(),
                    scalings=(sc_x,),
                ),
            ),
            TableDef(
                id="a_ratio",
                type="2D",
                name="Torque Ratio",
                category="Torque",
                description="",
                address=0x20,
                storage_type="uint16",
                endian="big",
                size_x=3,
                size_y=1,
                scaling=sc_ratio,
                scalings=(sc_ratio,),
                x_axis=AxisDef(
                    name="RPM",
                    kind="rom",
                    length=3,
                    address=0x28,
                    storage_type="uint8",
                    endian="big",
                    scaling=sc_x,
                    static_values=(),
                    scalings=(sc_x,),
                ),
            ),
            TableDef(
                id="a_rev",
                type="1D",
                name="Rev Limit",
                category="Limiters",
                description="",
                address=0x30,
                storage_type="uint8",
                endian="big",
                size_x=1,
                size_y=1,
                scaling=sc_rpm,
                scalings=(sc_rpm,),
            ),
            TableDef(
                id="a_sw",
                type="Switch",
                name="Cruise Switch",
                category="Switches",
                description="",
                address=0x34,
                storage_type="uint8",
                endian="big",
                size_x=1,
                size_y=1,
                states=(SwitchStateDef("Off", b"\x00"), SwitchStateDef("On", b"\x01")),
            ),
            TableDef(
                id="a_bw",
                type="BitwiseSwitch",
                name="DTC Mask",
                category="DTC",
                description="",
                address=0x38,
                storage_type="uint8",
                endian="big",
                size_x=1,
                size_y=1,
                bits=(
                    BitDef("P0001", 0),
                    BitDef("P0002", 1),
                    BitDef("P0003", 2),
                    BitDef("P0004", 3),
                ),
            ),
            TableDef(
                id="a_only",
                type="1D",
                name="Primary Only Scalar",
                category="Misc",
                description="",
                address=0x3C,
                storage_type="uint8",
                endian="big",
                size_x=1,
                size_y=1,
                scaling=sc_rpm,
                scalings=(sc_rpm,),
            ),
        ),
    )

    def_b = RomDefinition(
        rom_id=RomIdDef("CMPB", 0, "CMPB", file_size=0x100),
        checksum_layout=None,
        tables=(
            TableDef(
                id="b_ign",
                type="3D",
                name="Main Ignition",
                category="Ignition",
                description="",
                address=0x80,
                storage_type="uint8",
                endian="big",
                size_x=2,
                size_y=2,
                scaling=sc_ign_b,
                scalings=(sc_ign_b,),
                x_axis=AxisDef(
                    name="RPM",
                    kind="rom",
                    length=2,
                    address=0x88,
                    storage_type="uint8",
                    endian="big",
                    scaling=sc_x,
                    static_values=(),
                    scalings=(sc_x,),
                ),
            ),
            TableDef(
                id="b_ratio",
                type="2D",
                name="Torque Ratio",
                category="Torque",
                description="",
                address=0x90,
                storage_type="uint16",
                endian="big",
                size_x=3,
                size_y=1,
                scaling=sc_ratio_cand,
                scalings=(sc_ratio_cand,),
                x_axis=AxisDef(
                    name="RPM",
                    kind="rom",
                    length=3,
                    address=0x98,
                    storage_type="uint8",
                    endian="big",
                    scaling=sc_x,
                    static_values=(),
                    scalings=(sc_x,),
                ),
            ),
            TableDef(
                id="b_rev",
                type="1D",
                name="Rev Limit",
                category="Limiters",
                description="",
                address=0xA0,
                storage_type="uint8",
                endian="big",
                size_x=1,
                size_y=1,
                scaling=sc_rpm,
                scalings=(sc_rpm,),
            ),
            TableDef(
                id="b_sw",
                type="Switch",
                name="Cruise Switch",
                category="Switches",
                description="",
                address=0xA4,
                storage_type="uint8",
                endian="big",
                size_x=1,
                size_y=1,
                states=(SwitchStateDef("Off", b"\x00"), SwitchStateDef("On", b"\x01")),
            ),
            TableDef(
                id="b_bw",
                type="BitwiseSwitch",
                name="DTC Mask",
                category="DTC",
                description="",
                address=0xA8,
                storage_type="uint8",
                endian="big",
                size_x=1,
                size_y=1,
                bits=(
                    BitDef("P0001", 0),
                    BitDef("P0002", 1),
                    BitDef("P0003", 2),
                    BitDef("P0004", 3),
                ),
            ),
        ),
    )
    pack = RomDefinitionPack(schema_version=1, roms=(def_a, def_b), source_path=None)

    buf_a = bytearray(0x100)
    buf_a[0:4] = b"CMPA"
    buf_a[0x10:0x14] = bytes([10, 12, 14, 16])
    buf_a[0x18:0x1A] = bytes([10, 20])
    struct.pack_into(">3H", buf_a, 0x20, 100, 200, 300)
    buf_a[0x28:0x2B] = bytes([10, 20, 30])
    buf_a[0x30] = 136  # 6800 RPM
    buf_a[0x34] = 0x00  # Off
    buf_a[0x38] = 0x03  # P0001 + P0002 ON
    buf_a[0x3C] = 100

    buf_b = bytearray(0x100)
    buf_b[0:4] = b"CMPB"
    # Different addresses + x*0.5 scaling -> 10, 12, 14, 16 deg (identical to CMPA!)
    buf_b[0x80:0x84] = bytes([20, 24, 28, 32])
    # Different X axis on Main Ignition (1500, 2500 vs 1000, 2000)!
    buf_b[0x88:0x8A] = bytes([15, 25])
    # Ratio differs (1.00, 2.50, 3.00 vs 1.00, 2.00, 3.00) with "ratio [cand]" unit!
    struct.pack_into(">3H", buf_b, 0x90, 100, 250, 300)
    buf_b[0x98:0x9B] = bytes([10, 20, 30])
    buf_b[0xA0] = 144  # 7200 RPM (-400 delta)
    buf_b[0xA4] = 0x01  # On
    buf_b[0xA8] = 0x05  # P0001 + P0003 ON -> 2 bits differ (P0002, P0003)

    return pack, bytes(buf_a), bytes(buf_b)


def test_load_compare_auto_resolves_cross_rom_definition(tmp_path: Path) -> None:
    pack, raw_a, raw_b = _build_pair_pack()
    p_a = tmp_path / "cmp_a.bin"
    p_b = tmp_path / "cmp_b.bin"
    p_unk = tmp_path / "unknown.bin"
    p_a.write_bytes(raw_a)
    p_b.write_bytes(raw_b)
    p_unk.write_bytes(b"UNKN" + bytes(0xFC))

    sess = RomSession.open_image(p_a, pack)
    notes = sess.load_compare(p_b, pack=pack)
    assert notes == []
    assert sess.compare_session is not None
    assert sess.compare_session.definition.rom_id.xmlid == "CMPB"
    assert sess.compare_bytes is None
    assert "CMPB" in sess.compare_label

    # Main Ignition cells match despite different addresses & scaling, only X axis differs.
    assert compute_view_matrix(sess, "a_ign", "delta") == [[0.0, 0.0], [0.0, 0.0]]
    assert read_compare_axis_values(sess, "a_ign", "x") == (1500.0, 2500.0)

    # Torque Ratio matches across "ratio" vs "ratio [cand]".
    assert compute_view_matrix(sess, "a_ratio", "delta") == [[0.0, -0.5, 0.0]]

    diffs = {d.table_id: d for d in compute_diff_summary(sess, against="compare")}
    assert "a_ign" in diffs
    assert diffs["a_ign"].changed_cells == 0
    assert diffs["a_ign"].changed_axes == ("x",)
    assert diffs["a_ratio"].changed_cells == 1
    assert diffs["a_rev"].changed_cells == 1
    assert diffs["a_sw"].changed_cells == 1
    assert diffs["a_bw"].changed_cells == 2
    assert diffs["a_bw"].total_cells == 4
    assert "a_only" not in diffs

    # Unavailable table reason is reported cleanly.
    ok_only, reason_only = compare_table_availability(sess, "a_only")
    assert not ok_only
    assert "CMPB" in reason_only

    # Compare counts cache matches diff summary.
    counts = compute_compare_counts(sess)
    assert counts["a_ign"] == 1  # axis-only diff
    assert counts["a_ratio"] == 1
    assert counts["a_bw"] == 2

    # Unknown ROM ID falls back to raw compare_bytes with a descriptive note.
    unk_notes = sess.load_compare(p_unk, pack=pack)
    assert sess.compare_session is None
    assert sess.compare_bytes is not None
    assert any("does not match primary ROM ID" in n for n in unk_notes)


def test_same_rom_bitwise_and_axis_diff_and_copy_from_compare(tmp_path: Path) -> None:
    pack, raw_a, _raw_b = _build_pair_pack()
    raw_a2 = bytearray(raw_a)
    raw_a2[0x18] = 12  # X axis breakpoint changed on Main Ignition (1200 vs 1000)
    raw_a2[0x38] = 0x0C  # BitwiseSwitch: all 4 bits flipped (0x03 -> 0x0C)
    p_a = tmp_path / "a.bin"
    p_a2 = tmp_path / "a2.bin"
    p_a.write_bytes(raw_a)
    p_a2.write_bytes(bytes(raw_a2))

    sess = RomSession.open_image(p_a, pack)
    assert sess.load_compare(p_a2, pack=pack) == []
    assert sess.compare_session is None
    assert sess.compare_bytes is not None

    diffs = {d.table_id: d for d in compute_diff_summary(sess, against="compare")}
    assert diffs["a_ign"].changed_cells == 0
    assert diffs["a_ign"].changed_axes == ("x",)
    assert diffs["a_bw"].changed_cells == 4
    assert diffs["a_bw"].total_cells == 4

    # Copy from same-ROM compare_bytes copies axes and bitwise bits cleanly.
    res_ign = copy_table_from_compare(sess, "a_ign", copy_axes=True)
    assert res_ign.axes_copied == ("x",)
    assert sess.read_axis_values("a_ign", "x") == [1200.0, 2000.0]

    res_bw = copy_table_from_compare(sess, "a_bw")
    assert res_bw.cells_copied == 4
    assert sess.read_bitwise_state("a_bw") == {
        "P0001": False,
        "P0002": False,
        "P0003": True,
        "P0004": True,
    }


def test_match_compatible_scaling_qualifiers_and_strict_rejections() -> None:
    sc_ratio = ScalingDef(name="r", units="ratio", expression="x", to_raw="x", format="0.00")
    sc_cand = ScalingDef(
        name="rc", units="ratio [cand]", expression="x*0.5", to_raw="x*2", format="0.00"
    )
    sc_est = ScalingDef(
        name="re", units="ratio [est]", expression="x*0.25", to_raw="x*4", format="0.00"
    )
    sc_kpa = ScalingDef(name="kpa", units="kPa", expression="x", to_raw="x", format="0.0")
    sc_kpa_abs = ScalingDef(name="kabs", units="kPa [abs]", expression="x", to_raw="x")
    sc_kpa_gauge = ScalingDef(name="kgauge", units="kPa [gauge]", expression="x", to_raw="x")
    sc_afr_b1 = ScalingDef(name="b1", units="AFR [bank1]", expression="x", to_raw="x")
    sc_afr_b2 = ScalingDef(name="b2", units="AFR [bank2]", expression="x", to_raw="x")
    sc_psi = ScalingDef(name="psi", units="psi", expression="x*0.145", to_raw="x/0.145")
    sc_pct_df = ScalingDef(name="pdf", units="%", expression="x/255", to_raw="x*255", format="0.0%")
    sc_pct_100 = ScalingDef(
        name="p100", units="% [cand]", expression="x*100/255", to_raw="x*255/100", format="0.0"
    )

    assert match_compatible_scaling((sc_cand,), sc_cand, sc_ratio) == sc_cand
    assert match_compatible_scaling((sc_ratio,), sc_ratio, sc_cand) == sc_ratio
    assert match_compatible_scaling((sc_cand, sc_ratio), sc_cand, sc_est) == sc_ratio
    assert match_compatible_scaling((sc_kpa_gauge,), sc_kpa_gauge, sc_kpa_abs) is None
    assert match_compatible_scaling((sc_afr_b2,), sc_afr_b2, sc_afr_b1) is None
    assert match_compatible_scaling((sc_psi,), sc_psi, sc_kpa) is None
    assert match_compatible_scaling((sc_pct_100,), sc_pct_100, sc_pct_df) is None


def test_format_delta_value_no_scientific_notation() -> None:
    sc_int = ScalingDef(units="RPM", expression="x", to_raw="x", format="0")
    sc_dec1 = ScalingDef(units="deg", expression="x", to_raw="x", format="0.0")
    sc_dec2 = ScalingDef(units="AFR", expression="x", to_raw="x", format="0.00")
    sc_pct = ScalingDef(units="Duty", expression="x/255", to_raw="x*255", format="0.0%")

    assert format_delta_value(125.0, sc_int) == "+125"
    assert format_delta_value(3400.0, sc_int) == "+3400"
    assert format_delta_value(-810000.0, sc_int) == "-810000"
    assert format_delta_value(0.0, sc_int) == "0"
    for tiny in (1e-4, -1e-4, 1e-7, -1e-7):
        assert format_delta_value(tiny, sc_int) == "0"
    assert format_delta_value(1e-7, sc_dec1) == "0.0"
    assert format_delta_value(-1e-7, sc_dec1) == "0.0"
    assert format_delta_value(1e-7, sc_dec2) == "0.00"
    assert format_delta_value(-1e-7, sc_dec2) == "0.00"
    assert format_delta_value(1e-4, sc_dec2) == "+0.0001"
    assert format_delta_value(-1e-4, sc_dec2) == "-0.0001"
    assert format_delta_value(1e-4, sc_dec2, mode="pct_diff") == "0.0%"
    assert format_delta_value(-1e-4, sc_dec2, mode="pct_diff") == "0.0%"
    assert format_delta_value(12.5, sc_dec1) == "+12.5"
    assert format_delta_value(-0.004, sc_dec1) == "-0.004"
    assert format_delta_value(0.125, sc_pct) == "+12.5%"
    assert format_delta_value(15.24, sc_dec2, mode="pct_diff") == "+15.2%"
    assert format_delta_value(1250.0, sc_dec2, mode="pct_diff") == "+1250%"
    assert format_delta_value(None, sc_dec1) == "--"
    for sample in (100.0, 1234.5, -999999.0):
        txt = format_delta_value(sample, sc_dec1)
        assert "e+" not in txt.lower() and "e-" not in txt.lower()


def test_read_param_compare_info_and_view_tsv_copy(tmp_path: Path) -> None:
    pack, raw_a, raw_b = _build_pair_pack()
    p_a = tmp_path / "a.bin"
    p_b = tmp_path / "b.bin"
    p_a.write_bytes(raw_a)
    p_b.write_bytes(raw_b)

    sess = RomSession.open_image(p_a, pack)
    sess.load_compare(p_b, pack=pack)

    rev_info = read_param_compare_info(sess, "a_rev")
    assert rev_info.available and rev_info.differs
    assert rev_info.compare_display == "7200"
    assert rev_info.delta_display == "-400"

    sw_info = read_param_compare_info(sess, "a_sw")
    assert sw_info.available and sw_info.differs
    assert sw_info.compare_state == "On"

    bw_info = read_param_compare_info(sess, "a_bw")
    assert bw_info.available and bw_info.differs
    assert bw_info.differing_bits == frozenset({"P0002", "P0003"})

    only_info = read_param_compare_info(sess, "a_only")
    assert not only_info.available

    tsv_delta = copy_selection_tsv(sess, "a_ratio", [(0, 0), (0, 1), (0, 2)], mode="delta")
    assert tsv_delta == "0.00\t-0.50\t0.00"


def test_flash_compare_rom_respects_protected_prefix_bytes() -> None:
    ecu_img = bytearray(b"\x11" * 0x2000)
    target_img = bytearray(ecu_img)
    # Differ ONLY inside protected bootloader prefix [0, 0x1000).
    target_img[0x0010] ^= 0xFF

    class _FakeProtectedProvider:
        provider_id = "test.protected_flash"
        display_name = "Test Protected Flash"
        supported_ecus = ("TEST_ECU",)

        def capabilities(self) -> FlashCapabilities:
            return FlashCapabilities(
                supports_read=True,
                supports_verify=True,
                supports_write=True,
                supports_block_write=True,
                block_size=0x1000,
                protected_prefix_bytes=0x1000,
            )

        def read_rom(self, connection, *, on_progress=None) -> bytes:
            del connection
            if on_progress is not None:
                on_progress(len(ecu_img), len(ecu_img))
            return bytes(ecu_img)

        def write_rom(self, connection, image, *, confirmed=False, on_progress=None) -> FlashResult:
            del connection, image, confirmed, on_progress
            return FlashResult(ok=True, detail="noop")

        def verify_rom(self, connection, image) -> FlashResult:
            del connection, image
            return FlashResult(ok=True, detail="noop")

    fsm = FlashStateMachine()
    out_exact = fsm.compare_rom(_FakeProtectedProvider(), None, bytes(ecu_img))
    assert out_exact.ok
    assert out_exact.compare_report is not None
    assert out_exact.compare_report.identical is True
    assert "byte-identical" in out_exact.detail

    out = fsm.compare_rom(_FakeProtectedProvider(), None, bytes(target_img))
    assert out.ok
    assert out.compare_report is not None
    assert out.compare_report.identical is True
    assert out.compare_report.differing_bytes == 0
    assert out.compare_report.differing_blocks == ()
    assert "Writable flash [0x1000..end] is identical" in out.detail
    assert "byte-identical" not in out.detail

    # Now modify a writable calibration byte >= 0x1000 -> must report diff in block 1 only.
    target_img[0x1020] ^= 0x01
    out2 = fsm.compare_rom(_FakeProtectedProvider(), None, bytes(target_img))
    assert out2.ok
    assert out2.compare_report is not None
    assert out2.compare_report.identical is False
    assert out2.compare_report.differing_bytes == 1
    assert out2.compare_report.differing_blocks == (1,)
    assert "1 byte(s) differ across 1 erase block(s): 1" in out2.detail

    # Edge cases of format_compare_summary when identical=True with mismatched SHA-256.
    from nulz.flashing.rom_ops import compare_rom_images, format_compare_summary

    short_report = compare_rom_images(
        bytes(ecu_img[:0x800]),
        bytes(target_img[:0x800]),
        block_size=0x1000,
        ignore_prefix_bytes=0x1000,
    )
    assert short_report.identical is True
    assert short_report.ecu_sha256 != short_report.image_sha256
    assert "entire image falls within immutable low-ROM < 0x1000" in format_compare_summary(
        short_report, protected_prefix_bytes=0x1000
    )
    zero_prefix_msg = format_compare_summary(out.compare_report, protected_prefix_bytes=0)
    assert "byte-identical" not in zero_prefix_msg
    assert "ignored prefix" in zero_prefix_msg
    with pytest.raises(ValueError):
        copy_table_from_compare(
            RomSession(
                RomDefinition(RomIdDef("X", 0, "X", file_size=16), None, ()),
                b"X" + bytes(15),
            ),
            "missing",
        )


def test_headless_bridge_cross_rom_load_and_clear_compare(tmp_path: Path) -> None:
    pack, raw_a, raw_b = _build_pair_pack()
    p_a = tmp_path / "a.bin"
    p_b = tmp_path / "b.bin"
    p_a.write_bytes(raw_a)
    p_b.write_bytes(raw_b)

    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    bridge = HeadlessWorkbenchBridge(ctrl)
    bridge._rom_pack = pack
    sess = bridge.open_rom(p_a)
    notes = bridge.load_compare_rom(p_b)
    assert notes == []
    assert sess.compare_session is not None
    assert sess.compare_session.definition.rom_id.xmlid == "CMPB"
    assert sess.compare_bytes is None

    bridge.set_rom_compare_view("compare")
    assert bridge.ui_focus().rom_compare_view == "compare"
    bridge.clear_compare_rom()
    assert not sess.has_compare
    assert bridge.ui_focus().rom_compare_view == "current"


def test_incompatible_units_with_different_axes_excluded_from_diff_and_counts() -> None:
    sc_psi = ScalingDef(name="psi", units="psi", expression="x", to_raw="x", format="0.0")
    sc_kpa = ScalingDef(name="kpa", units="kPa", expression="x", to_raw="x", format="0.0")
    sc_rpm = ScalingDef(name="rpm", units="RPM", expression="x*100", to_raw="x/100", format="0")
    def_a = RomDefinition(
        rom_id=RomIdDef("INCA", 0, "INCA", file_size=64),
        checksum_layout=None,
        tables=(
            TableDef(
                id="boost_a",
                type="2D",
                name="Boost",
                category="Boost",
                description="",
                address=0x10,
                storage_type="uint8",
                endian="big",
                size_x=2,
                size_y=1,
                scaling=sc_psi,
                scalings=(sc_psi,),
                x_axis=AxisDef(
                    name="RPM",
                    kind="rom",
                    length=2,
                    address=0x18,
                    storage_type="uint8",
                    endian="big",
                    scaling=sc_rpm,
                    static_values=(),
                    scalings=(sc_rpm,),
                ),
            ),
        ),
    )
    def_b = RomDefinition(
        rom_id=RomIdDef("INCB", 0, "INCB", file_size=64),
        checksum_layout=None,
        tables=(
            TableDef(
                id="boost_b",
                type="2D",
                name="Boost",
                category="Boost",
                description="",
                address=0x20,
                storage_type="uint8",
                endian="big",
                size_x=2,
                size_y=1,
                scaling=sc_kpa,
                scalings=(sc_kpa,),
                x_axis=AxisDef(
                    name="RPM",
                    kind="rom",
                    length=2,
                    address=0x28,
                    storage_type="uint8",
                    endian="big",
                    scaling=sc_rpm,
                    static_values=(),
                    scalings=(sc_rpm,),
                ),
            ),
        ),
    )
    buf_a = bytearray(64)
    buf_a[0:4] = b"INCA"
    buf_a[0x10:0x12] = bytes([10, 20])
    buf_a[0x18:0x1A] = bytes([10, 20])
    buf_b = bytearray(64)
    buf_b[0:4] = b"INCB"
    buf_b[0x20:0x22] = bytes([70, 140])
    buf_b[0x28:0x2A] = bytes([15, 25])  # Differing X axis!

    sa = RomSession(def_a, bytes(buf_a))
    sb = RomSession(def_b, bytes(buf_b))
    sa.set_compare_session(sb, label="INCB")

    avail, reason = compare_table_availability(sa, "boost_a")
    assert not avail
    assert "Incompatible units" in reason
    assert compute_diff_summary(sa, against="compare") == []
    assert compute_compare_counts(sa) == {}


def test_same_rom_bitwise_mirror_divergence_in_diff_and_param_info(tmp_path: Path) -> None:
    tbl = TableDef(
        id="bw_mir",
        type="BitwiseSwitch",
        name="Mirrored DTC",
        category="DTC",
        description="",
        address=0x10,
        mirrors=(0x14,),
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        bits=(BitDef("P0001", 0), BitDef("P0002", 1)),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef("MIRA", 0, "MIRA", file_size=32),
        checksum_layout=None,
        tables=(tbl,),
    )
    base = bytearray(32)
    base[0:4] = b"MIRA"
    base[0x10] = 0x01
    base[0x14] = 0x01

    # Differ ONLY on mirror byte named bit 1.
    cmp_mirror_diff = bytearray(base)
    cmp_mirror_diff[0x14] = 0x03
    p_mirror = tmp_path / "mirror_diff.bin"
    p_mirror.write_bytes(bytes(cmp_mirror_diff))

    sess = RomSession(rom_def, bytes(base))
    sess.load_compare(p_mirror)
    diffs = compute_diff_summary(sess, against="compare")
    assert len(diffs) == 1
    assert diffs[0].changed_cells == 1
    assert diffs[0].total_cells == 2

    info = read_param_compare_info(sess, "bw_mir")
    assert info.available is True
    assert info.differs is True
    assert info.compare_display == "Mirror diff"

    # Differ ONLY on unnamed high bit (0x80) -> ignored by both diff summary and param info.
    cmp_unnamed = bytearray(base)
    cmp_unnamed[0x10] = 0x81
    cmp_unnamed[0x14] = 0x81
    p_unnamed = tmp_path / "unnamed_only.bin"
    p_unnamed.write_bytes(bytes(cmp_unnamed))
    sess.load_compare(p_unnamed)
    assert compute_diff_summary(sess, against="compare") == []
    info_unnamed = read_param_compare_info(sess, "bw_mir")
    assert info_unnamed.available is True
    assert info_unnamed.differs is False
