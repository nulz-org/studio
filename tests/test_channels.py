import unittest

from nulz import channels
from nulz.channels import (
    AlertRule,
    ChannelCatalog,
    ChannelSpec,
    assign_workspace_colors,
    bank_part,
    eval_alert_rule,
    is_channel_alerted,
    is_valid_color_spec,
    numeric_alert_thresholds,
    sanitize_alerts,
    sanitize_alias,
)
from nulz.workspace import TabSpec, WidgetSpec


class ChannelCatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ChannelCatalog.default()

    def test_catalog_exposes_universal_observer_and_gps_channels(self):
        for expected in (
            "engine_rpm",
            "vehicle_speed_kmh",
            "throttle_pct",
            "coolant_temp_c",
            "intake_air_temp_c",
            "engine_load_pct",
            "ignition_timing_deg",
            "afr",
            "stft_pct",
            "ltft_pct",
            "battery_v",
            "manifold_kpa",
            "oil_temp_c",
            "zero_to_100_s",
            "hundred_to_200_s",
            "gps_lat",
            "gps_lon",
            "gps_status",
        ):
            self.assertIn(expected, self.catalog, f"missing channel {expected}")

    def test_aliases_are_unique_and_avoid_reserved_identifiers(self):
        aliases = [spec.alias for spec in self.catalog]
        self.assertEqual(len(aliases), len(set(aliases)))
        for alias in aliases:
            self.assertTrue(alias)
            self.assertNotIn(alias, channels.RESERVED_FORMULA_IDENTIFIERS)
        self.assertEqual(self.catalog.alias_for("engine_rpm"), "rpm")
        self.assertEqual(self.catalog.alias_for("vehicle_speed_kmh"), "vss")
        self.assertEqual(self.catalog.alias_for("coolant_temp_c"), "ect")
        self.assertEqual(self.catalog.alias_for("throttle_pct"), "tps")

    def test_resolve_key_supports_canonical_alias_and_label(self):
        self.assertEqual(self.catalog.resolve_key("coolant_temp_c"), "coolant_temp_c")
        self.assertEqual(self.catalog.resolve_key("ect"), "coolant_temp_c")
        self.assertEqual(
            self.catalog.resolve_key("Coolant temperature", prefer_exact=True),
            "coolant_temp_c",
        )
        self.assertEqual(
            self.catalog.resolve_key("coolant temperature", prefer_exact=True),
            "coolant_temp_c",
        )
        self.assertIsNone(self.catalog.resolve_key("nonexistent_signal"))

    def test_sanitize_alias_handles_digits_punctuation_and_reserved_words(self):
        self.assertEqual(sanitize_alias("0-100 km/h"), "ch_0_100_km_h")
        self.assertEqual(sanitize_alias("min"), "min_ch")
        self.assertEqual(sanitize_alias("  A/F Sensor #1  "), "a_f_sensor_1")
        self.assertEqual(sanitize_alias(""), "ch")

    def test_semantic_lookup_indexes_channel_tags(self):
        cat = ChannelCatalog(
            (
                ChannelSpec("rpm", "Engine speed", "Engine", "RPM", 0, semantics=("engine_speed",)),
                ChannelSpec(
                    "vss", "Vehicle speed", "Vehicle", "km/h", 1, semantics=("vehicle_speed",)
                ),
            )
        )
        engine_spec = cat.find_by_semantic("engine_speed")
        speed_spec = cat.find_by_semantic("VEHICLE_SPEED")
        assert engine_spec is not None
        assert speed_spec is not None
        self.assertEqual(engine_spec.key, "rpm")
        self.assertEqual(speed_spec.key, "vss")
        self.assertIsNone(cat.find_by_semantic("unknown_tag"))

    def test_bank_part_pairs_canonical_keys_and_labels(self):
        self.assertEqual(bank_part("maf_b1"), ("maf", 1))
        self.assertEqual(bank_part("maf_b2"), ("maf", 2))
        self.assertEqual(bank_part("throttle_target_channel_0"), ("throttle_target_channel", 1))
        self.assertEqual(bank_part("throttle_target_channel_1"), ("throttle_target_channel", 2))
        self.assertEqual(bank_part("app1"), ("app", 1))
        self.assertEqual(bank_part("app2"), ("app", 2))
        self.assertEqual(bank_part("custom_a", "Sensor bank 1"), ("sensor", 1))
        self.assertEqual(bank_part("custom_b", "Sensor B2"), ("sensor", 2))
        self.assertIsNone(bank_part("engine_rpm"))


