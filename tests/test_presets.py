import subprocess
import sys
import unittest

from nulz import presets, settings
from nulz.channels import ChannelCatalog, assign_workspace_colors
from nulz.model import DemoGenerator, TelemetryModel, demo_channels
from nulz.plugins.api import PresetProvider, PresetRegistry
from nulz.virtuals import VirtualEngine
from nulz.workspace import (
    GRID_COLS,
    SessionPreset,
    TabSpec,
    WidgetSpec,
    Workspace,
    grid_cols_for,
)

EXPECTED_DEMO_TABS = [
    "Overview",
    "Fuel",
    "Ignition & Knock",
    "Boost & VVT",
    "Transient & Idle",
    "Safety & Pressures",
    "Pull & Dyno",
    "Dynamics",
]


class BuiltinPresetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_catalog = ChannelCatalog(demo_channels())
        cls.ws = presets.default_workspace()
        cls.engine = VirtualEngine(cls.base_catalog, cls.ws.virtuals)
        cls.catalog = cls.engine.catalog

    def test_builtin_preset_has_eight_demo_tabs_within_28_cols(self):
        self.assertEqual(presets.BUILTIN_PRESET_ID, "demo-preset")
        self.assertEqual(presets.BUILTIN_PRESET_NAME, "Demo Preset")
        self.assertEqual([tab.name for tab in self.ws.tabs], EXPECTED_DEMO_TABS)
        self.assertEqual(self.ws.active_tab_id, self.ws.tabs[0].id)
        for tab in self.ws.tabs:
            self.assertEqual(grid_cols_for(tab.widgets), GRID_COLS)
            self.assertGreater(len(tab.widgets), 0)
            for idx, first in enumerate(tab.widgets):
                for second in tab.widgets[idx + 1 :]:
                    self.assertFalse(
                        first.rect.overlaps(second.rect),
                        f"overlap in {tab.name}: {first.id} vs {second.id}",
                    )

        # Strict JSON round-trip verifies zero overlaps, bounds, and IDs.
        reloaded = Workspace.from_json(self.ws.to_json())
        self.assertEqual(reloaded, self.ws)

        all_presets = presets.builtin_presets()
        self.assertEqual(len(all_presets), 1)
        self.assertTrue(all_presets[0].builtin)
        self.assertEqual(all_presets[0].id, "demo-preset")
        self.assertEqual(all_presets[0].name, "Demo Preset")

    def test_demo_preset_virtuals_alerts_and_road_dyno_config(self):
        virtuals = presets.default_virtuals()
        self.assertEqual(len(virtuals), 8)
        self.assertEqual(
            [vp.key for vp in virtuals],
            [
                "fx:total_trim_pct",
                "fx:lambda_eq",
                "fx:lambda_error_pct",
                "fx:afr_error",
                "fx:manifold_gauge_kpa",
                "fx:boost_error_kpa",
                "fx:diff_fuel_pressure_kpa",
                "fx:rear_slip_pct",
            ],
        )

        widgets_by_id = {w.id: w for tab in self.ws.tabs for w in tab.widgets}

        # Compound alert_mode="all" cards guard load-gated AFR and running pressures.
        for wid in ("ovr-afr", "fuel-afr", "ign-afr", "saf-oilp", "saf-diff-fp"):
            w = widgets_by_id[wid]
            self.assertEqual(w.alert_mode, "all", f"{wid} must use alert_mode='all'")
            self.assertGreaterEqual(len(w.alerts), 2, f"{wid} must carry compound alerts")

        # Unconditional summary tables use alert_mode="any".
        for wid in ("ovr-temps-table", "saf-summary-table"):
            w = widgets_by_id[wid]
            self.assertEqual(w.alert_mode, "any", f"{wid} must use alert_mode='any'")
            self.assertGreaterEqual(len(w.alerts), 3)

        # Road Dyno widget binds to generic_coupe matching DemoGenerator physics.
        dyno_widget = widgets_by_id["pd-road-dyno"]
        self.assertEqual(dyno_widget.type, "road_dyno")
        self.assertEqual(dyno_widget.options.get("preset"), "generic_coupe")

        # Dynamics G-Force & Slip Balance mixes G and % channels, so it uses per-channel scaling.
        g_bars = widgets_by_id["dyn-g-bars"]
        self.assertEqual(g_bars.ids, ("lateral_g", "longitudinal_g", "fx:rear_slip_pct"))
        self.assertEqual(g_bars.options.get("scaleMode"), "per-channel")
        self.assertNotIn("min", g_bars.options)
        self.assertNotIn("max", g_bars.options)

    def test_every_channel_in_preset_validates_against_demo_catalog_and_virtuals(self):
        for param in self.ws.virtuals:
            self.assertIsNone(
                self.engine.error_for(param.key),
                f"virtual {param.key} failed: {self.engine.error_for(param.key)}",
            )

        referenced_keys: set[str] = set()
        for tab in self.ws.tabs:
            for widget in tab.widgets:
                for key in widget.ids:
                    referenced_keys.add(key)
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

        self.assertGreaterEqual(len(referenced_keys), 47)
        colors = assign_workspace_colors(self.ws.tabs, self.catalog)
        self.assertNotEqual(colors.color_for("engine_rpm"), colors.color_for("throttle_pct"))

    def test_default_virtuals_and_all_widget_channels_are_live_on_demo_model(self):
        model = TelemetryModel()
        demo = DemoGenerator()
        for step_idx in range(1, 16):
            snap = demo.step(0.1, received_monotonic=step_idx * 0.1)
            model.ingest_snapshot(snap)
        self.assertGreater(model.stats(now=2.0).completed_groups, 0)

        fx_values = self.engine.evaluate_all(model.value)
        for param in self.ws.virtuals:
            self.assertIsNotNone(
                fx_values[param.key],
                f"default virtual {param.key} evaluated to None on demo stream",
            )

        for tab in self.ws.tabs:
            for widget in tab.widgets:
                for key in widget.ids:
                    val = fx_values.get(key) if key.startswith("fx:") else model.value(key)
                    self.assertIsNotNone(
                        val,
                        f"{tab.name}/{widget.id} channel {key!r} is not live on demo stream",
                    )

    def test_effective_workspace_returns_demo_preset_even_when_plugin_registers_preset(self):
        plugin_ws = Workspace(
            active_tab_id="plug-tab",
            tabs=(
                TabSpec(
                    id="plug-tab",
                    name="Plugin Tab",
                    widgets=(
                        WidgetSpec(
                            id="pw-1",
                            type="instrument",
                            title="Plugin RPM",
                            ids=("plugin_rpm",),
                            x=0,
                            y=0,
                            w=4,
                            h=3,
                        ),
                    ),
                ),
            ),
        )

        class _PluginPresetProvider(PresetProvider):
            provider_id = "acme.plugin_presets"
            display_name = "Acme Plugin Presets"

            def presets(self) -> tuple[SessionPreset, ...]:
                return (
                    SessionPreset(
                        id="acme-default",
                        name="Acme Default",
                        workspace=plugin_ws,
                        description="Plugin-registered preset",
                        builtin=True,
                    ),
                )

        reg = PresetRegistry((_PluginPresetProvider(),))
        eff = settings.effective_workspace(settings.Settings(), preset_registry=reg)
        self.assertEqual(eff, presets.default_workspace())
        self.assertEqual([tab.name for tab in eff.tabs], EXPECTED_DEMO_TABS)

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
from nulz import channels, extensions, model, presets, settings, virtuals, workspace
assert len(channels.ChannelCatalog.default()) == 0
catalog = channels.ChannelCatalog(model.demo_channels())
ws = presets.default_workspace()
engine = virtuals.VirtualEngine(catalog, ws.virtuals)
assert len(ws.tabs) == 8
assert len(ws.virtuals) == 8
for vp in ws.virtuals:
    assert engine.error_for(vp.key) is None
assert extensions.default_widget_registry().has("plot")
assert len(settings.effective_workspace(settings.Settings()).tabs) == 8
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
