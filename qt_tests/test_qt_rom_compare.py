"""Offscreen PySide6 tests for end-to-end ROM compare workflows across tree, dialogs, and cards."""

from __future__ import annotations

import struct

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QMenu

from nulz import cli
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.compare_ui import format_axis_tick, session_allows_compare_view
from nulz.qt_ui.rom.dialogs import AxisSetupDialog, RomDiffSummaryDialog
from nulz.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom.scaling import ScalingDef
from qt_tests._qt_rom_helpers import ensure_qapp, render_to_image


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qapp(["pytest-qt-rom-compare"])


def _write_cross_rom_fixture(tmp_path):
    xml_path = tmp_path / "cross_cmp.xml"
    xml_path.write_text(
        """<roms>
  <rom>
    <romid>
      <xmlid>QTCA</xmlid>
      <internalidaddress>0</internalidaddress>
      <internalidstring>QTCA</internalidstring>
      <filesize>256</filesize>
    </romid>
    <table name="Big Map" type="3D" category="Fuel" storageaddress="0x10"
           storagetype="uint16" endian="big" sizex="2" sizey="2">
      <scaling units="RPM" expression="x" to_byte="x" format="0" fineincrement="50"/>
      <table name="X" type="X Axis" storageaddress="0x20" storagetype="uint16"
             endian="big" sizex="2">
        <scaling units="RPM" expression="x" to_byte="x" format="0"/>
      </table>
      <table name="Y" type="Y Axis" storageaddress="0x28" storagetype="uint16"
             endian="big" sizey="2">
        <scaling units="%" expression="x" to_byte="x" format="0"/>
      </table>
    </table>
    <table name="Ratio Curve" type="2D" category="Torque" storageaddress="0x30"
           storagetype="uint16" endian="big" sizex="3">
      <scaling units="ratio" expression="x*0.01" to_byte="x*100" format="0.00"/>
      <table name="X" type="X Axis" storageaddress="0x38" storagetype="uint16"
             endian="big" sizex="3">
        <scaling units="RPM" expression="x" to_byte="x" format="0"/>
      </table>
    </table>
    <table name="Rev Limit" type="1D" category="Limiters" storageaddress="0x40"
           storagetype="uint16" endian="big">
      <scaling units="RPM" expression="x" to_byte="x" format="0"/>
    </table>
    <table name="Identical Param" type="1D" category="Limiters" storageaddress="0x44"
           storagetype="uint16" endian="big">
      <scaling units="RPM" expression="x" to_byte="x" format="0"/>
    </table>
    <table name="Cruise Sw" type="Switch" category="Switches" storageaddress="0x48"
           storagetype="uint8">
      <state name="Off" data="00"/>
      <state name="On" data="01"/>
    </table>
    <table name="DTC Bits" type="BitwiseSwitch" category="Switches" storageaddress="0x4A"
           storagetype="uint8">
      <bit position="0" name="P0001"/>
      <bit position="1" name="P0002"/>
      <bit position="2" name="P0003"/>
      <bit position="3" name="P0004"/>
    </table>
    <table name="Only In A" type="2D" category="Extra" storageaddress="0x50"
           storagetype="uint8" sizex="3">
      <scaling units="deg" expression="x" to_byte="x" format="0"/>
    </table>
  </rom>
  <rom>
    <romid>
      <xmlid>QTCB</xmlid>
      <internalidaddress>0</internalidaddress>
      <internalidstring>QTCB</internalidstring>
      <filesize>256</filesize>
    </romid>
    <table name="Big Map" type="3D" category="Fuel" storageaddress="0x80"
           storagetype="uint16" endian="big" sizex="2" sizey="2">
      <scaling units="RPM" expression="x*2" to_byte="x/2" format="0" fineincrement="50"/>
      <table name="X" type="X Axis" storageaddress="0x90" storagetype="uint16"
             endian="big" sizex="2">
        <scaling units="RPM" expression="x" to_byte="x" format="0"/>
      </table>
      <table name="Y" type="Y Axis" storageaddress="0x98" storagetype="uint16"
             endian="big" sizey="2">
        <scaling units="%" expression="x" to_byte="x" format="0"/>
      </table>
    </table>
    <table name="Ratio Curve" type="2D" category="Torque" storageaddress="0xA0"
           storagetype="uint16" endian="big" sizex="3">
      <scaling units="ratio [cand]" expression="x*0.01" to_byte="x*100" format="0.00"/>
      <table name="X" type="X Axis" storageaddress="0xA8" storagetype="uint16"
             endian="big" sizex="3">
        <scaling units="RPM" expression="x" to_byte="x" format="0"/>
      </table>
    </table>
    <table name="Rev Limit" type="1D" category="Limiters" storageaddress="0xB0"
           storagetype="uint16" endian="big">
      <scaling units="RPM" expression="x" to_byte="x" format="0"/>
    </table>
    <table name="Identical Param" type="1D" category="Limiters" storageaddress="0xB4"
           storagetype="uint16" endian="big">
      <scaling units="RPM" expression="x" to_byte="x" format="0"/>
    </table>
    <table name="Cruise Sw" type="Switch" category="Switches" storageaddress="0xB8"
           storagetype="uint8">
      <state name="Off" data="00"/>
      <state name="On" data="01"/>
    </table>
    <table name="DTC Bits" type="BitwiseSwitch" category="Switches" storageaddress="0xBA"
           storagetype="uint8">
      <bit position="0" name="P0001"/>
      <bit position="1" name="P0002"/>
      <bit position="2" name="P0003"/>
      <bit position="3" name="P0004"/>
    </table>
  </rom>
</roms>""",
        encoding="utf-8",
    )

    buf_a = bytearray(256)
    buf_a[0:4] = b"QTCA"
    struct.pack_into(">4H", buf_a, 0x10, 1000, 2000, 3000, 4000)
    struct.pack_into(">2H", buf_a, 0x20, 1000, 4000)
    struct.pack_into(">2H", buf_a, 0x28, 20, 80)
    struct.pack_into(">3H", buf_a, 0x30, 100, 150, 200)
    struct.pack_into(">3H", buf_a, 0x38, 1000, 3000, 5000)
    struct.pack_into(">H", buf_a, 0x40, 6800)
    struct.pack_into(">H", buf_a, 0x44, 5000)
    buf_a[0x48] = 0x00
    buf_a[0x4A] = 0x03
    buf_a[0x50:0x53] = bytes([10, 20, 30])

    buf_b = bytearray(256)
    buf_b[0:4] = b"QTCB"
    # Big Map x*2 -> 2500, 2000, 3000, 4000 => delta -1500 at (0,0) + X[0] differs (1500 vs 1000)
    struct.pack_into(">4H", buf_b, 0x80, 1250, 1000, 1500, 2000)
    struct.pack_into(">2H", buf_b, 0x90, 1500, 4000)
    struct.pack_into(">2H", buf_b, 0x98, 20, 80)
    struct.pack_into(">3H", buf_b, 0xA0, 100, 200, 200)
    struct.pack_into(">3H", buf_b, 0xA8, 1000, 3000, 5000)
    struct.pack_into(">H", buf_b, 0xB0, 7200)
    struct.pack_into(">H", buf_b, 0xB4, 5000)
    buf_b[0xB8] = 0x01
    buf_b[0xBA] = 0x05  # 2 bits differ (P0002, P0003)

    p_a = tmp_path / "qtca.bin"
    p_b = tmp_path / "qtcb.bin"
    p_a.write_bytes(bytes(buf_a))
    p_b.write_bytes(bytes(buf_b))
    return xml_path, p_a, p_b


