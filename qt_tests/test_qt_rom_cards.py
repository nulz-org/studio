"""Offscreen PySide6 tests for ROM widget card hardening and multi-ROM UX parity."""

from __future__ import annotations

import json
import struct
import time
from dataclasses import replace as dc_replace
from typing import TYPE_CHECKING

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QCloseEvent, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QCheckBox, QLabel, QMessageBox, QPushButton

from nulz import cli
from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.dialogs import (
    AxisSetupDialog,
    PclinkMathDialog,
    RomDiffSummaryDialog,
    RomInfoDialog,
    TablePropertiesDialog,
)
from nulz.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
from nulz.qt_ui.shell import DashboardMainWindow
from qt_tests._qt_rom_helpers import ensure_qapp, render_to_image

if TYPE_CHECKING:
    from nulz.qt_ui.rom.plugin import RomWorkbenchPlugin


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qapp(["pytest-qt-rom-cards"])


def test_rom_ui_hardening_empty_switch_unknown_combo_hex_axis_and_checksum_btn(qt_app, tmp_path):
    xml_path = tmp_path / "hardening.xml"
    xml_path.write_text(
        """<roms>
  <rom>
    <romid>
      <xmlid>HRD1</xmlid>
      <internalidaddress>0</internalidaddress>
      <internalidstring>HRD1</internalidstring>
      <filesize>128</filesize>
    </romid>
    <table name="EmptySw" type="Switch" storageaddress="0x10"/>
    <table name="ComboSw" type="Switch" storageaddress="0x14" storagetype="uint8">
      <state name="Mode Alpha Long" data="01"/>
      <state name="Mode Beta Long" data="02"/>
      <state name="Mode Gamma Long" data="03"/>
    </table>
    <table name="HexAxis2D" type="2D" storageaddress="0x20"
           storagetype="float" endian="big" sizey="3">
      <scaling units="v" expression="x" to_byte="x" format="0.00"/>
      <table name="HexX" type="Y Axis" storageaddress="0x40" storagetype="uint8" sizey="3">
        <scaling units="hex" expression="x" to_byte="x" format="hex"/>
      </table>
    </table>
  </rom>
</roms>""",
        encoding="utf-8",
    )
    bin_path = tmp_path / "hrd1.bin"
    raw = bytearray(128)
    raw[0:4] = b"HRD1"
    raw[0x10] = 0x5A
    raw[0x14] = 0xFF  # unknown switch state!
    struct.pack_into(">3f", raw, 0x20, 1.0, float("nan"), 3.0)
    raw[0x40:0x43] = bytes([0x10, 0x20, 0x30])
    bin_path.write_bytes(bytes(raw))

    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        plugin = install_rom_plugin(window)
        plugin.load_definition_pack(xml_path, persist=False)
        session = plugin.open_rom(bin_path, persist=False)

        # RomParamsWidgetCard handles empty bloblist Switch + unknown combo state cleanly.
        pspec = plugin.open_params_widget()
        assert pspec is not None
        qt_app.processEvents()
        pcard = window.workspace_area.canvas._cards[pspec.id]
        assert isinstance(pcard, RomParamsWidgetCard)
        assert not render_to_image(pcard).isNull()
        combo_tbl = session.definition.table_by_name("ComboSw")
        assert combo_tbl is not None
        combo = pcard._row_refs[combo_tbl.id]["combo"]
        assert combo.currentData() is None
        assert "unknown" in combo.currentText().lower()

        # AxisSetupDialog saves edited hex axis breakpoint cleanly.
        hex_tbl = session.definition.table_by_name("HexAxis2D")
        assert hex_tbl is not None
        ax_dlg = AxisSetupDialog(
            session, plugin.tracker, hex_tbl.id, window.controller.catalog, parent=window
        )
        ax_dlg.unlock_edit_check.setChecked(True)
        assert ax_dlg.x_table is not None
        hex_cell = ax_dlg.x_table.item(1, 1)
        assert hex_cell is not None
        hex_cell.setText("0x25")
        ax_dlg._save_and_accept()
        assert session.read_axis_values(hex_tbl.id, "x") == [16.0, 37.0, 48.0]

        # RomInfoDialog disables Verify Export Preview when checksum_layout is None.
        info_dlg = RomInfoDialog(session, parent=window)
        verify_btns = [
            b for b in info_dlg.findChildren(QPushButton) if b.text() == "Verify Export Preview"
        ]
        assert len(verify_btns) == 1 and not verify_btns[0].isEnabled()
        info_dlg.close()

        # Round-2 Qt hardening: negative scalar Enter does not double-subtract, PclinkMathDialog
        # prefixes negative values with '=', and 2D curve survives short compare ROM.
        neg_xml = tmp_path / "neg_ro.xml"
        neg_xml.write_text(
            """<roms>
              <rom>
                <romid>
                  <xmlid>NEG1</xmlid>
                  <internalidaddress>0</internalidaddress>
                  <internalidstring>NEG1</internalidstring>
                </romid>
                <table name="NegScalar" type="1D" category="Fueling - A/F Learning"
                       storageaddress="0x10" storagetype="int8">
                  <scaling units="deg" expression="x" to_byte="x" format="0"/>
                </table>
                <table name="High2D" type="2D" category="Fueling - A/F Learning"
                       storageaddress="0x60" storagetype="uint8" sizex="3">
                  <scaling units="raw" expression="x" to_byte="x" format="0"/>
                </table>
              </rom>
            </roms>""",
            encoding="utf-8",
        )
        neg_bin = tmp_path / "neg1.bin"
        nbuf = bytearray(128)
        nbuf[0:4] = b"NEG1"
        nbuf[0x10] = (-5) & 0xFF
        nbuf[0x60:0x63] = bytes([10, 20, 30])
        neg_bin.write_bytes(bytes(nbuf))
        short_cmp = tmp_path / "short_cmp.bin"
        short_cmp.write_bytes(bytes(32))

        plugin.load_definition_pack(neg_xml, persist=False, replace_sources=True)
        nsess = plugin.open_rom(neg_bin, persist=False, interactive=False)
        # Tree dock keeps "Fueling - A/F Learning" as one folder instead of splitting on "/".
        top_labels = [
            item.text(0)
            for i in range(plugin.tree_dock.tree.topLevelItemCount())
            if (item := plugin.tree_dock.tree.topLevelItem(i)) is not None
        ]
        assert any("Fueling - A/F Learning" in lbl for lbl in top_labels)

        neg_tbl = nsess.definition.table_by_name("NegScalar")
        assert neg_tbl is not None
        math_dlg = PclinkMathDialog(nsess, neg_tbl.id, [(0, 0)], parent=window)
        assert math_dlg.expr_input.text() == "=-5"
        math_dlg.close()

        npspec = plugin.open_params_widget(category=neg_tbl.category, force_new=True)
        assert npspec is not None
        qt_app.processEvents()
        npcard = window.workspace_area.canvas._cards[npspec.id]
        assert isinstance(npcard, RomParamsWidgetCard)
        neg_edit = npcard._row_refs[neg_tbl.id]["edit"]
        # Pressing Enter without modifying "-5" keeps -5, and typing "-10" assigns -10.
        npcard._commit_scalar(neg_tbl.id, neg_edit)
        assert nsess.read_cell(neg_tbl.id, 0, 0) == -5.0
        neg_edit.setText("-10")
        npcard._commit_scalar(neg_tbl.id, neg_edit)
        assert nsess.read_cell(neg_tbl.id, 0, 0) == -10.0

        # Short compare ROM does not crash 2D curve paintEvent.
        nsess.load_compare(short_cmp)
        high2d = nsess.definition.table_by_name("High2D")
        assert high2d is not None
        spec2 = plugin.open_table_widget(high2d.id, force_new=True)
        assert spec2 is not None
        qt_app.processEvents()
        c2 = window.workspace_area.canvas._cards[spec2.id]
        assert not render_to_image(c2).isNull()

        # Round-3 Qt hardening:
        # (a) Rom2DWidgetCard._clear_stale_meta works on missing table without AttributeError.
        assert isinstance(c2, Rom2DWidgetCard)
        c2.update_spec(
            dc_replace(c2.spec, options={**c2.spec.options, "table_id": "__missing_table__"})
        )
        c2._update_meta()
        assert c2.unit_label.text() == ""

        # (b) clear_compare resets open 2D/3D card compare view back to 'current'.
        c2.update_spec(dc_replace(c2.spec, options={**c2.spec.options, "table_id": high2d.id}))
        plugin.set_compare_view("delta")
        assert c2.table_canvas._view_mode == "delta"
        plugin.clear_compare()
        assert c2.table_canvas._view_mode == "current"

        # (c) QtWorkbenchBridge.open_rom uses plugin.def_manager cleanly and rolls back on failure.
        qt_bridge = QtWorkbenchBridge(window)
        opened = qt_bridge.open_rom(neg_bin, defs_path=neg_xml)
        assert opened.definition.rom_id.xmlid == "NEG1"
        prev_entries = list(plugin.def_manager.entries())
        bad_bin = tmp_path / "unmatched.bin"
        bad_bin.write_bytes(b"\x00" * 16)
        with pytest.raises(ValueError):
            qt_bridge.open_rom(bad_bin, defs_path=neg_xml)
        assert list(plugin.def_manager.entries()) == prev_entries

        # (d) Percent-formatted (0.0%) math/params/axis dialogs + rebuild focus guard.
        pct_xml = tmp_path / "pct.xml"
        pct_xml.write_text(
            """<roms>
              <rom>
                <romid>
                  <xmlid>PCT1</xmlid>
                  <internalidaddress>0</internalidaddress>
                  <internalidstring>PCT1</internalidstring>
                </romid>
                <table name="DutyScalar" type="1D" category="Boost"
                       storageaddress="0x10" storagetype="uint8">
                  <scaling units="Duty" expression="x/255" to_byte="x*255" format="0.0%"/>
                </table>
                <table name="DTCFlag" type="BitwiseSwitch" category="DTC Switches"
                       storageaddress="0x12" storagetype="uint8">
                  <bit position="0" name="P0001"/>
                </table>
                <table name="Pct2D" type="2D" category="Boost"
                       storageaddress="0x20" storagetype="uint8" sizex="3">
                  <scaling units="Duty" expression="x/255" to_byte="x*255" format="0.0%"/>
                  <table name="X" type="X Axis" storageaddress="0x30" storagetype="uint8" sizex="3">
                    <scaling units="Duty" expression="x/255" to_byte="x*255" format="0.0%"/>
                  </table>
                </table>
              </rom>
            </roms>""",
            encoding="utf-8",
        )
        pct_bin_a = tmp_path / "pct_a.bin"
        pct_bin_b = tmp_path / "pct_b.bin"
        pbuf_a = bytearray(64)
        pbuf_a[0:4] = b"PCT1"
        pbuf_a[0x10] = 64  # ~25.1%
        pbuf_a[0x20:0x23] = bytes([64, 128, 192])
        pbuf_a[0x30:0x33] = bytes([0, 128, 255])
        pct_bin_a.write_bytes(bytes(pbuf_a))
        pbuf_b = bytearray(pbuf_a)
        pbuf_b[0x10] = 200
        pct_bin_b.write_bytes(bytes(pbuf_b))

        plugin.load_definition_pack(pct_xml, persist=False, replace_sources=True)
        psess_a = plugin.open_rom(pct_bin_a, persist=False, interactive=False)
        duty_tbl = psess_a.definition.table_by_name("DutyScalar")
        dtc_tbl = psess_a.definition.table_by_name("DTCFlag")
        pct2d_tbl = psess_a.definition.table_by_name("Pct2D")
        assert duty_tbl is not None and dtc_tbl is not None and pct2d_tbl is not None

        # PclinkMathDialog pre-fills plain engineering value without '%'.
        pdlg = PclinkMathDialog(psess_a, duty_tbl.id, [(0, 0)], parent=window)
        assert not pdlg.expr_input.text().endswith("%")
        pdlg.close()

        # AxisSetupDialog round-trips 0.0% breakpoints without failing on '%'.
        ax_dlg = AxisSetupDialog(
            psess_a, plugin.tracker, pct2d_tbl.id, window.controller.catalog, parent=window
        )
        ax_dlg.unlock_edit_check.setChecked(True)
        assert ax_dlg.x_table is not None
        pct_cell = ax_dlg.x_table.item(1, 1)
        assert pct_cell is not None
        pct_cell.setText("40.0%")
        ax_dlg._save_and_accept()
        assert abs(psess_a.read_axis_values(pct2d_tbl.id, "x")[1] - 0.40) < 0.01

        # RomParamsWidgetCard: "30.0%" assigns 0.30 (not +30%), focus_parameter expands DTC,
        # and rebuilding after opening ROM B does NOT write uncommitted ROM A text into ROM B.
        pspec = plugin.open_params_widget(force_new=True)
        assert pspec is not None
        qt_app.processEvents()
        pcard = window.workspace_area.canvas._cards[pspec.id]
        assert isinstance(pcard, RomParamsWidgetCard)
        duty_ed = pcard._row_refs[duty_tbl.id]["edit"]
        duty_ed.setText("30.0%")
        pcard._commit_scalar(duty_tbl.id, duty_ed)
        assert abs(psess_a.read_cell(duty_tbl.id, 0, 0) - 0.30) < 0.01

        pcard.focus_parameter(dtc_tbl.id)
        assert dtc_tbl.id in pcard._row_refs

        # Uncommitted edit on ROM A + open ROM B -> rebuild_list must NOT corrupt ROM B.
        duty_ed_a = pcard._row_refs[duty_tbl.id]["edit"]
        duty_ed_a.setFocus()
        duty_ed_a.setText("99.0%")
        psess_b = plugin.open_rom(pct_bin_b, persist=False, interactive=False)
        pcard.rebuild_list()
        assert psess_b.working[0x10] == 200
    finally:
        window.shutdown()


