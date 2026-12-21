"""Offscreen PySide6 tests for the ROM calibration workbench extension (#225)."""

from __future__ import annotations

import json
from pathlib import Path
import struct

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QKeyEvent, QPainter, QWheelEvent
from PySide6.QtWidgets import QApplication

from nulz import cli
from nulz.qt_ui.rom import (
    ROM_DOCK_ID,
    ROM_MENU_ID,
    install_rom_plugin,
)
from nulz.qt_ui.rom.dialogs import (
    AxisSetupDialog,
    DefinitionManagerDialog,
    PclinkMathDialog,
    RomDiffSummaryDialog,
    RomInfoDialog,
)
from nulz.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom import checksums as rom_checksums
from nulz.rom import defs as rom_defs


class _SyntheticLayoutChecksumProvider:
    """Generic ChecksumProvider backed by RomDefinition.checksum_layout for synthetic ROM tests."""

    provider_id = "sim.layout_checksum"
    display_name = "Synthetic Layout Checksum"
    aliases = ("sim_layout",)

    def can_handle(self, definition: rom_defs.RomDefinition) -> bool:
        return definition.checksum_layout is not None

    def verify(
        self, image: bytes | bytearray, definition: rom_defs.RomDefinition
    ) -> rom_checksums.ChecksumReport:
        assert definition.checksum_layout is not None
        return rom_checksums.verify_checksums(image, definition.checksum_layout)

    def recalculate(
        self, image: bytes | bytearray, definition: rom_defs.RomDefinition
    ) -> bytes:
        assert definition.checksum_layout is not None
        return rom_checksums.recalculate_checksums(image, definition.checksum_layout)


