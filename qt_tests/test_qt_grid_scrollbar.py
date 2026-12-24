"""Offscreen PySide6 tests verifying adaptive workspace grid width and horizontal scrollbars."""

from __future__ import annotations

import unittest

from PySide6.QtCore import Qt

from nulz.extensions import default_widget_registry
from nulz.qt_ui.grid import GRID_MIN_COLS, WidgetFactoryRegistry, WorkspaceArea
from nulz.qt_ui.theme import ensure_fusion_style
from nulz.qt_ui.widgets import register_telemetry_widgets
from nulz.workspace import TabSpec, WidgetSpec, Workspace
from qt_tests._qt_workbench_helpers import ensure_qt_app


def _make_workspace(widgets: tuple[WidgetSpec, ...]) -> Workspace:
    tab = TabSpec(id="tab-grid", name="Grid", widgets=widgets)
    return Workspace(version=1, tabs=(tab,), active_tab_id=tab.id)


class QtWorkspaceGridScrollbarTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()
        ensure_fusion_style()

    def _pump(self, rounds: int = 4) -> None:
        for _ in range(rounds):
            self.app.processEvents()

    def test_base_28_col_grid_never_overflows_horizontally_on_narrow_or_tall_viewports(
        self,
    ) -> None:
        reg = register_telemetry_widgets(WidgetFactoryRegistry(default_widget_registry()))
        area = WorkspaceArea(reg)
        try:
            # Fill full 28-column width and tall vertical height so classic vbar shows.
            widgets = (
                WidgetSpec(
                    id="w-top-left",
                    type="instrument",
                    title="RPM",
                    ids=("engine_rpm",),
                    x=0,
                    y=0,
                    w=14,
                    h=8,
                ),
                WidgetSpec(
                    id="w-top-right",
                    type="instrument",
                    title="COOLANT",
                    ids=("coolant_temp_c",),
                    x=14,
                    y=0,
                    w=14,
                    h=8,
                ),
                WidgetSpec(
                    id="w-bottom",
                    type="plot",
                    title="TRACE",
                    ids=("engine_rpm",),
                    x=0,
                    y=24,
                    w=28,
                    h=18,
                ),
            )
            area.sync_workspace(_make_workspace(widgets))
            area.show()

            # Test narrow viewports well under the former 1060px clamp (e.g. 125%-150% Windows DPI).
            for win_w, win_h in ((960, 420), (800, 380), (640, 360), (1050, 400)):
                area.resize(win_w, win_h)
                self._pump()
                vp_w = area.scroll.viewport().width()
                self.assertGreater(vp_w, 0)
                self.assertGreater(area.scroll.verticalScrollBar().maximum(), 0)
                self.assertTrue(area.scroll.verticalScrollBar().isVisible())
                self.assertLessEqual(
                    area.canvas.width(),
                    vp_w,
                    f"canvas {area.canvas.width()}px exceeded viewport {vp_w}px at {win_w}x{win_h}",
                )
                self.assertEqual(area.scroll.horizontalScrollBar().maximum(), 0)
                self.assertFalse(area.scroll.horizontalScrollBar().isVisible())
                self.assertEqual(
                    area.scroll.horizontalScrollBarPolicy(),
                    Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
                )
                # Every card inside the 28-col base grid fits inside the viewport width.
                for card in area.canvas.cards():
                    self.assertLessEqual(card.geometry().right() + 1, vp_w)
        finally:
            area.close()
            area.deleteLater()
            self._pump()

    def test_horizontal_scrolling_activates_only_beyond_base_grid_columns(self) -> None:
        reg = register_telemetry_widgets(WidgetFactoryRegistry(default_widget_registry()))
        area = WorkspaceArea(reg)
        try:
            area.resize(840, 460)
            area.show()
            self._pump()

            wide_widget = WidgetSpec(
                id="w-wide",
                type="plot",
                title="WIDE",
                ids=("engine_rpm",),
                x=GRID_MIN_COLS - 4,
                y=0,
                w=12,  # right = 36 > 28
                h=10,
            )
            area.sync_workspace(_make_workspace((wide_widget,)))
            self._pump()

            self.assertGreater(area.canvas.cols, GRID_MIN_COLS)
            self.assertEqual(
                area.scroll.horizontalScrollBarPolicy(),
                Qt.ScrollBarPolicy.ScrollBarAsNeeded,
            )
            self.assertGreater(area.canvas.width(), area.scroll.viewport().width())
            self.assertGreater(area.scroll.horizontalScrollBar().maximum(), 0)

            # Moving back within base 28 columns hides horizontal scroll cleanly.
            fit_widget = wide_widget.with_rect(wide_widget.rect.__class__(0, 0, GRID_MIN_COLS, 10))
            area.sync_workspace(_make_workspace((fit_widget,)))
            self._pump()

            self.assertEqual(area.canvas.cols, GRID_MIN_COLS)
            self.assertLessEqual(area.canvas.width(), area.scroll.viewport().width())
            self.assertEqual(area.scroll.horizontalScrollBar().maximum(), 0)
            self.assertFalse(area.scroll.horizontalScrollBar().isVisible())
        finally:
            area.close()
            area.deleteLater()
            self._pump()


if __name__ == "__main__":
    unittest.main()