def test_qt_rom_compare_tree_dialogs_cards_and_edit_locks(qt_app, tmp_path):
    xml_path, p_a, p_b = _write_cross_rom_fixture(tmp_path)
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
        plugin.load_definition_pack(xml_path, persist=False, replace_sources=True)
        sess = plugin.open_rom(p_a, persist=False, interactive=False)

        big_tbl = sess.definition.table_by_name("Big Map")
        ratio_tbl = sess.definition.table_by_name("Ratio Curve")
        rev_tbl = sess.definition.table_by_name("Rev Limit")
        ident_tbl = sess.definition.table_by_name("Identical Param")
        sw_tbl = sess.definition.table_by_name("Cruise Sw")
        bw_tbl = sess.definition.table_by_name("DTC Bits")
        only_tbl = sess.definition.table_by_name("Only In A")
        assert big_tbl and ratio_tbl and rev_tbl and ident_tbl and sw_tbl and bw_tbl and only_tbl

        # Loading a different ROM ID via load_compare auto-resolves its definition cleanly.
        notes = plugin.load_compare(p_b)
        assert notes == []
        assert sess.compare_session is not None
        assert sess.compare_session.definition.rom_id.xmlid == "QTCB"

        # Tree dock reflects compare diffs, filter button, and Diff count.
        assert plugin.tree_dock.diff_btn.fullText() == "Diff (5)"
        assert plugin.tree_dock.diff_btn.text() == "Diff (5)"
        plugin.tree_dock.diff_btn.resize(40, 26)
        assert not plugin.tree_dock.diff_btn.grab().isNull()
        assert plugin.tree_dock.diff_btn.text() == "Diff (5)"
        assert plugin.tree_dock.diff_btn.fullText() == "Diff (5)"
        assert not plugin.tree_dock.compare_diff_only_btn.isHidden()
        plugin.tree_dock.compare_diff_only_btn.setChecked(True)
        assert big_tbl.id in plugin.tree_dock._table_items
        assert ratio_tbl.id in plugin.tree_dock._table_items
        assert ident_tbl.id not in plugin.tree_dock._table_items
        plugin.tree_dock.compare_diff_only_btn.setChecked(False)
        assert ident_tbl.id in plugin.tree_dock._table_items

        # RomDiffSummaryDialog: search, clean delta formatting, axis marker, and Copy From Compare.
        dlg = RomDiffSummaryDialog(sess, on_changed=plugin._on_rom_edited, parent=window)
        assert dlg.table.rowCount() == 5
        dlg.search_input.setText("Big Map")
        assert dlg.table.rowCount() == 1
        changed_item = dlg.table.item(0, 3)
        delta_item = dlg.table.item(0, 4)
        assert changed_item is not None and delta_item is not None
        assert "+X" in changed_item.text()
        assert delta_item.text() == "-1500"
        assert "e+" not in delta_item.text().lower()

        dlg.search_input.setText("Ratio Curve")
        assert dlg.table.rowCount() == 1
        dlg.table.setCurrentCell(0, 0)
        assert dlg.copy_from_compare_btn.isEnabled()
        dlg._copy_selected_from_compare()
        assert sess.read_cell(ratio_tbl.id, 0, 1) == pytest.approx(2.0, abs=1e-4)
        dlg.search_input.setText("")
        assert dlg.table.rowCount() == 4
        dlg.close()

        # Revert Ratio Curve so all 3 cards have active compare diffs for rendering & sync tests.
        sess.revert_table(ratio_tbl.id)
        plugin._on_rom_edited()

        s3 = plugin.open_table_widget(big_tbl.id, force_new=True)
        s2 = plugin.open_table_widget(ratio_tbl.id, force_new=True)
        s2_only = plugin.open_table_widget(only_tbl.id, force_new=True)
        sp = plugin.open_params_widget(force_new=True)
        assert s3 and s2 and s2_only and sp
        qt_app.processEvents()

        c3 = window.workspace_area.canvas._cards[s3.id]
        c2 = window.workspace_area.canvas._cards[s2.id]
        c2_only = window.workspace_area.canvas._cards[s2_only.id]
        cp = window.workspace_area.canvas._cards[sp.id]
        assert isinstance(c3, Rom3DWidgetCard)
        assert isinstance(c2, Rom2DWidgetCard)
        assert isinstance(c2_only, Rom2DWidgetCard)
        assert isinstance(cp, RomParamsWidgetCard)

        # Toolbar view-mode switch from 3D card syncs plugin, 2D card, and Params card.
        c3._request_view_mode("delta")
        assert plugin._compare_view == "delta"
        assert c3.view_mode_btn.text() == "Delta"
        assert c2.view_mode_btn.text() == "Delta"
        assert cp.view_mode_btn.text() == "Delta"
        assert c3.cmp_pill.text() == "DELTA" and not c3.cmp_pill.isHidden()
        assert c2.cmp_pill.text() == "DELTA" and not c2.cmp_pill.isHidden()

        # Render all 4 modes on 3D table, 3D surface, 2D curve, unavailable 2D, and Params card.
        for mode in ("compare", "delta", "pct_diff", "current"):
            c2._request_view_mode(mode)
            qt_app.processEvents()
            assert not render_to_image(c3).isNull()
            c3.surface_btn.setChecked(True)
            assert not render_to_image(c3).isNull()
            c3.surface_btn.setChecked(False)
            assert not render_to_image(c2).isNull()
            assert not render_to_image(c2_only).isNull()
            assert not render_to_image(cp).isNull()

        # Edit locks in non-current view on table canvas, 2D curve, and Params scalar.
        plugin.set_compare_view("delta")
        before_val = sess.read_cell(big_tbl.id, 0, 0)
        ev_nudge = QKeyEvent(
            QKeyEvent.Type.KeyPress, Qt.Key.Key_Equal, Qt.KeyboardModifier.NoModifier, "="
        )
        c3.table_canvas.keyPressEvent(ev_nudge)
        assert sess.read_cell(big_tbl.id, 0, 0) == before_val

        rev_before = sess.read_cell(rev_tbl.id, 0, 0)
        cp._step_scalar(rev_tbl.id, rev_tbl, 1, coarse=False)
        assert sess.read_cell(rev_tbl.id, 0, 0) == rev_before
        assert cp._row_refs[rev_tbl.id]["edit"].isReadOnly()
        assert cp._row_refs[rev_tbl.id]["edit"].text() == "-400"

        # Params card inspector & compare-only filter in current view.
        plugin.set_compare_view("current")
        cp.focus_parameter(rev_tbl.id)
        assert "Compare 7200" in cp.inspector_label.text()
        assert "-400" in cp.inspector_label.text()
        bw_bit_name = cp._row_refs[bw_tbl.id]["checks"][1][0]
        assert "[Cmp:" in cp._row_refs[bw_tbl.id]["check_labels"][bw_bit_name].text()
        assert cp._row_refs[sw_tbl.id]["cmp_badge"].text() == "Cmp: On"

        cp.cmp_diff_only_btn.setChecked(True)
        assert rev_tbl.id in cp._row_refs
        assert ident_tbl.id not in cp._row_refs

        # Clear Compare resets compare filters and view mode across all components.
        plugin.clear_compare()
        assert plugin._compare_view == "current"
        assert plugin.tree_dock.compare_diff_only_btn.isHidden()
        assert cp.cmp_diff_only_btn.isHidden()
        assert c3.cmp_pill.isHidden()
        assert c2.cmp_pill.isHidden()
    finally:
        window.shutdown()