def _create_synthetic_rom_and_pack(tmp_path: Path) -> tuple[Path, Path]:
    """Create a compact synthetic ROM binary and nulz-json definition pack in ``tmp_path``."""
    rom_size = 0x1000  # 4 KiB
    pack_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYN01",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYN01",
                    "ecu_id": "SYN-ECU-01",
                    "case_id": "BENCH-01",
                    "make": "Generic",
                    "model": "BenchECU",
                    "submodel": "I4-2000",
                    "market": "WW",
                    "transmission": "MT",
                    "memmodel": "MCU32",
                    "endian": "big",
                    "file_size": rom_size,
                },
                "checksum_layout": {
                    "key": "syn01_layout",
                    "rom_size": rom_size,
                    "recalculation_order": ["rt_main", "sum_low", "sum_high"],
                    "sum16": [
                        {
                            "key": "sum_low",
                            "field": 0x07FE,
                            "start": 0x0000,
                            "end": 0x0800,
                            "exclusions": [0x07FE],
                        },
                        {
                            "key": "sum_high",
                            "field": 0x0FFE,
                            "start": 0x0800,
                            "end": 0x1000,
                            "exclusions": [0x0FFE],
                        },
                    ],
                    "runtime32": [
                        {
                            "key": "rt_main",
                            "xor_field": 0x07F0,
                            "sum_field": 0x07F4,
                            "start": 0x0000,
                            "end": 0x07F0,
                            "exclusions": [],
                        },
                    ],
                },
                "tables": [
                    {
                        "id": "tbl-cam-3d",
                        "type": "3D",
                        "name": "Main Cam Target",
                        "category": "Valve Timing",
                        "description": "Primary camshaft phase target surface.",
                        "address": 0x0100,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "scaling": {
                            "units": "deg",
                            "expression": "x*0.5",
                            "to_raw": "x*2",
                            "format": "0.0",
                            "fine": 0.5,
                            "coarse": 2.0,
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Engine Load",
                            "address": 0x0080,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_load_pct",
                            "scaling": {
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "Engine Speed",
                            "address": 0x0090,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_rpm",
                            "description": "Engine speed breakpoints for main cam target.",
                            "scaling": {
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "tbl-ign-shared",
                        "type": "3D",
                        "name": "Main Ignition Surface",
                        "category": "Ignition",
                        "description": "Primary ignition timing advance table sharing load/RPM axes.",
                        "address": 0x0140,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "scaling": {
                            "units": "deg",
                            "expression": "x-20",
                            "to_raw": "x+20",
                            "format": "0.0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Engine Load",
                            "address": 0x0080,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_load_pct",
                            "scaling": {
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "Engine Speed",
                            "address": 0x0090,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_rpm",
                            "scaling": {
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "tbl-torq-mir",
                        "type": "3D",
                        "name": "Requested Torque Conversion",
                        "category": "Torque",
                        "description": "Mirrored requested torque lookup table.",
                        "address": 0x0200,
                        "mirrors": [0x0240],
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "scaling": {
                            "units": "Nm",
                            "expression": "x*2",
                            "to_raw": "x/2",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Pedal Position",
                            "address": 0x00A0,
                            "mirrors": [0x00C0],
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "scaling": {
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "Throttle Demand",
                            "address": 0x00B0,
                            "mirrors": [0x00D0],
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "description": "Throttle demand axis synced across torque validation copies.",
                            "scaling": {
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "tbl-idle-2d",
                        "type": "2D",
                        "name": "Target Idle Speed",
                        "category": "Idle",
                        "description": "Target idle RPM versus coolant temperature.",
                        "address": 0x0300,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "scaling": {
                            "units": "RPM",
                            "expression": "x*25",
                            "to_raw": "x/25",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Coolant Temp",
                            "address": 0x0310,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "coolant_temp_c",
                            "scaling": {
                                "units": "C",
                                "expression": "x-40",
                                "to_raw": "x+40",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "tbl-rev-1d",
                        "type": "1D",
                        "name": "Rev Limiter",
                        "category": "Diagnostics",
                        "description": "Fuel-cut engine speed limit.",
                        "address": 0x0320,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {
                            "units": "RPM",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    },
                ],
            }
        ],
    }

    pack_path = tmp_path / "syn01-rom-defs.json"
    pack_path.write_text(json.dumps(pack_doc, indent=2) + "\n", encoding="utf-8")

    pack = rom_defs.load_json_definition_pack(pack_path)
    rom_def = pack.by_id("SYN01")
    assert rom_def is not None and rom_def.checksum_layout is not None

    buf = bytearray(rom_size)
    buf[0x0010 : 0x0015] = b"SYN01"
    # Shared axes (load %, RPM)
    buf[0x0080:0x0084] = bytes([20, 45, 70, 95])
    struct.pack_into(">4H", buf, 0x0090, 1200, 2400, 4200, 6200)
    # Mirrored torque axes
    buf[0x00A0:0x00A4] = bytes([10, 35, 65, 100])
    buf[0x00C0:0x00C4] = bytes([10, 35, 65, 100])
    buf[0x00B0:0x00B4] = bytes([15, 40, 70, 95])
    buf[0x00D0:0x00D4] = bytes([15, 40, 70, 95])
    # 3D maps
    buf[0x0100:0x0110] = bytes(range(10, 26))
    buf[0x0140:0x0150] = bytes(range(30, 46))
    torq_data = bytes(range(40, 56))
    buf[0x0200:0x0210] = torq_data
    buf[0x0240:0x0250] = torq_data
    # 2D idle curve + axis
    buf[0x0300:0x0304] = bytes([52, 40, 32, 28])
    buf[0x0310:0x0314] = bytes([40, 70, 110, 130])
    # 1D rev limiter
    struct.pack_into(">H", buf, 0x0320, 7200)

    stamped = rom_checksums.recalculate_checksums(buf, rom_def.checksum_layout)
    rom_path = tmp_path / "syn01.bin"
    rom_path.write_bytes(stamped)
    return pack_path, rom_path


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance()
    if app is None:
        app = QApplication(["pytest-qt-rom"])
    return app


def _render_to_image(widget) -> QImage:
    widget.resize(max(420, widget.width()), max(300, widget.height()))
    img = QImage(widget.size(), QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    widget.render(painter, QPoint(0, 0))
    painter.end()
    return img


def test_rom_plugin_registers_via_extensions_and_renders_all_widgets_in_both_themes(
    qt_app, tmp_path
):
    plan = cli.parse_cli(
        ["--demo", "--no-auto-connect", "--no-log-file", "--settings", str(tmp_path / "settings.json")]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        plugin = install_rom_plugin(window)

        # Verify extension contract registrations.
        for type_id in ("rom3d", "rom2d", "romparams"):
            assert window.widget_registry.has(type_id)
            assert type_id in window.factory_registry._factories
        assert window.dock_registry.has(ROM_DOCK_ID)
        assert any(m.menu_id == ROM_MENU_ID for m in window.menu_registry.menus())

        # Verify neutral starter tabs with ROM Tuning tab attached by plugin.
        assert [t.name for t in window.workspace.tabs] == [
            "Overview",
            "Performance",
            "ROM Tuning",
        ]

        # Register synthetic checksum provider and load synthetic nulz-json pack + ROM.
        window.plugin_host.checksums.register(_SyntheticLayoutChecksumProvider())
        pack_path, rom_path = _create_synthetic_rom_and_pack(tmp_path)
        plugin.load_definition_pack(pack_path)
        session = plugin.open_rom(rom_path)
        assert session.definition.rom_id.xmlid == "SYN01"
        assert "SYN01" in plugin.status_pill.text()
        assert plugin.tree_dock.tree.topLevelItemCount() > 0

        # ROM Tuning tab auto-binds its placeholder maps when a ROM opens.
        plugin.open_rom_tuning_tab()
        qt_app.processEvents()
        rom_tab = window.workspace.active_tab
        assert rom_tab is not None and rom_tab.name == "ROM Tuning"
        rt_main = next(w for w in rom_tab.widgets if w.id == "rt-3d-main")
        assert rt_main.options.get("table_id")

        # Open a 3D map, a 2D map, and focus the Parameters panel on the active tab.
        tbl3d = session.definition.table_by_name("Main Cam Target")
        assert tbl3d is not None
        tbl2d = next(t for t in session.definition.tables if t.is_2d)

        spec3d = plugin.open_table_widget(tbl3d.id)
        spec2d = plugin.open_table_widget(tbl2d.id)
        spec_params = plugin.open_params_widget()
        assert spec3d is not None and spec2d is not None and spec_params is not None

        qt_app.processEvents()
        cards = window.workspace_area.canvas._cards
        card3d = cards[spec3d.id]
        card2d = cards[spec2d.id]
        card_params = cards[spec_params.id]
        assert isinstance(card3d, Rom3DWidgetCard)
        assert isinstance(card2d, Rom2DWidgetCard)
        assert isinstance(card_params, RomParamsWidgetCard)

        # Feed live tracker points and paint in both Dark Instrument and Daylight themes.
        x_vals = [float(v) for v in session.read_axis_values(tbl3d.id, "x")]
        y_vals = [float(v) for v in session.read_axis_values(tbl3d.id, "y")]
        for i in range(5):
            plugin.tracker.observe(
                {
                    "engine_load_pct": x_vals[min(i + 1, len(x_vals) - 1)],
                    "engine_rpm": y_vals[min(i + 1, len(y_vals) - 1)],
                    "afr": 12.8,
                },
                timestamp=i * 0.2,
            )

        for theme_name in ("dark", "day"):
            window.apply_theme_name(theme_name)
            qt_app.processEvents()
            # Table view + compare modes.
            for mode in ("current", "compare", "delta", "pct_diff"):
                card3d.table_canvas.set_view_mode(mode)
                assert not _render_to_image(card3d).isNull()
            # 3D Surface Persp + Iso + Edit mode.
            card3d.surface_btn.setChecked(True)
            card3d.surface_canvas.set_projection("persp")
            assert not _render_to_image(card3d).isNull()
            card3d.surface_canvas.set_projection("iso")
            card3d.surface_canvas.set_interaction_mode("edit")
            assert not _render_to_image(card3d).isNull()
            card3d.surface_btn.setChecked(False)
            # 2D Curve + Table and Parameters widget.
            assert not _render_to_image(card2d).isNull()
            assert not _render_to_image(card_params).isNull()

        # Verify ROM dialogs instantiate, preview, edit, and export cleanly.
        rev_before = session.revision
        math_dlg = PclinkMathDialog(session, tbl3d.id, [(2, 2), (2, 3)], parent=window)
        math_dlg.expr_input.setText("+1.5")
        assert math_dlg._ok_btn.isEnabled()
        math_dlg._apply_and_accept()
        assert math_dlg.applied_count == 2
        assert session.revision > rev_before
        plugin._on_rom_edited()
        assert "*2" in plugin.status_pill.text()
        assert "(2)" in window._menu_actions["rom.diff"].text()
        assert window._menu_actions["rom.undo"].isEnabled()

        # Verify reverse_y flip + global Compare View propagation.
        card3d.table_canvas.set_reverse_y(True)
        assert not _render_to_image(card3d).isNull()
        card3d.table_canvas.set_reverse_y(False)
        plugin.set_compare_view("delta")
        assert card3d.table_canvas._view_mode == "delta"
        assert window._menu_actions["rom.view.delta"].isChecked()
        plugin.set_compare_view("current")

        axis_dlg = AxisSetupDialog(
            session, plugin.tracker, tbl3d.id, window.controller.catalog, parent=window
        )
        t_idx = axis_dlg.trail_len_combo.findData(48)
        assert t_idx >= 0
        axis_dlg.trail_len_combo.setCurrentIndex(t_idx)
        h_idx = axis_dlg.hit_mode_combo.findData("on_entry")
        assert h_idx >= 0
        axis_dlg.hit_mode_combo.setCurrentIndex(h_idx)
        axis_dlg._save_and_accept()
        assert plugin.tracker.trail_length == 48
        assert plugin.tracker.hit_mode == "on_entry"

        # Verify direct-typing initial_text pre-fill in PclinkMathDialog and table keyboard ops.
        prefill_dlg = PclinkMathDialog(
            session, tbl3d.id, [(0, 0)], parent=window, initial_text="*1.05"
        )
        assert prefill_dlg.expr_input.text() == "*1.05"
        assert prefill_dlg._ok_btn.isEnabled()
        prefill_dlg.close()

        typed_signals: list[str] = []
        card3d.table_canvas.math_requested.disconnect(card3d.open_math_dialog)
        card3d.table_canvas.math_requested.connect(typed_signals.append)
        try:
            card3d.table_canvas.keyPressEvent(
                QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
            )
            assert len(card3d.table_canvas.selected_cells) == tbl3d.rows * tbl3d.cols
            card3d.table_canvas.keyPressEvent(
                QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Asterisk, Qt.KeyboardModifier.NoModifier, "*")
            )
            assert typed_signals == ["*"]
        finally:
            card3d.table_canvas.math_requested.disconnect(typed_signals.append)
            card3d.table_canvas.math_requested.connect(card3d.open_math_dialog)

        # Verify 3D surface zoom, camera reset, and P/E mode toggles.
        card3d.surface_btn.setChecked(True)
        orig_zoom = card3d.surface_canvas._zoom
        wheel_ev = QWheelEvent(
            QPointF(100, 100),
            QPointF(100, 100),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        card3d.surface_canvas.wheelEvent(wheel_ev)
        assert card3d.surface_canvas._zoom > orig_zoom
        card3d.surface_canvas.reset_camera()
        assert card3d.surface_canvas._zoom == card3d.surface_canvas.DEFAULT_ZOOM
        # Verify 3D surface defaults to Isometric projection and P/E toggles work.
        assert card3d.proj_btn.isChecked()
        card3d.surface_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_P, Qt.KeyboardModifier.NoModifier)
        )
        assert not card3d.proj_btn.isChecked()
        card3d.surface_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_P, Qt.KeyboardModifier.NoModifier)
        )
        assert card3d.proj_btn.isChecked()
        card3d.surface_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_E, Qt.KeyboardModifier.NoModifier)
        )
        assert card3d.edit_mode_btn.isChecked()
        card3d.surface_btn.setChecked(False)

        # Verify 2D curve multi-point selection and ArrowUp stepping.
        card2d.curve_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
        )
        assert len(card2d.curve_canvas._selected_indices) == 2
        rev_2d = session.revision
        card2d.curve_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier)
        )
        assert session.revision > rev_2d

        diff_dlg = RomDiffSummaryDialog(session, parent=window)
        assert diff_dlg.table.rowCount() >= 1

        info_dlg = RomInfoDialog(session, parent=window)
        assert info_dlg.cs_table.rowCount() >= 4
        info_dlg._verify_export_preview()
        assert "VALID" in info_dlg.cs_status.text()

        # Export modified .bin and verify checksums.
        out_bin = plugin.export_rom(tmp_path / "syn01-export.bin")
        assert out_bin.is_file()
        assert out_bin.stat().st_size == len(session.stock_bytes)

        # Verify dynamic engine/MCU identity label, hierarchical tree, current-tab opening,
        # group-scoped parameters + math input, right-side docks, menu actions, and AxisSetupDialog lock guard.
        assert window.brand_label.text() == "I4-2000 / MCU32"
        assert window.brand_label.isHidden()
        assert window.dock_registry.get(ROM_DOCK_ID).side == "left"
        assert window.dock_registry.get("channels").side == "left"
        assert "file.demo_recording" not in window._menu_actions
        assert "file.save_preset" not in window._menu_actions
        assert "app.about" in window._menu_actions
        assert not axis_dlg.unlock_edit_check.isChecked()
        assert axis_dlg.tabs.count() == 2

        # Verify Fit and Logged Value Cross Hairs actions work from card context menus without TypeError.
        from PySide6.QtWidgets import QMenu

        menu3d = QMenu(card3d)
        card3d.extra_menu_actions(menu3d)
        for act in menu3d.actions():
            if "Fit Table" in act.text():
                act.trigger()
            elif "Cross Hairs" in act.text():
                act.trigger()
        assert card3d._fit_to_card is True
        assert card3d.table_canvas._crosshair is False

        # Opening a scalar param creates a group-scoped parameters widget on the current tab,
        # and editing it updates in-place without collapsing expanded tree categories.
        diag_item = next(
            (
                plugin.tree_dock.tree.topLevelItem(i)
                for i in range(plugin.tree_dock.tree.topLevelItemCount())
                if "Diagnostics" in plugin.tree_dock.tree.topLevelItem(i).text(0)
            ),
            None,
        )
        if diag_item is not None:
            diag_item.setExpanded(True)
        scalar_tbl = next(t for t in session.definition.tables if t.is_1d)
        scoped_spec = plugin.open_table_widget(scalar_tbl.id)
        assert scoped_spec is not None
        assert scoped_spec.type == "romparams"
        assert scoped_spec.options.get("category") == scalar_tbl.category
        qt_app.processEvents()
        scoped_card = window.workspace_area.canvas._cards[scoped_spec.id]
        assert isinstance(scoped_card, RomParamsWidgetCard)
        rev_p = session.revision
        for tid, ctrl in scoped_card._param_controls:
            if tid == scalar_tbl.id and hasattr(ctrl, "setText"):
                ctrl.setText("+1")
                scoped_card._commit_scalar(tid, ctrl, scalar_tbl.scaling)
                break
        assert session.revision >= rev_p
        if diag_item is not None:
            assert diag_item.isExpanded()

        # 2D & 3D card parity: click-anchored (?) help popovers (no competing hover tooltip) and table-mode Fit toggle.
        from nulz.qt_ui.rom.help_popover import hide_help_popover

        assert card2d._table_help_text
        assert card2d._title_help_btn.toolTip() == ""
        card2d._show_table_help()
        qt_app.processEvents()
        hide_help_popover()
        assert card3d.table_canvas._y_help_btn.objectName() == "HelpBadgeBtn"
        assert card3d.table_canvas.y_axis_tooltip()
        card3d.table_canvas._show_y_axis_help()
        qt_app.processEvents()
        hide_help_popover()
        assert not card2d.fit_btn.isChecked()
        assert card2d.fit_btn.isHidden()
        card2d.view_toggle_btn.setChecked(True)
        qt_app.processEvents()
        assert not card2d.fit_btn.isHidden()

        # Opening a table on a different tab creates a new widget on that tab instead of jumping tabs.
        primary_tab_id = window.workspace.tabs[0].id
        window.select_tab(primary_tab_id)
        qt_app.processEvents()
        new_spec = plugin.open_table_widget(tbl3d.id)
        assert new_spec is not None
        assert window.workspace.active_tab_id == primary_tab_id

        # Shared-axis badge is visible immediately in AxisSetupDialog header.
        shared_tbl = session.definition.table_by_name("Main Ignition Surface")
        assert shared_tbl is not None
        shared_dlg = AxisSetupDialog(
            session, plugin.tracker, shared_tbl.id, window.controller.catalog, parent=window
        )
        assert shared_dlg.shared_badge is not None
        assert "Shared axis" in shared_dlg.shared_badge.text()
        shared_dlg.close()

        # Mirrored table tree badge, card sync badge, and RomInfoDialog resync UI.
        mir_tbl = session.definition.table_by_name("Requested Torque Conversion")
        assert mir_tbl is not None and mir_tbl.has_mirrors
        mir_item = plugin.tree_dock._table_items[mir_tbl.id]
        assert "[2x]" in mir_item.text(0)
        assert "0x00240" in mir_item.toolTip(0) or "0x0240" in mir_item.toolTip(0) or "0x240" in mir_item.toolTip(0)

        spec_mir = plugin.open_table_widget(mir_tbl.id)
        assert spec_mir is not None
        qt_app.processEvents()
        card_mir = window.workspace_area.canvas._cards[spec_mir.id]
        assert isinstance(card_mir, Rom3DWidgetCard)
        assert not card_mir.mirror_badge.isHidden()
        assert "2x Sync" in card_mir.mirror_badge.text()
        assert "240" in card_mir._mirror_help_text.upper()
        assert mir_tbl.y_axis is not None and mir_tbl.y_axis.description
        assert "Y Axis:" in card_mir._table_help_text
        assert mir_tbl.y_axis.description[:24] in card_mir._table_help_text
        y_tip = card_mir.table_canvas.y_axis_tooltip()
        assert mir_tbl.y_axis.description[:24] in y_tip
        assert f"0x{mir_tbl.y_axis.mirrors[0]:06X}" in y_tip

        # AxisSetupDialog displays synced mirror address and axis description.
        mir_axis_dlg = AxisSetupDialog(
            session, plugin.tracker, mir_tbl.id, window.controller.catalog, parent=window
        )
        from PySide6.QtWidgets import QGroupBox

        group_titles = [gb.title() for gb in mir_axis_dlg.findChildren(QGroupBox)]
        assert any("synced:" in title for title in group_titles)
        mir_axis_dlg.close()

        # Corrupt one mirror byte and verify RomInfoDialog surfaces divergence and resyncs it.
        session.working[mir_tbl.mirrors[0]] ^= 0xFF
        info_dlg = RomInfoDialog(session, parent=window, on_changed=plugin._on_rom_edited)
        assert info_dlg.mirror_table is not None
        assert info_dlg.resync_mirrors_btn is not None
        assert info_dlg.resync_mirrors_btn.isEnabled()
        info_dlg._resync_mirrors()
        assert session.check_mirror_parity() == []
        assert not info_dlg.resync_mirrors_btn.isEnabled()
        info_dlg.close()

        # Axis value formatter never emits scientific notation on large ranges.
        from nulz.qt_ui.theme import format_axis_value

        assert format_axis_value(13000.0, 13000.0) == "13000"
        assert "e" not in format_axis_value(12500.0, 12500.0).lower()

        # Persist workspace containing ROM widgets to settings.json and verify restart re-hydration.
        window.commit_workspace(window.workspace)
        window.controller.wait_background(2.0)
    finally:
        window.shutdown()

    # Restart against the existing settings.json on disk (regression test for settings.load kwargs).
    restarted = DashboardMainWindow(plan)
    try:
        plugin2 = install_rom_plugin(restarted)
        assert any(t.name == "ROM Tuning" for t in restarted.workspace.tabs)
        assert plugin2 is not None
    finally:
        restarted.shutdown()

    # Also verify startup with an existing settings.json whose workspace is null.
    legacy_settings = tmp_path / "legacy-settings.json"
    legacy_settings.write_text('{"version": 2, "theme": "dark", "workspace": null}\n', encoding="utf-8")
    plan_legacy = cli.parse_cli(
        ["--demo", "--no-auto-connect", "--no-log-file", "--settings", str(legacy_settings)]
    )
    assert isinstance(plan_legacy, cli.LaunchDashboard)
    win_legacy = DashboardMainWindow(plan_legacy)
    try:
        install_rom_plugin(win_legacy)
        assert [t.name for t in win_legacy.workspace.tabs] == [
            "Overview",
            "Performance",
            "ROM Tuning",
        ]
    finally:
        win_legacy.shutdown()


def test_definition_manager_dialog_xml_float_and_settings_persistence(qt_app, tmp_path):
    """Verify DefinitionManagerDialog, RomRaider XML float/geometry rendering, and restart persistence (#242)."""
    import struct
    from nulz.rom import DefinitionSourceEntry

    xml_path = tmp_path / "subaru_demo.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom>
    <romid>
      <xmlid>SUBBASE</xmlid>
      <memmodel>SH7058</memmodel>
      <endian>big</endian>
      <filesize>256</filesize>
    </romid>
    <table name="Boost Target" type="3D" category="Turbo//Boost" storagetype="float"
           sizex="2" sizey="2" swapxy="true" flipx="true" userlevel="2">
      <scaling units="bar" expression="x" to_byte="x" format="0.00"/>
      <scaling units="PSI" expression="x*14.50377" to_byte="x/14.50377" format="0.0"/>
      <table type="X Axis" name="TPS" storagetype="float" sizex="2">
        <scaling units="%" expression="x" to_byte="x" format="0"/>
      </table>
      <table type="Y Axis" name="RPM" storagetype="float" sizey="2">
        <scaling units="RPM" expression="x" to_byte="x" format="0"/>
      </table>
    </table>
  </rom>
  <rom base="SUBBASE">
    <romid>
      <xmlid>SUBXML1</xmlid>
      <internalidaddress>0004</internalidaddress>
      <internalidstring>SUBXML1</internalidstring>
      <make>Subaru</make>
      <model>Impreza</model>
      <checksummodule>subarudbw</checksummodule>
    </romid>
    <checksum type="subarudbw" start="0x0" end="0x100"/>
    <table name="Boost Target" storageaddress="0x0040">
      <table type="X Axis" storageaddress="0x0020"/>
      <table type="Y Axis" storageaddress="0x0030"/>
    </table>
  </rom>
</roms>
""",
        encoding="utf-8",
    )
    bin_path = tmp_path / "subxml1.bin"
    raw = bytearray(256)
    raw[0x04 : 0x04 + 7] = b"SUBXML1"
    struct.pack_into(">2f", raw, 0x20, 20.0, 80.0)
    struct.pack_into(">2f", raw, 0x30, 2000.0, 5000.0)
    struct.pack_into(">4f", raw, 0x40, 0.8, 1.0, 1.2, 1.5)
    bin_path.write_bytes(bytes(raw))

    settings_path = tmp_path / "settings.json"
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--enable-plugin",
            "subaru",
            "--settings",
            str(settings_path),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)

    json_pack, syn_rom_path = _create_synthetic_rom_and_pack(tmp_path)

    window = DashboardMainWindow(plan)
    try:
        plugin = install_rom_plugin(window)
        assert "rom.def_manager" in window._menu_actions

        # Exercise DefinitionManagerDialog add (nulz-json + XML), reorder, toggle, and apply.
        dlg = DefinitionManagerDialog(plugin.def_manager, parent=window)
        dlg.add_paths([json_pack, xml_path])
        assert dlg.table.rowCount() >= 2
        # Move the newly added XML to priority #1.
        dlg.table.selectRow(dlg.table.rowCount() - 1)
        while dlg.table.currentRow() > 0:
            assert dlg.move_selected(-1)
        assert dlg.result_entries()[0].path == str(xml_path.resolve())
        assert "matchable ROM(s)" in dlg.summary_label.text()

        # Apply configured priority list to plugin (persists to settings.json).
        pack = plugin.apply_definition_sources(dlg.result_entries(), persist=True)
        dlg.close()
        assert "SUBXML1" in pack.rom_ids()
        assert "SYN01" in pack.rom_ids()
        window.controller.wait_background(2.0)

        # Auto-match the synthetic Subaru XML .bin and render 3D float widget + RomInfoDialog.
        session = plugin.open_rom(bin_path, persist=False)
        assert session.definition.rom_id.xmlid == "SUBXML1"
        boost = session.definition.table_by_name("Boost Target")
        assert boost is not None
        spec = plugin.open_table_widget(boost.id)
        assert spec is not None
        qt_app.processEvents()
        card = window.workspace_area.canvas._cards[spec.id]
        assert isinstance(card, Rom3DWidgetCard)
        assert not _render_to_image(card).isNull()
        # Switch scaling to PSI and re-render cleanly.
        session.set_table_scaling(boost.id, "PSI")
        assert not _render_to_image(card).isNull()

        info_dlg = RomInfoDialog(session, parent=window)
        assert "subarudbw" in info_dlg.cs_status.text()
        assert info_dlg.cs_table.rowCount() == 1
        info_dlg.close()

        # Synthetic nulz-json .bin also auto-matches across the same multi-pack manager.
        syn_session = plugin.open_rom(syn_rom_path, persist=False)
        assert syn_session.definition.rom_id.xmlid == "SYN01"
    finally:
        window.shutdown()

    # Restart window and confirm persisted definition_sources reload in priority order.
    restarted = DashboardMainWindow(plan)
    try:
        plugin2 = install_rom_plugin(restarted)
        assert plugin2.pack is not None
        assert plugin2.def_manager.entries()[0] == DefinitionSourceEntry(
            str(xml_path.resolve()), True
        )
        assert plugin2.pack.by_id("SUBXML1") is not None
        assert plugin2.pack.by_id("SYN01") is not None

        # Explicitly clearing all definition sources persists across restart (does not snap back to default).
        plugin2.apply_definition_sources((), persist=True)
        restarted.controller.wait_background(2.0)
        assert plugin2.pack is None
    finally:
        restarted.shutdown()

    cleared = DashboardMainWindow(plan)
    try:
        plugin3 = install_rom_plugin(cleared)
        assert plugin3.pack is None
        assert plugin3.def_manager.entries() == ()
    finally:
        cleared.shutdown()


def test_rom_ui_hardening_empty_switch_unknown_combo_hex_axis_and_checksum_btn(
    qt_app, tmp_path
):
    import struct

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
    <table name="HexAxis2D" type="2D" storageaddress="0x20" storagetype="float" endian="big" sizey="3">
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
        ["--demo", "--no-auto-connect", "--no-log-file", "--settings", str(tmp_path / "settings.json")]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        plugin = install_rom_plugin(window)
        plugin.load_definition_pack(xml_path, persist=False)
        session = plugin.open_rom(bin_path, persist=False)

        # RomParamsWidgetCard handles empty bloblist Switch + unknown combo state without crashing.
        pspec = plugin.open_params_widget()
        assert pspec is not None
        qt_app.processEvents()
        pcard = window.workspace_area.canvas._cards[pspec.id]
        assert isinstance(pcard, RomParamsWidgetCard)
        assert not _render_to_image(pcard).isNull()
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
        ax_dlg.x_table.item(1, 1).setText("0x25")
        ax_dlg._save_and_accept()
        assert session.read_axis_values(hex_tbl.id, "x") == [16.0, 37.0, 48.0]

        # RomInfoDialog disables Verify Export Preview when checksum_layout is None.
        info_dlg = RomInfoDialog(session, parent=window)
        from PySide6.QtWidgets import QPushButton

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
                <table name="NegScalar" type="1D" category="Fueling - A/F Learning" storageaddress="0x10" storagetype="int8">
                  <scaling units="deg" expression="x" to_byte="x" format="0"/>
                </table>
                <table name="High2D" type="2D" category="Fueling - A/F Learning" storageaddress="0x60" storagetype="uint8" sizex="3">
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
            plugin.tree_dock.tree.topLevelItem(i).text(0)
            for i in range(plugin.tree_dock.tree.topLevelItemCount())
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
        assert not _render_to_image(c2).isNull()

        # Round-3 Qt hardening:
        # (a) Rom2DWidgetCard._clear_stale_meta works on missing table (no AttributeError: dirty_label).
        from dataclasses import replace as _dc_replace
        from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge

        assert isinstance(c2, Rom2DWidgetCard)
        c2.update_spec(_dc_replace(c2.spec, options={**c2.spec.options, "table_id": "__missing_table__"}))
        c2._update_meta()
        assert c2.unit_label.text() == ""

        # (b) clear_compare resets open 2D/3D card compare view back to 'current'.
        c2.update_spec(_dc_replace(c2.spec, options={**c2.spec.options, "table_id": high2d.id}))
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
        with pytest.raises(Exception):
            qt_bridge.open_rom(bad_bin, defs_path=neg_xml)
        assert list(plugin.def_manager.entries()) == prev_entries

        # (d) Percent-formatted (0.0%) PclinkMathDialog + RomParamsWidgetCard + AxisSetupDialog + rebuild focus guard.
        pct_xml = tmp_path / "pct.xml"
        pct_xml.write_text(
            """<roms>
              <rom>
                <romid>
                  <xmlid>PCT1</xmlid>
                  <internalidaddress>0</internalidaddress>
                  <internalidstring>PCT1</internalidstring>
                </romid>
                <table name="DutyScalar" type="1D" category="Boost" storageaddress="0x10" storagetype="uint8">
                  <scaling units="Duty" expression="x/255" to_byte="x*255" format="0.0%"/>
                </table>
                <table name="DTCFlag" type="BitwiseSwitch" category="DTC Switches" storageaddress="0x12" storagetype="uint8">
                  <bit position="0" name="P0001"/>
                </table>
                <table name="Pct2D" type="2D" category="Boost" storageaddress="0x20" storagetype="uint8" sizex="3">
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

        # PclinkMathDialog pre-fills plain engineering value without '%' so Enter does not apply +25%.
        pdlg = PclinkMathDialog(psess_a, duty_tbl.id, [(0, 0)], parent=window)
        assert not pdlg.expr_input.text().endswith("%")
        pdlg.close()

        # AxisSetupDialog round-trips 0.0% breakpoints without failing on '%'.
        ax_dlg = AxisSetupDialog(psess_a, plugin.tracker, pct2d_tbl.id, window.controller.catalog, parent=window)
        ax_dlg.unlock_edit_check.setChecked(True)
        ax_dlg.x_table.item(1, 1).setText("40.0%")
        ax_dlg._save_and_accept()
        assert abs(psess_a.read_axis_values(pct2d_tbl.id, "x")[1] - 0.40) < 0.01

        # RomParamsWidgetCard: "30.0%" assigns 0.30 (not +30%), focus_parameter expands collapsed DTC,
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
    """Verify multi-ROM session switcher, cross-ROM compare/copy, tree filters, properties/hex, unit switchers, and unsaved close guard."""
    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QMessageBox
    from nulz.qt_ui.rom.dialogs import RomDiffSummaryDialog, RomInfoDialog, TablePropertiesDialog
    from nulz.qt_ui.rom.plugin import RomWorkbenchPlugin

    pack_xml = tmp_path / "multi_rom.xml"
    pack_xml.write_text(
        """<roms>
          <rom>
            <romid>
              <xmlid>MRA1</xmlid>
              <internalidaddress>0</internalidaddress>
              <internalidstring>MRA1</internalidstring>
            </romid>
            <table name="Main Ignition" type="3D" category="Ignition" userlevel="1" storageaddress="0x10" storagetype="uint8" sizex="2" sizey="2">
              <scaling name="deg" units="deg" expression="x" to_byte="x" format="%.1f"/>
              <scaling name="deg_x2" units="half-deg" expression="x*2" to_byte="x/2" format="%.1f"/>
              <table name="X" type="X Axis" storageaddress="0x18" storagetype="uint8" sizex="2">
                <scaling name="rpm" units="RPM" expression="x*100" to_byte="x/100" format="%.0f"/>
              </table>
              <table name="Y" type="Y Axis" storageaddress="0x1A" storagetype="uint8" sizey="2">
                <scaling name="load" units="kPa" expression="x" to_byte="x" format="%.0f"/>
                <scaling name="load_psi" units="psi" expression="x*0.145" to_byte="x/0.145" format="%.2f"/>
              </table>
            </table>
            <table name="Idle Curve" type="2D" category="Idle" userlevel="3" storageaddress="0x20" storagetype="uint8" sizex="3">
              <scaling name="rpm" units="RPM" expression="x*50" to_byte="x/50" format="%.0f"/>
              <scaling name="krpm" units="kRPM" expression="x*0.05" to_byte="x/0.05" format="%.2f"/>
              <table name="X" type="X Axis" storageaddress="0x24" storagetype="uint8" sizex="3">
                <scaling name="temp_c" units="C" expression="x" to_byte="x" format="%.0f"/>
              </table>
            </table>
            <table name="Boost Limit" type="1D" category="Limits" userlevel="5" storageaddress="0x2C" storagetype="uint8">
              <scaling name="kpa" units="kPa" expression="x" to_byte="x" format="%.1f"/>
              <scaling name="psi" units="psi" expression="x*0.145" to_byte="x/0.145" format="%.2f"/>
            </table>
          </rom>
          <rom>
            <romid>
              <xmlid>MRB2</xmlid>
              <internalidaddress>0</internalidaddress>
              <internalidstring>MRB2</internalidstring>
            </romid>
            <table name="Main Ignition" type="3D" category="Ignition" userlevel="1" storageaddress="0x40" storagetype="uint8" sizex="2" sizey="2">
              <scaling name="deg_half" units="deg" expression="x*0.5" to_byte="x*2" format="%.1f"/>
              <table name="X" type="X Axis" storageaddress="0x48" storagetype="uint8" sizex="2">
                <scaling name="rpm" units="RPM" expression="x*100" to_byte="x/100" format="%.0f"/>
              </table>
              <table name="Y" type="Y Axis" storageaddress="0x4A" storagetype="uint8" sizey="2">
                <scaling name="load" units="kPa" expression="x" to_byte="x" format="%.0f"/>
              </table>
            </table>
            <table name="Idle Curve" type="2D" category="Idle" userlevel="3" storageaddress="0x50" storagetype="uint8" sizex="3">
              <scaling name="rpm" units="RPM" expression="x*50" to_byte="x/50" format="%.0f"/>
              <table name="X" type="X Axis" storageaddress="0x54" storagetype="uint8" sizex="3">
                <scaling name="temp_c" units="C" expression="x" to_byte="x" format="%.0f"/>
              </table>
            </table>
            <table name="Boost Limit" type="1D" category="Limits" userlevel="5" storageaddress="0x5C" storagetype="uint8">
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
        ["--demo", "--no-auto-connect", "--no-log-file", "--settings", str(tmp_path / "settings.json")]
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
        from PySide6.QtWidgets import QLabel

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

        # QtWorkbenchBridge.open_rom reuses existing open session for same path (no unbounded accumulation).
        from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge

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

        # Axis-only edit enables RomDiffSummaryDialog Revert All button and updates chrome indicator.
        from nulz.qt_ui.rom.dialogs import RomDiffSummaryDialog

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

        # Closing/clearing active session hides stale 3D/2D card chrome and resets Params inspector.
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
        # Re-open both ROMs for Stock-Delta preservation, QtWorkbenchBridge reload, and close-guard assertions.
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
        # Re-opening the same active ROM or closing an unrelated inactive ROM keeps Stock-Delta.
        plugin.open_rom(bin_a, persist=False, interactive=False, reuse_existing=True)
        assert plugin._compare_view == "delta"
        assert plugin.close_rom(sid_b, interactive=False) is True
        assert plugin._compare_view == "delta"
        # In-place save + QtWorkbenchBridge.open_rom preserves undo stack and stock baseline.
        from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge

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

        # Unsaved-changes close guard: Cancel -> blocks close; Save -> saves & closes; Discard -> allows window close.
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

        # Edit remaining ROM B, then Discard on window close -> window closes without overwriting bin_b.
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


def test_rom_plugin_autoloads_plugin_bundled_defs_and_respects_user_clear(
    qt_app, tmp_path, monkeypatch
):
    """Fresh profiles auto-load bundled plugin ROM defs, live-refresh on plugin install,
    and respect an explicit user clear in Definition Manager."""
    import json
    from nulz.qt_ui.rom.dialogs import DefinitionManagerDialog

    monkeypatch.delenv("NULZ_ROM_DEFS_PATH", raising=False)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    settings_path = tmp_path / "settings.json"

    def _create_bundled_plugin(target_dir: Path) -> Path:
        defs_dir = target_dir / "data" / "rom-defs"
        defs_dir.mkdir(parents=True)
        (target_dir / "plugin.toml").write_text(
            '[plugin]\nid = "acme.bundled"\nname = "Acme Bundled"\nversion = "1.0.0"\n'
            'api_version = "1.0"\nentrypoint = "entry:create_plugin"\n',
            encoding="utf-8",
        )
        (target_dir / "entry.py").write_text(
            "from nulz.sdk import PluginManifest\n"
            "class _P:\n"
            "    manifest = PluginManifest(plugin_id='acme.bundled', name='Acme Bundled', version='1.0.0')\n"
            "    def register_core(self, ctx):\n"
            "        pass\n"
            "def create_plugin():\n"
            "    return _P()\n",
            encoding="utf-8",
        )
        (target_dir / "data" / "pack.toml").write_text(
            '[pack]\nid = "acme.bundled"\nrom_defs = "rom-defs"\n',
            encoding="utf-8",
        )
        (defs_dir / "bnd1.romdef.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "roms": [
                        {
                            "rom_id": {
                                "xmlid": "BND1",
                                "internal_id_address": 0,
                                "internal_id_string": "BND1_MARK",
                                "ecu_id": "BND1",
                                "file_size": 64,
                            },
                            "tables": [],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return defs_dir

    rom_bin = tmp_path / "bnd1.bin"
    raw = bytearray(64)
    raw[0 : len(b"BND1_MARK")] = b"BND1_MARK"
    rom_bin.write_bytes(bytes(raw))

    # 1) Start with empty plugins_dir -> no definitions loaded yet.
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(settings_path),
            "--plugin-dir",
            str(plugins_dir),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        plugin = install_rom_plugin(window)
        assert plugin.pack is None
        assert not window.controller.settings.definition_sources_configured

        # 2) Install plugin into plugins_dir and trigger live reload -> auto-loads bundled defs.
        defs_dir = _create_bundled_plugin(plugins_dir / "acme_bundled")
        window._reload_plugins_live((), ())
        assert plugin.pack is not None
        assert any(r.rom_id.xmlid == "BND1" for r in plugin.pack.roms)
        assert not window.controller.settings.definition_sources_configured
        sess = plugin.open_rom(rom_bin, persist=False, interactive=False)
        assert sess.definition.rom_id.xmlid == "BND1"

        # 3) User explicitly clears Definition Manager -> persisted empty & respected across reloads.
        plugin.apply_definition_sources((), persist=True)
        assert plugin.pack is None
        assert window.controller.settings.definition_sources_configured is True
        window._reload_plugins_live((), ())
        assert plugin.pack is None

        # 4) DefinitionManagerDialog's Add Default Pack button can re-add bundled plugin defs.
        dlg = DefinitionManagerDialog(
            plugin.def_manager,
            default_packs_provider=plugin._default_definition_candidates,
            parent=window,
        )
        try:
            assert dlg.add_default_btn.isEnabled()
            dlg._add_default_pack()
            assert len(dlg.result_entries()) == 1
            assert Path(dlg.result_entries()[0].path).resolve() == defs_dir.resolve()
            assert not dlg.add_default_btn.isEnabled()
        finally:
            dlg.close()
    finally:
        window.shutdown()

    # 5) Fresh clean profile with plugin already installed -> auto-loads at startup.
    fresh_settings = tmp_path / "fresh-settings.json"
    plan2 = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(fresh_settings),
            "--plugin-dir",
            str(plugins_dir),
        ]
    )
    assert isinstance(plan2, cli.LaunchDashboard)
    window2 = DashboardMainWindow(plan2)
    try:
        plugin2 = install_rom_plugin(window2)
        assert plugin2.pack is not None
        assert any(r.rom_id.xmlid == "BND1" for r in plugin2.pack.roms)
        sess2 = plugin2.open_rom(rom_bin, persist=False, interactive=False)
        assert sess2.definition.rom_id.xmlid == "BND1"
    finally:
        window2.shutdown()
