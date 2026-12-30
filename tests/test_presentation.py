import unittest

from nulz import descriptions, presentation


def panel_rows(layout):
    return {title: metrics for _tab, panels in layout.tabs for title, metrics in panels}


class PresentationTest(unittest.TestCase):
    def test_every_panel_metric_takes_its_place_in_order(self):
        layout = presentation.build()
        rows = panel_rows(layout)
        self.assertEqual(
            list(rows.keys()),
            [
                "Engine & Load",
                "Fuel & Air",
                "Temperatures & Supply",
            ],
        )
        self.assertNotIn("Performance", rows)
        engine_keys = [m.key for m in rows["Engine & Load"]]
        self.assertEqual(
            engine_keys,
            [
                "engine_rpm",
                "vehicle_speed_kmh",
                "throttle_pct",
                "engine_load_pct",
                "ignition_timing_deg",
            ],
        )
        hero_keys = {m.key for m in layout.hero}
        self.assertNotIn("zero_to_100_s", hero_keys)
        self.assertNotIn("hundred_to_200_s", hero_keys)
        self.assertNotIn("zero_to_100_s", presentation.OPTIONAL_HERO_KEYS)
        self.assertNotIn("hundred_to_200_s", presentation.OPTIONAL_HERO_KEYS)

    def test_metrics_expose_expected_units_and_digits(self):
        rows = panel_rows(presentation.build())
        metrics = {metric.key: metric for panel in rows.values() for metric in panel}
        self.assertEqual(metrics["engine_rpm"].unit, "RPM")
        self.assertEqual(metrics["engine_rpm"].digits, 0)
        self.assertEqual(metrics["coolant_temp_c"].unit, "degC")
        self.assertEqual(metrics["afr"].unit, "AFR")
        self.assertEqual(metrics["afr"].digits, 2)
        self.assertEqual(metrics["battery_v"].unit, "V")
        self.assertEqual(metrics["manifold_kpa"].unit, "kPa")

    def test_hero_cards_show_the_metric_label_in_capitals(self):
        hero = {metric.key: metric for metric in presentation.build().hero}
        self.assertEqual(hero["coolant_temp_c"].label, "COOLANT")
        self.assertEqual(hero["coolant_temp_c"].unit, "degC")
        self.assertEqual(hero["engine_rpm"].label, "ENGINE SPEED")
        self.assertEqual(hero["afr"].label, "AFR")

    def test_the_default_hero_row_leaves_the_optional_cards_out(self):
        layout = presentation.build()
        self.assertEqual(
            layout.default_hero,
            (
                "engine_rpm",
                "vehicle_speed_kmh",
                "throttle_pct",
                "engine_load_pct",
                "ignition_timing_deg",
                "afr",
                "coolant_temp_c",
            ),
        )
        self.assertEqual(presentation.default().default_hero, layout.default_hero)
        for optional_key in presentation.OPTIONAL_HERO_KEYS:
            self.assertNotIn(optional_key, layout.default_hero)

    def test_descriptions_cover_universal_channels_and_support_overrides(self):
        layout = presentation.build(
            extra_descriptions={"custom_sensor": "External wideband sensor"}
        )
        self.assertEqual(
            layout.describe("engine_rpm"),
            descriptions.describe("engine_rpm"),
        )
        self.assertTrue(layout.describe("coolant_temp_c"))
        self.assertEqual(layout.describe("custom_sensor"), "External wideband sensor")
        self.assertEqual(layout.describe("unknown"), "")


if __name__ == "__main__":
    unittest.main()
