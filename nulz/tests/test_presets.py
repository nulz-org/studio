import subprocess
import sys
import unittest

from tools.can_dashboard import presets
from tools.can_dashboard.channels import ChannelCatalog, assign_workspace_colors
from tools.can_dashboard.model import DashboardModel, DemoGenerator
from tools.can_dashboard.virtuals import VirtualEngine
from tools.can_dashboard.workspace import (
    GRID_COLS,
    Workspace,
    grid_cols_for,
)


class BuiltinPresetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_catalog = ChannelCatalog.from_profile()
        cls.ws = presets.default_workspace()
        cls.engine = VirtualEngine(cls.base_catalog, cls.ws.virtuals)
        cls.catalog = cls.engine.catalog

    def test_builtin_preset_has_four_thematic_tabs_within_28_cols(self):
        self.assertEqual(
            [tab.name for tab in self.ws.tabs],
            ["Street", "Fuel & Airflow", "Ignition & Knock", "Rolling Launch"],
        )
        self.assertEqual(self.ws.active_tab_id, self.ws.tabs[0].id)
        for tab in self.ws.tabs:
            self.assertEqual(grid_cols_for(tab.widgets), GRID_COLS)
            self.assertGreater(len(tab.widgets), 0)

        # Strict JSON round-trip verifies zero overlaps, bounds, and IDs.
        reloaded = Workspace.from_json(self.ws.to_json())
        self.assertEqual(reloaded, self.ws)

        all_presets = presets.builtin_presets()
        self.assertEqual(len(all_presets), 1)
        self.assertTrue(all_presets[0].builtin)

    def test_every_channel_in_preset_validates_against_live_schema_and_virtuals(self):
        for param in self.ws.virtuals:
            self.assertIsNone(
                self.engine.error_for(param.key),
                f"virtual {param.key} failed: {self.engine.error_for(param.key)}",
            )

        for tab in self.ws.tabs:
            for widget in tab.widgets:
                for key in widget.ids:
                    self.assertIn(
                        key,
                        self.catalog,
                        f"{tab.name}/{widget.id} references unknown channel {key!r}",
                    )
                for pane in widget.options.get("panes", ()):
                    for key in pane:
                        self.assertIn(
                            key,
                            widget.ids,
                            f"{tab.name}/{widget.id} pane key {key!r} not in widget.ids",
                        )
                for rule in widget.alerts:
                    if rule.channel != "*":
                        self.assertIn(
                            rule.channel,
                            self.catalog,
                            f"{tab.name}/{widget.id} alert channel {rule.channel!r} unknown",
                        )

        colors = assign_workspace_colors(self.ws.tabs, self.catalog)
        self.assertNotEqual(colors.color_for("maf_b1"), colors.color_for("maf_b2"))

    def test_default_virtuals_evaluate_on_live_demo_model(self):
        model = DashboardModel()
        demo = DemoGenerator()
        for tick in range(1, 16):
            for frame in demo.stock_context(tick):
                model.process_frame(frame)
            for frame in demo.group(tick):
                model.process_frame(frame)
        self.assertTrue(model.schema_verified)

        values = self.engine.evaluate_all(model.value)
        for param in self.ws.virtuals:
            self.assertIsNotNone(
                values[param.key],
                f"default virtual {param.key} evaluated to None on demo stream",
            )

    def test_deleting_every_tab_produces_valid_empty_workspace(self):
        empty = Workspace(
            version=self.ws.version,
            active_tab_id=None,
            tabs=(),
            color_mode=self.ws.color_mode,
            colors=dict(self.ws.colors),
            virtuals=self.ws.virtuals,
        )
        self.assertTrue(empty.is_empty)
        self.assertEqual(Workspace.from_json(empty.to_json()), empty)

    def test_package_3_modules_import_without_gui_toolkits(self):
        code = """
import importlib.abc
import sys

BLOCKED = ("tkinter", "_tkinter", "PySide6", "shiboken6", "PyQt6", "PyQt5")

class _BlockGui(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        root = fullname.split(".", 1)[0]
        if root in BLOCKED:
            raise ModuleNotFoundError(f"blocked GUI toolkit: {fullname}")
        return None

sys.meta_path.insert(0, _BlockGui())
from tools.can_dashboard import channels, extensions, presets, settings, virtuals, workspace
catalog = channels.ChannelCatalog.from_profile()
ws = presets.default_workspace()
engine = virtuals.VirtualEngine(catalog, ws.virtuals)
assert len(ws.tabs) == 4
assert engine.error_for("fx:maf_avg") is None
assert extensions.default_widget_registry().has("plot")
assert settings.effective_workspace(settings.Settings()).tabs
"""
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