def test_qt_step0a2_multi_rom_ux_parity(qt_app, tmp_path, monkeypatch):
    """Verify multi-ROM switcher, compare/copy, filters, hex view, units, and close guard."""
    pack_xml = tmp_path / "multi_rom.xml"
    pack_xml.write_text(
        """<roms>
          <rom>
            <romid>
              <xmlid>MRA1</xmlid>
              <internalidaddress>0</internalidaddress>
              <internalidstring>MRA1</internalidstring>
            </romid>
            <table name="Main Ignition" type="3D" category="Ignition" userlevel="1"
                   storageaddress="0x10" storagetype="uint8" sizex="2" sizey="2">
              <scaling name="deg" units="deg" expression="x" to_byte="x" format="%.1f"/>
              <scaling name="deg_x2" units="half-deg" expression="x*2" to_byte="x/2" format="%.1f"/>
              <table name="X" type="X Axis" storageaddress="0x18" storagetype="uint8" sizex="2">
                <scaling name="rpm" units="RPM" expression="x*100" to_byte="x/100" format="%.0f"/>
              </table>
              <table name="Y" type="Y Axis" storageaddress="0x1A" storagetype="uint8" sizey="2">
                <scaling name="load" units="kPa" expression="x" to_byte="x" format="%.0f"/>
                <scaling name="load_psi" units="psi"
                         expression="x*0.145" to_byte="x/0.145" format="%.2f"/>
              </table>
            </table>
            <table name="Idle Curve" type="2D" category="Idle" userlevel="3"
                   storageaddress="0x20" storagetype="uint8" sizex="3">
              <scaling name="rpm" units="RPM" expression="x*50" to_byte="x/50" format="%.0f"/>
              <scaling name="krpm" units="kRPM"
                       expression="x*0.05" to_byte="x/0.05" format="%.2f"/>
              <table name="X" type="X Axis" storageaddress="0x24" storagetype="uint8" sizex="3">
                <scaling name="temp_c" units="C" expression="x" to_byte="x" format="%.0f"/>
              </table>
            </table>
            <table name="Boost Limit" type="1D" category="Limits" userlevel="5"
                   storageaddress="0x2C" storagetype="uint8">
              <scaling name="kpa" units="kPa" expression="x" to_byte="x" format="%.1f"/>
              <scaling name="psi" units="psi"
                       expression="x*0.145" to_byte="x/0.145" format="%.2f"/>
            </table>
          </rom>
          <rom>
            <romid>
              <xmlid>MRB2</xmlid>
              <internalidaddress>0</internalidaddress>
              <internalidstring>MRB2</internalidstring>
            </romid>
            <table name="Main Ignition" type="3D" category="Ignition" userlevel="1"
                   storageaddress="0x40" storagetype="uint8" sizex="2" sizey="2">
              <scaling name="deg_half" units="deg" expression="x*0.5" to_byte="x*2" format="%.1f"/>
              <table name="X" type="X Axis" storageaddress="0x48" storagetype="uint8" sizex="2">
                <scaling name="rpm" units="RPM" expression="x*100" to_byte="x/100" format="%.0f"/>
              </table>
              <table name="Y" type="Y Axis" storageaddress="0x4A" storagetype="uint8" sizey="2">
                <scaling name="load" units="kPa" expression="x" to_byte="x" format="%.0f"/>
              </table>
            </table>
            <table name="Idle Curve" type="2D" category="Idle" userlevel="3"
                   storageaddress="0x50" storagetype="uint8" sizex="3">
              <scaling name="rpm" units="RPM" expression="x*50" to_byte="x/50" format="%.0f"/>
              <table name="X" type="X Axis" storageaddress="0x54" storagetype="uint8" sizex="3">
                <scaling name="temp_c" units="C" expression="x" to_byte="x" format="%.0f"/>
              </table>
            </table>
            <table name="Boost Limit" type="1D" category="Limits" userlevel="5"
                   storageaddress="0x5C" storagetype="uint8">
              <scaling name="kpa" units="kPa" expression="x" to_byte="x" format="%.1f"/>
            </table>
          </rom>
        </roms>""",
        encoding="utf-8",
    )
    bin_a = tmp_path / "mra1.bin"
    bin_b = tmp_path / "mrb2.bin"
    buf_a = bytearray(0x80)
    buf_a[0:4] = b"MRA1"
    buf_a[0x10:0x14] = bytes([10, 12, 14, 16])
    buf_a[0x18:0x1A] = bytes([10, 20])
    buf_a[0x1A:0x1C] = bytes([50, 100])
    buf_a[0x20:0x23] = bytes([14, 16, 18])
    buf_a[0x24:0x27] = bytes([20, 60, 90])
    buf_a[0x2C] = 100
    bin_a.write_bytes(bytes(buf_a))

    buf_b = bytearray(0x80)
    buf_b[0:4] = b"MRB2"
    buf_b[0x40:0x44] = bytes([26, 30, 34, 38])  # x*0.5 -> 13, 15, 17, 19 deg
    buf_b[0x48:0x4A] = bytes([10, 20])
    buf_b[0x4A:0x4C] = bytes([50, 100])
    buf_b[0x50:0x53] = bytes([18, 20, 22])
    buf_b[0x54:0x57] = bytes([25, 65, 95])
    buf_b[0x5C] = 150
    bin_b.write_bytes(bytes(buf_b))

    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        plugin: RomWorkbenchPlugin = install_rom_plugin(window)
        plugin.load_definition_pack(pack_xml, persist=False, replace_sources=True)
        sess_a = plugin.open_rom(bin_a, persist=False, interactive=False)
        sid_a = plugin.session_manager.active_session_id
        sess_b = plugin.open_rom(bin_b, persist=False, interactive=False)
        sid_b = plugin.session_manager.active_session_id
        assert sid_a is not None and sid_b is not None and sid_a != sid_b
        assert len(plugin.session_manager) == 2
        assert plugin.tree_dock.rom_selector.count() == 2

        # Switch active ROM via tree_dock rom_selector.
        idx_a = plugin.tree_dock.rom_selector.findData(sid_a)
        assert idx_a >= 0
        plugin.tree_dock.rom_selector.setCurrentIndex(idx_a)
        qt_app.processEvents()
        assert plugin.session is sess_a
        assert plugin.tree_dock.rom_id_badge.text() == "MRA1"

        # User Level filter (L1 hides L3 and L5; L3 shows L1+L3; L5 shows all).
        ign_a = sess_a.definition.table_by_name("Main Ignition")
        idle_a = sess_a.definition.table_by_name("Idle Curve")
        boost_a = sess_a.definition.table_by_name("Boost Limit")
        assert ign_a is not None and idle_a is not None and boost_a is not None

        plugin.tree_dock.set_max_user_level(1)
        assert ign_a.id in plugin.tree_dock._table_items
        assert idle_a.id not in plugin.tree_dock._table_items
        assert boost_a.id not in plugin.tree_dock._table_items
        plugin.tree_dock.set_max_user_level(5)
        assert boost_a.id in plugin.tree_dock._table_items

        # Cross-ROM compare against open ROM B + Diff Summary dialog.
        plugin.compare_with_open_rom(sid_b)
        assert sess_a.has_compare
        plugin.set_compare_view("delta")
        diff_dlg = RomDiffSummaryDialog(sess_a, parent=window)
        assert diff_dlg.against_combo.count() == 2
        assert diff_dlg.against_combo.currentData() == "compare"
        assert diff_dlg.table.rowCount() >= 3
        diff_dlg.close()

        # Cross-ROM copy of Main Ignition from MRB2 into MRA1 (different address & scaling).
        copy_res = plugin.copy_table_from_open_rom(sid_b, ign_a.id)
        assert copy_res.cells_copied == 4
        assert sess_a.read_table_matrix(ign_a.id) == [[13.0, 15.0], [17.0, 19.0]]
        assert sess_a.is_dirty
        assert plugin.tree_dock.rom_selector.itemText(idx_a).endswith("*")

        # Modified Only filter shows only modified tables.
        plugin.tree_dock.modified_only_btn.setChecked(True)
        assert ign_a.id in plugin.tree_dock._table_items
        assert idle_a.id not in plugin.tree_dock._table_items
        plugin.tree_dock.modified_only_btn.setChecked(False)

        # Table Properties & Raw Hex inspector (including modified '*' marker and compare source).
        prop_dlg = TablePropertiesDialog(sess_a, ign_a.id, parent=window)
        assert any("0x000010" in lbl.text() for lbl in prop_dlg.findChildren(QLabel))
        assert "*" in prop_dlg.hex_view.toPlainText()
        cmp_src_idx = prop_dlg.source_combo.findData("compare")
        assert cmp_src_idx >= 0
        prop_dlg.source_combo.setCurrentIndex(cmp_src_idx)
        assert "0x000040" in prop_dlg.region_combo.currentText()
        assert "000040" in prop_dlg.hex_view.toPlainText()
        prop_dlg.close()

        # RomDiffSummaryDialog disables Revert Table on unmodified rows in Compare mode.
        diff_dlg2 = RomDiffSummaryDialog(sess_a, parent=window)
        diff_dlg2.against_combo.setCurrentIndex(1)
        idle_row = next(
            (i for i, r in enumerate(diff_dlg2._rows) if r.table_id == idle_a.id),
            -1,
        )
        assert idle_row >= 0
        diff_dlg2.table.setCurrentCell(idle_row, 0)
        assert not diff_dlg2.revert_table_btn.isEnabled()
        diff_dlg2.close()

        # QtWorkbenchBridge.open_rom reuses existing open session for same path.
        qbridge = QtWorkbenchBridge(window)
        qbridge.open_rom(bin_a)
        qbridge.open_rom(bin_a)
        assert len(plugin.session_manager) == 2

        # RomParamsWidgetCard clears active inspector when filter matches nothing.
        sp_empty = plugin.open_params_widget(force_new=True)
        assert sp_empty is not None
        qt_app.processEvents()
        cp_empty = window.workspace_area.canvas._cards[sp_empty.id]
        assert isinstance(cp_empty, RomParamsWidgetCard)
        cp_empty.search_input.setText("__no_such_parameter_xyz__")
        assert cp_empty._active_tid is None
        assert cp_empty.inspector_label.text() == ""
        cp_empty.search_input.setText("")

        # RomInfoDialog shows clear manual-override warning when no checksum provider is bound.
        info_dlg = RomInfoDialog(sess_a, parent=window)
        assert not info_dlg.verify_btn.isEnabled()
        assert "manual override" in info_dlg.cs_status.text().lower()
        info_dlg.close()

        # Per-table unit switchers on 3D, 2D, and 1D Params cards (Metric / Imperial / Raw).
        s3 = plugin.open_table_widget(ign_a.id, force_new=True)
        s2 = plugin.open_table_widget(idle_a.id, force_new=True)
        sp = plugin.open_params_widget(force_new=True)
        assert s3 is not None and s2 is not None and sp is not None
        qt_app.processEvents()
        c3 = window.workspace_area.canvas._cards[s3.id]
        c2 = window.workspace_area.canvas._cards[s2.id]
        cp = window.workspace_area.canvas._cards[sp.id]
        assert isinstance(c3, Rom3DWidgetCard)
        assert isinstance(c2, Rom2DWidgetCard)
        assert isinstance(cp, RomParamsWidgetCard)

        c3._select_table_scaling(1)
        assert c3.unit_label.text() == "half-deg"
        c3._select_table_scaling("raw")
        assert c3.unit_label.text() == "raw"

        c2._select_table_scaling(1)
        assert c2.unit_label.text() == "kRPM"
        c2._select_table_scaling("raw")
        assert c2.unit_label.text() == "raw"

        cp._select_param_scaling(boost_a.id, 1)
        assert cp._row_refs[boost_a.id]["unit_lbl"].text() == "psi"
        assert "psi" in cp._row_refs[boost_a.id]["help_btn"].toolTip()
        cp._select_param_scaling(boost_a.id, "raw")
        assert cp._row_refs[boost_a.id]["unit_lbl"].text() == "raw"

        # 3D surface canvas tracks compare/delta view mode alongside table_canvas.
        plugin.set_compare_view("delta")
        assert c3.surface_canvas._view_mode == "delta"
        c3._update_meta()
        assert not c3.cmp_pill.isHidden()

        # Closing a non-active ROM preserves active ROM's live tracker state.
        plugin.tracker.watch_table(ign_a.id)
        plugin.tracker.state_for(ign_a.id).hits[0][0] = 7
        assert plugin.session is sess_a
        assert plugin.close_rom(sid_b, interactive=False) is True
        assert plugin.session is sess_a
        assert plugin.tracker.state_for(ign_a.id).hits[0][0] == 7
        # Re-open ROM B and verify load_compare failure preserves compare_session_id.
        sess_b = plugin.open_rom(bin_b, persist=False, interactive=False)
        sid_b = plugin.session_manager.active_session_id
        assert sid_b is not None
        plugin.switch_active_rom(sid_a)
        plugin.compare_with_open_rom(sid_b)
        active_entry = plugin.session_manager.active_entry
        assert active_entry is not None and active_entry.compare_session_id == sid_b
        with pytest.raises((FileNotFoundError, ValueError)):
            plugin.load_compare(tmp_path / "does_not_exist.bin")
        assert active_entry.compare_session_id == sid_b

        # Axis-only edit enables RomDiffSummaryDialog Revert All and updates chrome indicator.
        sess_a.revert_all()
        assert sess_a.total_modified_cells() == 0
        sess_a.write_axis_values(ign_a.id, "x", {0: 1100.0})
        assert sess_a.total_modified_cells() == 0
        assert sess_a.modified_byte_count() > 0
        plugin._refresh_chrome(tree_mode="badges")
        assert "*" in plugin.rom_toggle_btn.text()
        diff_dlg = RomDiffSummaryDialog(sess_a, parent=window)
        assert diff_dlg.revert_all_btn.isEnabled()
        diff_dlg.close()

        # Closing/clearing active session hides stale 3D/2D chrome and resets Params inspector.
        plugin.set_compare_view("delta")
        c3._update_meta()
        assert not c3.cmp_pill.isHidden()
        # Surface canvas blocks edit cursor in pct_diff/delta and formats pct_diff cleanly.
        c3.surface_canvas.set_interaction_mode("edit")
        c3.surface_canvas._hover_node = (0, 0)
        c3.set_view_mode("pct_diff")
        assert c3.surface_canvas.cursor().shape() != Qt.CursorShape.SizeVerCursor
        c3.surface_canvas.resize(320, 220)
        c3.surface_canvas.grab()
        # 2D curve canvas clamps stale anchor/cursor indices and blocks drag outside current view.
        c2.curve_canvas._anchor_idx = 14
        c2.curve_canvas._cursor_idx = 14
        c2.curve_canvas._sync_selection_from_table(2)
        assert 0 <= c2.curve_canvas._anchor_idx < 2
        assert 0 <= c2.curve_canvas._cursor_idx < 2
        c2.set_view_mode("delta")
        assert c2.curve_canvas._view_mode == "delta"
        # Non-fit 3D card resets table_canvas width when active ROM is cleared.
        c3._fit_to_card = False
        c3.table_canvas.setFixedSize(900, 400)
        plugin.session = None
        assert c3.table_canvas.width() < 900
        assert c3.cmp_pill.isHidden()
        assert c3._x_help_btn.isHidden()
        assert c3.unit_label.isHidden()
        assert c2.unit_label.isHidden()
        assert cp._active_tid is None
        assert cp.inspector_label.toolTip() == ""
        # Re-open both ROMs for Stock-Delta preservation, bridge reload, and close-guard tests.
        sess_a = plugin.open_rom(bin_a, persist=False, interactive=False)
        sid_a = plugin.session_manager.active_session_id
        sess_b = plugin.open_rom(bin_b, persist=False, interactive=False)
        sid_b = plugin.session_manager.active_session_id
        assert sid_a is not None and sid_b is not None
        plugin.switch_active_rom(sid_a)
        ign_a = sess_a.definition.table_by_name("Main Ignition")
        assert ign_a is not None
        sess_a.write_table_cells(ign_a.id, {(0, 0): 25.0})
        plugin.set_compare_view("delta")
        # Re-opening active ROM or closing unrelated inactive ROM keeps Stock-Delta.
        plugin.open_rom(bin_a, persist=False, interactive=False, reuse_existing=True)
        assert plugin._compare_view == "delta"
        assert plugin.close_rom(sid_b, interactive=False) is True
        assert plugin._compare_view == "delta"
        # In-place save + QtWorkbenchBridge.open_rom preserves undo stack and stock baseline.
        bridge = QtWorkbenchBridge(window)
        sess_a.save_as(bin_a)
        assert not sess_a.is_dirty
        assert sess_a.can_undo
        sess_after_open = bridge.open_rom(bin_a)
        assert sess_after_open is sess_a
        assert sess_a.can_undo
        # External disk edit on a clean session reloads without leaving a stale " (2)" label.
        orig_a = sess_a.stock_bytes
        sess_a.revert_all()
        sess_a.save_as(bin_a)
        mutated_a = bytearray(orig_a)
        mutated_a[0x10] = (mutated_a[0x10] + 5) & 0xFF
        bin_a.write_bytes(bytes(mutated_a))
        sess_reloaded = bridge.open_rom(bin_a)
        assert sess_reloaded is not sess_a
        reloaded_sid = plugin.session_manager.active_session_id
        assert reloaded_sid is not None
        assert not plugin.session_manager.entry(reloaded_sid).label.endswith(" (2)")
        bin_a.write_bytes(orig_a)
        plugin.close_rom(reloaded_sid, interactive=False)
        sess_a = plugin.open_rom(bin_a, persist=False, interactive=False)
        sid_a = plugin.session_manager.active_session_id
        sess_b = plugin.open_rom(bin_b, persist=False, interactive=False)
        sid_b = plugin.session_manager.active_session_id
        assert sid_a is not None and sid_b is not None
        plugin.switch_active_rom(sid_a)
        ign_a = sess_a.definition.table_by_name("Main Ignition")
        assert ign_a is not None
        plugin.copy_table_from_open_rom(sid_b, ign_a.id)

        # Unsaved-changes close guard: Cancel blocks, Save writes & closes, Discard allows close.
        window.reset_clean_session_baseline(window.workspace)

        def _fake_msgbox(choice: QMessageBox.StandardButton):
            def _exec(self_box):
                btn = self_box.button(choice)
                if btn is None:
                    # Fallback for non-standard accept button (e.g. manual-override Save dialog).
                    for b in self_box.buttons():
                        if self_box.buttonRole(b) == QMessageBox.ButtonRole.AcceptRole:
                            btn = b
                            break
                if btn is not None:
                    btn.click()
                return 0

            return _exec

        monkeypatch.setattr(QMessageBox, "exec", _fake_msgbox(QMessageBox.StandardButton.Cancel))
        assert plugin.close_rom(sid_a, interactive=True) is False
        assert len(plugin.session_manager) == 2

        ev_cancel = QCloseEvent()
        window.closeEvent(ev_cancel)
        assert not ev_cancel.isAccepted()
        assert not window.closed

        # Save on ROM close writes modified bytes to bin_a and closes ROM A.
        monkeypatch.setattr(QMessageBox, "exec", _fake_msgbox(QMessageBox.StandardButton.Save))
        assert plugin.close_rom(sid_a, interactive=True) is True
        assert len(plugin.session_manager) == 1
        assert bin_a.read_bytes()[0x10:0x14] == bytes([13, 15, 17, 19])

        # Edit remaining ROM B, then Discard on window close -> closes without overwriting bin_b.
        ign_b = sess_b.definition.table_by_name("Main Ignition")
        assert ign_b is not None
        sess_b.write_table_cells(ign_b.id, {(0, 0): 40.0})
        assert sess_b.is_dirty
        monkeypatch.setattr(QMessageBox, "exec", _fake_msgbox(QMessageBox.StandardButton.Discard))
        ev_discard = QCloseEvent()
        window.closeEvent(ev_discard)
        assert ev_discard.isAccepted()
        assert window.closed
        assert bin_b.read_bytes()[0x40] == 26
    finally:
        window.shutdown()


