"""Offscreen PySide6 tests for the ROM calibration workbench extension (#225)."""

from __future__ import annotations

import csv
from pathlib import Path
import tempfile

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from tools.can_dashboard import cli
from tools.can_dashboard.qt_ui.rom import (
    ROM_DOCK_ID,
    ROM_MENU_ID,
    install_rom_plugin,
)
from tools.can_dashboard.qt_ui.rom.dialogs import (
    AxisSetupDialog,
    PclinkMathDialog,
    RomDiffSummaryDialog,
    RomInfoDialog,
)
from tools.can_dashboard.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
from tools.can_dashboard.qt_ui.shell import DashboardMainWindow
from tools.can_dashboard.rom import default_definition_pack_path

ROOT = Path(__file__).resolve().parents[3]


def _stock_rom_path(rom_label: str) -> Path:
    registry = ROOT / "rom-images/roms.csv"
    with registry.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row.get("rom") == rom_label:
                return registry.parent / row["path"]
    raise KeyError(rom_label)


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

        # Load definition pack and real JK08A stock ROM.
        pack_path = default_definition_pack_path()
        assert pack_path is not None
        plugin.load_definition_pack(pack_path)
        session = plugin.open_rom(_stock_rom_path("JK08A"))
        assert session.definition.rom_id.xmlid == "JK08A"
        assert "JK08A" in plugin.status_pill.text()
        assert plugin.tree_dock.tree.topLevelItemCount() > 0

        # Open a 3D map, a 2D map, and the Parameters panel.
        tbl3d = session.definition.table_by_name("Map 1 - Exhaust CVTC Target - Main")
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
                    "normalized_load": x_vals[min(i + 2, len(x_vals) - 1)],
                    "stock_rpm": y_vals[min(i + 3, len(y_vals) - 1)],
                    "knock_timing_state": -1.5,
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
        axis_dlg._save_and_accept()

        diff_dlg = RomDiffSummaryDialog(session, parent=window)
        assert diff_dlg.table.rowCount() >= 1

        info_dlg = RomInfoDialog(session, parent=window)
        assert info_dlg.cs_table.rowCount() >= 4
        info_dlg._verify_export_preview()
        assert "VALID" in info_dlg.cs_status.text()

        # Export modified .bin and verify checksums.
        out_bin = plugin.export_rom(tmp_path / "jk08a-export.bin")
        assert out_bin.is_file()
        assert out_bin.stat().st_size == len(session.stock_bytes)
    finally:
        window.shutdown()
