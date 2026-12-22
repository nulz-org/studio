import subprocess
import sys
import unittest

from nulz import presets
from nulz.channels import ChannelCatalog, assign_workspace_colors
from nulz.model import DemoGenerator, TelemetryModel
from nulz.virtuals import VirtualEngine
from nulz.workspace import (
    GRID_COLS,
    Workspace,
    grid_cols_for,
)


class BuiltinPresetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_catalog = ChannelCatalog.default()
        cls.ws = presets.default_workspace()
        cls.engine = VirtualEngine(cls.base_catalog, cls.ws.virtuals)
        cls.catalog = cls.engine.catalog

    def test_builtin_preset_has_starter_tabs_within_28_cols(self):
        self.assertEqual(
            [tab.name for tab in self.ws.tabs],
            ["Overview", "Performance"],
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
        self.assertEqual(all_presets[0].id, "starter-telemetry")
        self.assertEqual(all_presets[0].name, "Starter Telemetry")

    def test_every_channel_in_preset_validates_against_catalog_and_virtuals(self):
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
        self.assertNotEqual(colors.color_for("engine_rpm"), colors.color_for("throttle_pct"))

    def test_default_virtuals_evaluate_on_live_demo_model(self):
        model = TelemetryModel()
        demo = DemoGenerator()
        for step_idx in range(1, 16):
            snap = demo.step(0.1, received_monotonic=step_idx * 0.1)
            model.ingest_snapshot(snap)
        self.assertGreater(model.stats(now=2.0).completed_groups, 0)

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

    def test_core_modules_import_without_gui_toolkits(self):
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
from nulz import channels, extensions, presets, settings, virtuals, workspace
catalog = channels.ChannelCatalog.default()
ws = presets.default_workspace()
engine = virtuals.VirtualEngine(catalog, ws.virtuals)
assert len(ws.tabs) == 2
assert engine.error_for("fx:total_trim_pct") is None
assert engine.error_for("fx:lambda_eq") is None
assert extensions.default_widget_registry().has("plot")
assert settings.effective_workspace(settings.Settings()).tabs
"""
        result = subprocess.run(
            [sys.executable, "-c", code],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