def test_qt_multi_address_bitwise_switch_search_and_isolation(qt_app, tmp_path):
    """Verify multi-address BitwiseSwitch UI rendering, wrapping, search, and isolation."""
    pack_json = tmp_path / "semantic_dtc.json"
    misfire_desc = "Master misfire bit also gating P0301-P0306."
    p0420_name = (
        "P0420 - Catalyst System Efficiency Below Threshold "
        "Bank 1 [CAUTION: disables rear-O2 A/F trim]"
    )
    pack_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": "QTBM",
                            "internal_id_address": 0,
                            "internal_id_string": "QTBM",
                            "file_size": 64,
                        },
                        "tables": [
                            {
                                "id": "dtc:cat",
                                "type": "BitwiseSwitch",
                                "name": "Catalyst & Rear O2",
                                "category": "Diagnostics / DTC",
                                "description": "Catalyst monitor controls.",
                                "address": None,
                                "storage_type": "uint8",
                                "endian": "big",
                                "size_x": 1,
                                "size_y": 1,
                                "bits": [
                                    {
                                        "name": p0420_name,
                                        "position": 6,
                                        "address": 0x20,
                                        "description": "Disables Bank 1 catalyst monitor.",
                                    },
                                    {
                                        "name": "P0138 - Rear O2 High Voltage Bank 1",
                                        "position": 1,
                                        "address": 0x22,
                                        "description": "Monitors downstream O2 high voltage.",
                                    },
                                ],
                            },
                            {
                                "id": "scalar:rev",
                                "type": "1D",
                                "name": "Rev Limit",
                                "category": "Engine Limits",
                                "description": "Fuel cut engine speed limit.",
                                "address": 0x24,
                                "storage_type": "uint8",
                                "endian": "big",
                                "size_x": 1,
                                "size_y": 1,
                                "scaling": {
                                    "units": "rpm",
                                    "expression": "x*50",
                                    "to_raw": "x/50",
                                    "format": "0",
                                },
                            },
                            {
                                "id": "dtc:mis",
                                "type": "BitwiseSwitch",
                                "name": "Misfire & Ignition",
                                "category": "Diagnostics / DTC",
                                "description": "Misfire monitor controls.",
                                "address": 0x20,
                                "storage_type": "uint8",
                                "endian": "big",
                                "size_x": 1,
                                "size_y": 1,
                                "bits": [
                                    {
                                        "name": "P0300 - Multiple Cylinder Misfire",
                                        "position": 7,
                                        "address": 0x20,
                                        "description": misfire_desc,
                                    }
                                ],
                            },
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    rom_bin = tmp_path / "qtbm.bin"
    buf = bytearray(64)
    buf[0:4] = b"QTBM"
    buf[0x20] = 0b1100_0001
    buf[0x22] = 0b0000_0010
    rom_bin.write_bytes(bytes(buf))

    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings_bw.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        window.resize(1280, 800)
        window.show()
        plugin: RomWorkbenchPlugin = install_rom_plugin(window)
        plugin.load_definition_pack(pack_json, persist=False, replace_sources=True)
        sess = plugin.open_rom(rom_bin, persist=False, interactive=False)
        pspec = plugin.open_params_widget(force_new=True)
        assert pspec is not None
        qt_app.processEvents()
        pcard = window.workspace_area.canvas._cards[pspec.id]
        assert isinstance(pcard, RomParamsWidgetCard)
        pcard.setGeometry(0, 0, 431, 600)
        if "Diagnostics / DTC" in pcard._collapsed:
            pcard._toggle_section("Diagnostics / DTC")
        qt_app.processEvents()

        # Long DTC labels must word-wrap instead of overflowing the scroll viewport.
        vp_w = pcard._scroll_area.viewport().width()
        assert vp_w >= 380
        assert pcard._container.minimumSizeHint().width() <= vp_w
        rev_edit = pcard._row_refs["scalar:rev"]["edit"]
        rev_right = rev_edit.mapTo(pcard._container, rev_edit.rect().topRight()).x()
        assert rev_right <= vp_w

        # Search by bit name filters checkboxes inside the matched multi-address group.
        pcard.search_input.setText("P0420")
        qt_app.processEvents()
        assert "dtc:cat" in pcard._row_refs
        assert "dtc:mis" not in pcard._row_refs
        checks = pcard._row_refs["dtc:cat"]["checks"]
        assert [bname for bname, _ in checks] == [p0420_name]
        assert checks[0][1].accessibleName() == p0420_name
        assert "Disables Bank 1 catalyst monitor." in checks[0][1].toolTip()
        bit_lbl = pcard._row_refs["dtc:cat"]["check_labels"][p0420_name]
        assert bit_lbl.wordWrap() is True
        assert bit_lbl.height() >= bit_lbl.heightForWidth(bit_lbl.width())

        # Clicking the wrapped label toggles the checkbox without touching P0300 or bit 0.
        center = QPointF(bit_lbl.rect().center())
        release_ev = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            center,
            bit_lbl.mapToGlobal(center),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(bit_lbl, release_ev)
        qt_app.processEvents()
        assert sess.working[0x20] == 0b1000_0001
        assert sess.is_table_modified("dtc:cat")
        assert not sess.is_table_modified("dtc:mis")
        assert p0420_name in pcard.inspector_label.text()
        assert "0x000020.6" in pcard.inspector_label.text()
        assert "Disables Bank 1 catalyst monitor." in pcard.inspector_label.text()
        assert pcard._active_bit_name == p0420_name
        pcard.sync_values_in_place()
        assert p0420_name in pcard.inspector_label.text()
        assert "0x000020.6" in pcard.inspector_label.text()
        assert pcard._theme.cyan in bit_lbl.styleSheet()
        pcard.search_input.setText("")
        qt_app.processEvents()
        bit_lbl_unfiltered = pcard._row_refs["dtc:cat"]["check_labels"][p0420_name]
        assert pcard._theme.amber in bit_lbl_unfiltered.styleSheet()

        # Toggling another bit directly and invoking its '?' button both preserve bit inspector
        # across sync_values_in_place(), while focusing another table resets _active_bit_name.
        mis_name, mis_chk = pcard._row_refs["dtc:mis"]["checks"][0]
        mis_chk.toggle()
        qt_app.processEvents()
        assert mis_name in pcard.inspector_label.text()
        assert "0x000020.7" in pcard.inspector_label.text()
        assert misfire_desc in pcard.inspector_label.text()
        pcard.sync_values_in_place()
        assert mis_name in pcard.inspector_label.text()
        assert misfire_desc in pcard.inspector_label.text()
        mis_tbl = pcard._row_refs["dtc:mis"]["tbl"]
        assert mis_tbl.bits is not None
        mis_bit = mis_tbl.bits[0]
        pcard._show_bit_help_popup(pcard._row_refs["dtc:mis"]["help_btn"], mis_tbl, mis_bit)
        pcard.sync_values_in_place()
        assert mis_name in pcard.inspector_label.text()
        assert "0x000020.7" in pcard.inspector_label.text()
        pcard._show_help_popup(pcard._row_refs["dtc:mis"]["help_btn"], mis_tbl)
        assert pcard._active_bit_name is None
        assert "0x000020.7" not in pcard.inspector_label.text()
        pcard.focus_parameter("scalar:rev")
        assert pcard._active_bit_name is None

        # Search by bit description finds Misfire group via P0301-P0306 in ROM tree dock.
        plugin.tree_dock.search_input.setText("P0301-P0306")
        assert plugin.tree_dock._search_timer.isActive()
        plugin.tree_dock.rebuild_tree()
        assert not plugin.tree_dock._search_timer.isActive()
        qt_app.processEvents()
        assert "dtc:mis" in plugin.tree_dock._table_items
        assert "dtc:cat" not in plugin.tree_dock._table_items
    finally:
        window.shutdown()


def _build_large_dtc_rom_fixture(tmp_path):
    """Create a 15-group / 306-bit multi-address BitwiseSwitch ROM fixture plus scalar rows."""
    tables = [
        {
            "id": "scalar:rev",
            "type": "1D",
            "name": "Rev Limit",
            "category": "Engine Limits",
            "description": "Fuel cut limit.",
            "address": 0x08,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": 1,
            "size_y": 1,
            "scaling": {"units": "rpm", "expression": "x*50", "to_raw": "x/50", "format": "0"},
        },
        {
            "id": "scalar:idle",
            "type": "1D",
            "name": "Idle Target",
            "category": "Engine Limits",
            "description": "Warm idle target.",
            "address": 0x09,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": 1,
            "size_y": 1,
            "scaling": {"units": "rpm", "expression": "x*10", "to_raw": "x/10", "format": "0"},
        },
    ]
    bit_idx = 0
    for g in range(15):
        bits = []
        for _b in range(21 if g < 6 else 20):
            code = f"P{bit_idx:04d}"
            name = (
                f"{code} - Catalyst / Oxygen Sensor Heater Control Circuit Range / Performance "
                f"Bank {(bit_idx % 2) + 1} Sensor {(bit_idx % 3) + 1}"
                if bit_idx % 3 == 0
                else f"{code} - Diagnostic Monitor Flag #{bit_idx} Short"
            )
            bits.append(
                {
                    "name": name,
                    "position": bit_idx % 8,
                    "address": 0x10 + (bit_idx // 8),
                    "description": (
                        f"Controls diagnostic monitor {code} for bank {(bit_idx % 2) + 1}."
                    ),
                }
            )
            bit_idx += 1
        tables.append(
            {
                "id": f"dtc:group_{g:02d}",
                "type": "BitwiseSwitch",
                "name": f"Diagnostic Group {g:02d}",
                "category": "Diagnostics / DTC",
                "description": f"DTC flags group {g:02d}",
                "address": None,
                "storage_type": "uint8",
                "endian": "big",
                "size_x": 1,
                "size_y": 1,
                "bits": bits,
            }
        )
    assert bit_idx == 306

    pack_path = tmp_path / "large_dtc.json"
    pack_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": "DTC91",
                            "internal_id_address": 0,
                            "internal_id_string": "DTC91",
                            "file_size": 256,
                        },
                        "tables": tables,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    buf = bytearray(256)
    buf[0:5] = b"DTC91"
    buf[0x08] = 136
    buf[0x09] = 75
    rom_path = tmp_path / "dtc91.bin"
    rom_path.write_bytes(bytes(buf))
    cmp_buf = bytearray(buf)
    for addr in range(0x10, 0x38):
        cmp_buf[addr] ^= 0xFF
    cmp_path = tmp_path / "dtc91_cmp.bin"
    cmp_path.write_bytes(bytes(cmp_buf))
    return pack_path, rom_path, cmp_path


def _assert_scroll_bounds_accurate(pcard: RomParamsWidgetCard, qt_app: QApplication) -> None:
    qt_app.processEvents()
    qt_app.processEvents()
    vis_frames = [f for f in pcard._row_frames.values() if not f.isHidden()]
    assert vis_frames
    last = vis_frames[-1]
    actual_bottom = last.y() + last.height()
    vp = pcard._scroll_area.viewport()
    vp_w = vp.width()
    vp_h = vp.height()
    cont_h = pcard._container.height()
    sb = pcard._scroll_area.verticalScrollBar()

    assert pcard._container.minimumSizeHint().width() <= vp_w
    expected_cont_h = max(vp_h, actual_bottom)
    assert abs(cont_h - expected_cont_h) <= 4
    if actual_bottom <= vp_h:
        assert sb.maximum() == 0
    else:
        assert abs((sb.maximum() + sb.pageStep()) - actual_bottom) <= 4

    for ref in pcard._row_refs.values():
        for lbl in ref.get("check_labels", {}).values():
            if not lbl.isHidden():
                assert lbl.height() >= lbl.heightForWidth(lbl.width())


def test_qt_bitwise_filter_debounce_inplace_and_scroll_height_bounds(qt_app, tmp_path, monkeypatch):
    """Verify issue #91: debounced/in-place DTC filtering and exact QScrollArea height bounds."""
    pack_path, rom_path, cmp_path = _build_large_dtc_rom_fixture(tmp_path)
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings_91.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        window.resize(1280, 800)
        window.show()
        plugin: RomWorkbenchPlugin = install_rom_plugin(window)
        plugin.load_definition_pack(pack_path, persist=False, replace_sources=True)
        sess = plugin.open_rom(rom_path, persist=False, interactive=False)

        # 1. Scoped Diagnostics / DTC card (15 groups, 306 bits): exact scroll height across widths.
        pspec = plugin.open_params_widget(category="Diagnostics / DTC", force_new=True)
        assert pspec is not None
        qt_app.processEvents()
        pcard = window.workspace_area.canvas._cards[pspec.id]
        assert isinstance(pcard, RomParamsWidgetCard)
        for width in (431, 700, 300, 431):
            pcard.setGeometry(0, 0, width, 600)
            _assert_scroll_bounds_accurate(pcard, qt_app)

        # 2. Rapid char-by-char typing is debounced (zero rebuilds) and filters in place.
        initial_frame_ids = {tid: id(frame) for tid, frame in pcard._row_frames.items()}
        rebuild_calls = 0
        orig_rebuild = pcard._rebuild_list_impl

        def _counted_rebuild() -> None:
            nonlocal rebuild_calls
            rebuild_calls += 1
            orig_rebuild()

        monkeypatch.setattr(pcard, "_rebuild_list_impl", _counted_rebuild)

        for ch in "catalyst":
            ev = QKeyEvent(
                QEvent.Type.KeyPress,
                getattr(Qt.Key, f"Key_{ch.upper()}"),
                Qt.KeyboardModifier.NoModifier,
                ch,
            )
            QApplication.sendEvent(pcard.search_input, ev)
            qt_app.processEvents()
        assert pcard._search_timer.isActive()
        assert rebuild_calls == 0

        deadline = time.monotonic() + 1.5
        while pcard._search_timer.isActive() and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        assert not pcard._search_timer.isActive()
        assert rebuild_calls == 0
        assert {tid: id(f) for tid, f in pcard._row_frames.items()} == initial_frame_ids
        assert pcard._filter_state.applied_query == "catalyst"
        total_vis_bits = sum(len(ref["checks"]) for ref in pcard._row_refs.values())
        assert total_vis_bits == 102
        _assert_scroll_bounds_accurate(pcard, qt_app)

        # 3. Narrow filter fitting inside viewport collapses scroll range to zero (no blank void).
        pcard.search_input.setText("P001")
        assert rebuild_calls == 0
        assert list(pcard._row_refs) == ["dtc:group_00"]
        assert len(pcard._row_refs["dtc:group_00"]["checks"]) == 10
        _assert_scroll_bounds_accurate(pcard, qt_app)

        # Toggle a filtered bit, then clear filter in place -> bit remains amber & all 306 return.
        p0010_name, p0010_chk = pcard._row_refs["dtc:group_00"]["checks"][0]
        p0010_chk.toggle()
        qt_app.processEvents()
        pcard.search_input.setText("")
        assert rebuild_calls == 0
        assert len(pcard._row_refs) == 15
        assert sum(len(ref["checks"]) for ref in pcard._row_refs.values()) == 306
        assert (
            pcard._theme.amber
            in pcard._row_refs["dtc:group_00"]["check_labels"][p0010_name].styleSheet()
        )
        _assert_scroll_bounds_accurate(pcard, qt_app)

        # 3b. In-place filtering keeps built_row_refs immutable and focuses only visible bits.
        pcard.search_input.setText("P0015")
        assert rebuild_calls == 0
        assert list(pcard._row_refs) == ["dtc:group_00"]
        assert (
            pcard._row_refs["dtc:group_00"]
            is not pcard._filter_state.built_row_refs["dtc:group_00"]
        )
        assert len(pcard._row_refs["dtc:group_00"]["checks"]) == 1
        assert len(pcard._filter_state.built_row_refs["dtc:group_00"]["checks"]) == 21
        p0015_name, p0015_chk = pcard._row_refs["dtc:group_00"]["checks"][0]
        p0000_chk = pcard._filter_state.built_row_refs["dtc:group_00"]["checks"][0][1]
        assert p0015_name.startswith("P0015")
        assert not p0000_chk.isVisible()
        pcard.focus_parameter("dtc:group_00")
        qt_app.processEvents()
        assert p0015_chk.isVisible()
        focus_w = QApplication.focusWidget()
        assert focus_w is p0015_chk
        assert isinstance(focus_w, QCheckBox)
        p0015_before = p0015_chk.isChecked()
        p0000_before = p0000_chk.isChecked()
        focus_w.click()
        qt_app.processEvents()
        assert p0015_chk.isChecked() is (not p0015_before)
        assert p0000_chk.isChecked() is p0000_before
        p0015_chk.toggle()
        qt_app.processEvents()

        # Switching to another filter preserves full built_row_refs on now-hidden dtc:group_00.
        pcard.search_input.setText("P0030")
        assert "dtc:group_00" not in pcard._row_refs
        assert len(pcard._filter_state.built_row_refs["dtc:group_00"]["checks"]) == 21

        # Alt+Down / Alt+Up and boundary fallback skip hidden bit 0 under "catalyst".
        pcard.search_input.setText("catalyst")
        qt_app.processEvents()
        pcard.focus_parameter("dtc:group_06")
        qt_app.processEvents()
        g06_first = pcard._row_refs["dtc:group_06"]["checks"][0][1]
        assert QApplication.focusWidget() is g06_first
        QApplication.sendEvent(
            g06_first,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier),
        )
        qt_app.processEvents()
        g07_first_name, g07_first_chk = pcard._row_refs["dtc:group_07"]["checks"][0]
        assert g07_first_name.startswith("P0147")
        assert g07_first_chk.isVisible()
        assert QApplication.focusWidget() is g07_first_chk
        QApplication.sendEvent(
            g07_first_chk,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier),
        )
        qt_app.processEvents()
        assert QApplication.focusWidget() is g06_first

        g14_first_chk = pcard._row_refs["dtc:group_14"]["checks"][0][1]
        g14_last_chk = pcard._row_refs["dtc:group_14"]["checks"][-1][1]
        g14_last_chk.setFocus()
        qt_app.processEvents()
        QApplication.sendEvent(
            g14_last_chk,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier),
        )
        qt_app.processEvents()
        assert g14_first_chk.isVisible()
        assert QApplication.focusWidget() is g14_first_chk

        # Filtering by tbl.id leaves checks=[] and must never focus hidden bit 0.
        pcard.search_input.setText("dtc:group_00")
        qt_app.processEvents()
        assert list(pcard._row_refs) == ["dtc:group_00"]
        assert pcard._row_refs["dtc:group_00"]["checks"] == []
        pcard.search_input.setFocus()
        qt_app.processEvents()
        pcard.focus_parameter("dtc:group_00")
        pcard._jump_focus(0, 1)
        pcard._jump_focus(0, -1)
        qt_app.processEvents()
        assert QApplication.focusWidget() is pcard.search_input
        assert all(
            not chk.hasFocus()
            for _bname, chk in pcard._filter_state.built_row_refs["dtc:group_00"]["checks"]
        )
        pcard.search_input.setText("")
        qt_app.processEvents()

        # 4. Enter flushes a pending debounced edit immediately without waiting for the timer.
        for ch in "p0000":
            key = (
                getattr(Qt.Key, f"Key_{ch.upper()}")
                if ch.isalpha()
                else getattr(Qt.Key, f"Key_{ch}")
            )
            QApplication.sendEvent(
                pcard.search_input,
                QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier, ch),
            )
        assert pcard._search_timer.isActive()
        QApplication.sendEvent(
            pcard.search_input,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier),
        )
        assert not pcard._search_timer.isActive()
        assert list(pcard._row_refs) == ["dtc:group_00"]
        assert len(pcard._row_refs["dtc:group_00"]["checks"]) == 1
        _assert_scroll_bounds_accurate(pcard, qt_app)

        # 5. Loading Compare ROM updates wrapped labels cleanly without clipping or void.
        pcard.search_input.setText("P000")
        plugin.load_compare(cmp_path)
        qt_app.processEvents()
        pcard.sync_values_in_place()
        _assert_scroll_bounds_accurate(pcard, qt_app)
        assert any(
            "[Cmp:" in lbl.text()
            for lbl in pcard._row_refs["dtc:group_00"]["check_labels"].values()
        )
        plugin.clear_compare()

        # 6. Unscoped card with collapsed Diagnostics / DTC coalesces rapid typing into 1 rebuild.
        all_spec = plugin.open_params_widget(force_new=True)
        assert all_spec is not None
        qt_app.processEvents()
        all_card = window.workspace_area.canvas._cards[all_spec.id]
        assert isinstance(all_card, RomParamsWidgetCard)
        assert "Diagnostics / DTC" in all_card._collapsed
        assert all_card._filter_state.has_unbuilt_collapsed is True
        all_rebuilds = 0
        orig_all_rebuild = all_card._rebuild_list_impl

        def _counted_all_rebuild() -> None:
            nonlocal all_rebuilds
            all_rebuilds += 1
            orig_all_rebuild()

        monkeypatch.setattr(all_card, "_rebuild_list_impl", _counted_all_rebuild)
        for ch in "catalyst":
            QApplication.sendEvent(
                all_card.search_input,
                QKeyEvent(
                    QEvent.Type.KeyPress,
                    getattr(Qt.Key, f"Key_{ch.upper()}"),
                    Qt.KeyboardModifier.NoModifier,
                    ch,
                ),
            )
            qt_app.processEvents()
        assert all_rebuilds == 0
        assert all_card._search_timer.isActive()
        deadline = time.monotonic() + 1.5
        while all_card._search_timer.isActive() and time.monotonic() < deadline:
            qt_app.processEvents()
            time.sleep(0.01)
        assert all_rebuilds == 1
        assert "dtc:group_00" in all_card._row_refs
        assert "scalar:rev" not in all_card._row_refs

        # 7. Revert Visible Parameters reverts ALL modified parameters (no short-circuit).
        sess.write_table_cells("scalar:rev", {(0, 0): 7000.0})
        sess.write_table_cells("scalar:idle", {(0, 0): 900.0})
        assert sess.is_table_modified("scalar:rev")
        assert sess.is_table_modified("scalar:idle")
        monkeypatch.setattr(
            QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.Yes
        )
        all_card._revert_all_params()
        assert not sess.is_table_modified("scalar:rev")
        assert not sess.is_table_modified("scalar:idle")
    finally:
        window.shutdown()