class AlertRuleTest(unittest.TestCase):
    def test_numeric_operators(self):
        self.assertTrue(eval_alert_rule(AlertRule("coolant_temp_c", ">", "100"), 102.5))
        self.assertFalse(eval_alert_rule(AlertRule("coolant_temp_c", ">", "100"), 100.0))
        self.assertTrue(eval_alert_rule(AlertRule("coolant_temp_c", ">=", "100"), 100.0))
        self.assertTrue(eval_alert_rule(AlertRule("stft_pct", "<", "0"), -1.5))
        self.assertTrue(eval_alert_rule(AlertRule("battery_v", "<=", "12.0"), "12.0"))
        self.assertFalse(eval_alert_rule(AlertRule("coolant_temp_c", ">", "100"), None))
        self.assertFalse(eval_alert_rule(AlertRule("coolant_temp_c", ">", "100"), "N/A"))
        self.assertFalse(eval_alert_rule(AlertRule("coolant_temp_c", ">", "0"), True))

    def test_equality_handles_numbers_and_case_insensitive_text(self):
        self.assertTrue(
            eval_alert_rule(
                AlertRule("gps_status", "==", "Fix 3D"),
                "FIX 3D",
            )
        )
        self.assertTrue(
            eval_alert_rule(
                AlertRule("gps_status", "!=", "No Fix"),
                "FIX 3D",
            )
        )
        self.assertTrue(eval_alert_rule(AlertRule("engine_rpm", "==", "4000"), 4000.0))
        self.assertFalse(eval_alert_rule(AlertRule("engine_rpm", "!=", "4000"), "4000.0"))

    def test_wildcard_and_threshold_extraction(self):
        rules = sanitize_alerts(
            [
                {"channel": "*", "op": "<", "value": "20"},
                {"channel": "gps_status", "op": "==", "value": "NO FIX"},
                {"channel": "bad", "op": "<", "value": "not-a-number"},
                {"channel": "", "op": ">", "value": "10"},
            ]
        )
        self.assertEqual(len(rules), 2)
        self.assertTrue(is_channel_alerted(rules, "battery_v", 12))
        self.assertFalse(is_channel_alerted(rules, "battery_v", 25))
        thresholds = numeric_alert_thresholds(rules, "battery_v")
        self.assertEqual(len(thresholds), 1)
        self.assertEqual(thresholds[0][1], 20.0)


class ColorAssignmentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ChannelCatalog.default().with_channels(
            (
                ChannelSpec(key="o2_b1", label="O2 bank 1", group="Fuel & Air", unit="V", digits=3),
                ChannelSpec(key="o2_b2", label="O2 bank 2", group="Fuel & Air", unit="V", digits=3),
            )
        )

    def test_plot_clique_and_bank_pairs_receive_distinct_colors(self):
        tab = TabSpec(
            id="t1",
            name="Main",
            widgets=(
                WidgetSpec(
                    id="p1",
                    type="plot",
                    title="Fuel & Air",
                    ids=("o2_b1", "o2_b2", "afr", "manifold_kpa"),
                    x=0,
                    y=0,
                    w=14,
                    h=8,
                ),
            ),
        )
        result = assign_workspace_colors([tab], self.catalog, color_mode="plots")
        plot_colors = {result.color_for(k) for k in ("o2_b1", "o2_b2", "afr", "manifold_kpa")}
        self.assertEqual(len(plot_colors), 4)
        self.assertNotIn("neutral", plot_colors)
        # Non-visual channel stays neutral in 'plots' mode.
        self.assertEqual(result.color_for("coolant_temp_c"), "neutral")

    def test_color_modes_and_manual_overrides(self):
        tab = TabSpec(id="t1", name="Empty", widgets=())
        significant = assign_workspace_colors([tab], self.catalog, color_mode="significant")
        self.assertNotEqual(significant.color_for("o2_b1"), "neutral")
        self.assertNotEqual(significant.color_for("o2_b1"), significant.color_for("o2_b2"))
        self.assertEqual(significant.color_for("gps_status"), "neutral")

        all_mode = assign_workspace_colors([tab], self.catalog, color_mode="all")
        self.assertNotEqual(all_mode.color_for("gps_status"), "neutral")

        overridden = assign_workspace_colors(
            [tab],
            self.catalog,
            color_mode="significant",
            overrides={
                "o2_b1": "red",
                "o2_b2": "#50D934",
                "engine_rpm": "white",
            },
        )
        self.assertEqual(overridden.color_for("o2_b1"), "red")
        self.assertEqual(overridden.color_for("o2_b2"), "#50d934")
        self.assertEqual(overridden.color_for("engine_rpm"), "neutral")
        self.assertTrue(is_valid_color_spec("#abcdef"))
        self.assertFalse(is_valid_color_spec("#abc"))
        self.assertFalse(is_valid_color_spec("magenta"))


if __name__ == "__main__":
    unittest.main()