def test_qt_rom_compare_locks_axes_scaling_and_stock_axis_only(qt_app, tmp_path):
    xml_path, p_a, p_b = _write_cross_rom_fixture(tmp_path)
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings2.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        plugin = install_rom_plugin(window)
        plugin.load_definition_pack(xml_path, persist=False, replace_sources=True)
        sess = plugin.open_rom(p_a, persist=False, interactive=False)
        big_tbl = sess.definition.table_by_name("Big Map")
        ratio_tbl = sess.definition.table_by_name("Ratio Curve")
        rev_tbl = sess.definition.table_by_name("Rev Limit")
        only_tbl = sess.definition.table_by_name("Only In A")
        assert big_tbl and ratio_tbl and rev_tbl and only_tbl

        # Axis-only stock edit enables Compare View and updates Diff counts + dialog tooltip.
        sess.write_axis_values(big_tbl.id, "x", {0: 1200.0})
        plugin._on_rom_edited()
        assert session_allows_compare_view(sess)
        assert plugin.tree_dock.diff_btn.fullText() == "Diff (1)"
        assert window._menu_actions["rom.diff"].text() == "ROM Diff Summary (1)..."
        assert window._menu_actions["rom.view.compare"].isEnabled()

        s3 = plugin.open_table_widget(big_tbl.id, force_new=True)
        s2 = plugin.open_table_widget(ratio_tbl.id, force_new=True)
        sp = plugin.open_params_widget(force_new=True)
        assert s3 and s2 and sp
        qt_app.processEvents()
        c3 = window.workspace_area.canvas._cards[s3.id]
        c2 = window.workspace_area.canvas._cards[s2.id]
        cp = window.workspace_area.canvas._cards[sp.id]
        assert isinstance(c3, Rom3DWidgetCard)
        assert isinstance(c2, Rom2DWidgetCard)
        assert isinstance(cp, RomParamsWidgetCard)

        # In Stock Compare mode (no Compare ROM), canvases read Stock axes and highlight axis diffs.
        plugin.set_compare_view("compare")
        x_vals, _y_vals, x_diffs, _y_diffs = c3.table_canvas._resolve_axis_display(sess, big_tbl)
        assert x_vals[0] == 1000.0
        assert 0 in x_diffs
        scene = c3.surface_canvas._prepare_scene(sess, big_tbl)
        assert scene.x_vals[0] == 1000.0

        plugin.set_compare_view("delta")
        dx_vals, _dy_vals, dx_diffs, _dy_diffs = c3.table_canvas._resolve_axis_display(
            sess, big_tbl
        )
        assert dx_vals[0] == 1200.0
        assert 0 in dx_diffs

        # Out-of-bounds axis tick never formats raw index through percent scaling.
        pct_sc = ScalingDef(units="%", expression="x", to_raw="x", format="0.0%")
        assert format_axis_tick([0.1, 0.2], 2, pct_sc) == "--"
        assert format_axis_tick([0.1, 0.2], 0, pct_sc) == "10.0%"

        # Stock-mode Diff Summary disables Revert Table with axis-only tooltip.
        dlg_stock = RomDiffSummaryDialog(sess, on_changed=plugin._on_rom_edited, parent=window)
        assert dlg_stock.table.rowCount() == 1
        dlg_stock.table.setCurrentCell(0, 0)
        assert not dlg_stock.revert_table_btn.isEnabled()
        assert "Axis Setup" in dlg_stock.revert_table_btn.toolTip()
        dlg_stock.close()

        # Modify Rev Limit and Big Map in Current view, then verify read-only locks in Delta view.
        plugin.set_compare_view("current")
        sess.write_table_cells(rev_tbl.id, {(0, 0): 7000.0})
        sess.write_table_cells(big_tbl.id, {(0, 0): 1500.0})
        plugin._on_rom_edited()
        cp.sync_values_in_place()
        assert not cp._row_refs[rev_tbl.id]["rev_btn"].isHidden()

        plugin.set_compare_view("delta")
        assert cp._row_refs[rev_tbl.id]["rev_btn"].isHidden()

        # Params revert methods and menu action are blocked in non-current view.
        cp._revert_single_param(rev_tbl.id)
        assert sess.read_cell(rev_tbl.id, 0, 0) == 7000.0
        cp._revert_all_params()
        assert sess.read_cell(rev_tbl.id, 0, 0) == 7000.0
        pmenu = QMenu(cp)
        cp.extra_menu_actions(pmenu)
        p_acts = {a.text(): a.isEnabled() for a in pmenu.actions()}
        assert p_acts["Revert Visible Parameters to Stock"] is False

        # 2D and 3D revert + Edit Value menu actions and _revert_table are blocked in Delta view.
        c3._revert_table()
        assert sess.read_cell(big_tbl.id, 0, 0) == 1500.0
        for card in (c2, c3):
            m = QMenu(card)
            card.extra_menu_actions(m)
            acts = {a.text(): a.isEnabled() for a in m.actions()}
            assert acts["Edit Value...\tEnter"] is False
            assert acts["Revert Entire Table to Stock"] is False

        # AxisSetupDialog opened with allow_rom_edits=False disables breakpoint unlocking.
        ax_dlg = AxisSetupDialog(
            sess, plugin.tracker, big_tbl.id, window.controller.catalog, allow_rom_edits=False
        )
        assert not ax_dlg.unlock_edit_check.isEnabled()
        ax_dlg.unlock_edit_check.setChecked(True)
        assert ax_dlg.x_table is not None
        x_item0 = ax_dlg.x_table.item(0, 1)
        assert x_item0 is not None
        x_item0.setText("9999")
        ax_dlg._save_and_accept()
        assert sess.read_axis_values(big_tbl.id, "x")[0] == 1200.0

        # Ctrl+Z is blocked in non-current view on table canvas, 2D curve, and 3D surface.
        ev_undo = QKeyEvent(
            QKeyEvent.Type.KeyPress, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier, ""
        )
        c3.table_canvas.keyPressEvent(ev_undo)
        c2.curve_canvas.keyPressEvent(ev_undo)
        c3.surface_canvas.keyPressEvent(ev_undo)
        assert sess.read_cell(big_tbl.id, 0, 0) == 1500.0

        # Back in Current view, rev_btn returns and Ctrl+Z undoes the edit.
        plugin.set_compare_view("current")
        assert not cp._row_refs[rev_tbl.id]["rev_btn"].isHidden()
        c3.table_canvas.keyPressEvent(ev_undo)
        assert sess.read_cell(big_tbl.id, 0, 0) == 1000.0

        # Load Compare ROM: verify callback-backed Copy From Compare, sorting, Open Table,
        # scaling refresh, and compare_session revision invalidation on 2D/3D _update_meta.
        sess.revert_all()
        plugin.load_compare(p_b)
        assert sess.compare_session is not None

        jumped: list[str] = []
        dlg_cmp = RomDiffSummaryDialog(
            sess,
            on_jump=jumped.append,
            on_changed=plugin._on_rom_edited,
            on_copy_from_compare=plugin.copy_table_from_compare,
            parent=window,
        )
        # Numeric sort by Min Delta: -1500 < -400 < -0.5.
        dlg_cmp.table.sortItems(4, Qt.SortOrder.AscendingOrder)
        deltas_col = [
            cell.text()
            for r in range(dlg_cmp.table.rowCount())
            if (cell := dlg_cmp.table.item(r, 4)) is not None and cell.text() != "--"
        ]
        assert deltas_col == ["-1500", "-400", "-0.50"]

        # Open Table invokes on_jump and closes dialog.
        dlg_cmp.table.setCurrentCell(0, 0)
        dlg_cmp._jump_selected()
        assert len(jumped) == 1
        assert not dlg_cmp._can_copy_table(only_tbl.id)
        dlg_cmp.close()

        # Mutating compare_session invalidates 2D/3D metadata signature cleanly.
        c3._update_meta()
        c2._update_meta()
        sig3_before = c3._last_meta_sig
        sig2_before = c2._last_meta_sig
        cmp_big = sess.compare_session.definition.table_by_name("Big Map")
        assert cmp_big is not None
        sess.compare_session.write_table_cells(cmp_big.id, {(0, 0): 1200.0})
        c3._update_meta()
        c2._update_meta()
        assert c3._last_meta_sig != sig3_before
        assert c2._last_meta_sig != sig2_before

        # Changing scaling triggers _on_rom_edited without stale counts.
        edit_calls = 0
        orig_on_edit = c3._on_rom_edited

        def _track_edit() -> None:
            nonlocal edit_calls
            edit_calls += 1
            orig_on_edit()

        c3._on_rom_edited = _track_edit
        c3._select_table_scaling("raw")
        assert edit_calls == 1
    finally:
        window.shutdown()
