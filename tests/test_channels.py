import unittest

from nulz import channels
from nulz.channels import (
    AlertRule,
    ChannelCatalog,
    ChannelSpec,
    assign_workspace_colors,
    bank_part,
    eval_alert_rule,
    evaluate_alert_rules,
    format_alert_rule,
    is_channel_alerted,
    is_valid_color_spec,
    numeric_alert_thresholds,
    sanitize_alert_mode,
    sanitize_alerts,
    sanitize_alias,
)
from nulz.model import demo_channels
from nulz.workspace import TabSpec, WidgetSpec


class ChannelCatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ChannelCatalog(demo_channels())

    def test_default_catalog_is_empty(self):
        empty = ChannelCatalog.default()
        self.assertEqual(len(empty), 0)
        self.assertEqual(empty.keys(), ())
        for removed in (
            "engine_rpm",
            "vehicle_speed_kmh",
            "coolant_temp_c",
            "zero_to_100_s",
            "hundred_to_200_s",
            "gps_lat",
            "gps_lon",
            "gps_status",
        ):
            self.assertNotIn(removed, empty)

    def test_demo_catalog_exposes_demo_channels_without_observer_or_gps(self):
        self.assertEqual(len(self.catalog), 47)
        for expected in (
            "engine_rpm",
            "vehicle_speed_kmh",
            "throttle_pct",
            "coolant_temp_c",
            "intake_air_temp_c",
            "engine_load_pct",
            "ignition_timing_deg",
            "afr",
            "target_afr",
            "stft_pct",
            "ltft_pct",
            "maf_gps",
            "battery_v",
            "manifold_kpa",
            "oil_temp_c",
            "oil_pressure_kpa",
            "fuel_pressure_kpa",
            "lateral_g",
            "wheel_speed_fl_kmh",
        ):
            self.assertIn(expected, self.catalog, f"missing channel {expected}")
        for absent in ("zero_to_100_s", "hundred_to_200_s", "gps_lat", "gps_lon", "gps_status"):
            self.assertNotIn(absent, self.catalog)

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

    def test_range_operators_between_and_outside(self):
        lean_band = AlertRule("measured_afr_b1", "between", "15.5", "30")
        self.assertFalse(eval_alert_rule(lean_band, 14.7))
        self.assertTrue(eval_alert_rule(lean_band, 15.5))
        self.assertTrue(eval_alert_rule(lean_band, 16.4))
        self.assertTrue(eval_alert_rule(lean_band, 30.0))
        self.assertFalse(eval_alert_rule(lean_band, 30.01))
        self.assertFalse(eval_alert_rule(lean_band, 99.9))
        self.assertFalse(eval_alert_rule(lean_band, None))
        self.assertFalse(eval_alert_rule(lean_band, "N/A"))
        self.assertFalse(eval_alert_rule(lean_band, True))

        # Compact "min..max" string syntax works directly and serializes canonically.
        compact_band = AlertRule("measured_afr_b1", "between", "15.5..30")
        self.assertTrue(eval_alert_rule(compact_band, 18.0))
        self.assertFalse(eval_alert_rule(compact_band, 35.0))
        self.assertEqual(
            compact_band.to_dict(),
            {"channel": "measured_afr_b1", "op": "between", "value": "15.5", "value_max": "30"},
        )

        volt_outside = AlertRule("battery_v", "outside", "12.0", "14.8")
        self.assertTrue(eval_alert_rule(volt_outside, 11.9))
        self.assertFalse(eval_alert_rule(volt_outside, 12.0))
        self.assertFalse(eval_alert_rule(volt_outside, 13.8))
        self.assertFalse(eval_alert_rule(volt_outside, 14.8))
        self.assertTrue(eval_alert_rule(volt_outside, 14.9))

        # Negative bounds and degenerate equal bounds.
        neg_band = AlertRule("stft_pct", "between", "-10", "-2")
        self.assertTrue(eval_alert_rule(neg_band, -5.0))
        self.assertFalse(eval_alert_rule(neg_band, 0.0))

        eq_between = AlertRule("coolant_temp_c", "between", "90", "90")
        self.assertTrue(eval_alert_rule(eq_between, 90.0))
        self.assertFalse(eval_alert_rule(eq_between, 90.1))

        eq_outside = AlertRule("coolant_temp_c", "outside", "90", "90")
        self.assertFalse(eval_alert_rule(eq_outside, 90.0))
        self.assertTrue(eval_alert_rule(eq_outside, 89.9))

        # Invalid ranges fail closed.
        self.assertFalse(eval_alert_rule(AlertRule("afr", "between", "30", "15.5"), 20.0))
        self.assertFalse(eval_alert_rule(AlertRule("afr", "between", "15.5", ""), 20.0))
        self.assertFalse(eval_alert_rule(AlertRule("afr", "outside", "bad", "30"), 5.0))

    def test_range_sanitization_serialization_and_thresholds(self):
        rules = sanitize_alerts(
            [
                {"channel": "measured_afr_b1", "op": "between", "value": "15.5", "value_max": "30"},
                {"channel": "battery_v", "op": "outside", "min": "12.0", "max": "14.8"},
                {"channel": "stft_pct", "op": "between", "value": "-10..-2"},
                {"channel": "coolant_temp_c", "op": "between", "value": "90", "value_max": "90"},
                {"channel": "bad_order", "op": "between", "value": "30", "value_max": "15.5"},
                {"channel": "missing_max", "op": "between", "value": "15.5"},
                {"channel": "bad_num", "op": "outside", "value": "12", "value_max": "nan"},
                {"channel": "engine_rpm", "op": ">", "value": "6500"},
            ]
        )
        self.assertEqual(len(rules), 5)
        self.assertEqual(
            rules[0].to_dict(),
            {"channel": "measured_afr_b1", "op": "between", "value": "15.5", "value_max": "30"},
        )
        self.assertEqual(
            rules[1].to_dict(),
            {"channel": "battery_v", "op": "outside", "value": "12.0", "value_max": "14.8"},
        )
        self.assertEqual(
            rules[2].to_dict(),
            {"channel": "stft_pct", "op": "between", "value": "-10", "value_max": "-2"},
        )
        self.assertEqual(
            rules[4].to_dict(),
            {"channel": "engine_rpm", "op": ">", "value": "6500"},
        )
        # Roundtrip through to_dict -> sanitize_alerts.
        self.assertEqual(sanitize_alerts([r.to_dict() for r in rules]), rules)

        self.assertEqual(format_alert_rule(rules[0], "AFR B1"), "AFR B1 between 15.5..30")
        self.assertEqual(format_alert_rule(rules[4]), "> 6500")

        afr_thresholds = numeric_alert_thresholds(rules, "measured_afr_b1")
        self.assertEqual([th for _r, th in afr_thresholds], [15.5, 30.0])

        volt_thresholds = numeric_alert_thresholds(rules, "battery_v")
        self.assertEqual([th for _r, th in volt_thresholds], [12.0, 14.8])

        # Equal bounds emit only one threshold line.
        eq_thresholds = numeric_alert_thresholds(rules, "coolant_temp_c")
        self.assertEqual([th for _r, th in eq_thresholds], [90.0])

    def test_any_and_all_alert_match_modes(self):
        self.assertEqual(sanitize_alert_mode(None), "any")
        self.assertEqual(sanitize_alert_mode("invalid"), "any")
        self.assertEqual(sanitize_alert_mode("ALL"), "all")
        self.assertEqual(sanitize_alert_mode(" any "), "any")

        # Empty rules never trigger in either mode.
        self.assertFalse(evaluate_alert_rules((), {"afr": 20.0}, mode="any"))
        self.assertFalse(evaluate_alert_rules((), {"afr": 20.0}, mode="all"))
        self.assertFalse(is_channel_alerted((), "afr", 20.0, mode="all"))

        # Single-channel multi-rule AND: AFR > 15.5 AND AFR < 30 ignores out-of-scope DFCO.
        bounded_rules = (
            AlertRule("measured_afr_b1", ">", "15.5"),
            AlertRule("measured_afr_b1", "<", "30"),
        )
        self.assertFalse(is_channel_alerted(bounded_rules, "measured_afr_b1", 14.7, mode="all"))
        self.assertTrue(is_channel_alerted(bounded_rules, "measured_afr_b1", 16.5, mode="all"))
        self.assertFalse(is_channel_alerted(bounded_rules, "measured_afr_b1", 35.0, mode="all"))
        # Under ANY (OR), either rule triggers.
        self.assertTrue(is_channel_alerted(bounded_rules, "measured_afr_b1", 14.7, mode="any"))
        self.assertTrue(is_channel_alerted(bounded_rules, "measured_afr_b1", 35.0, mode="any"))

        # Multi-channel AND: RPM > 3000 AND measured_afr_b1 between 15.5..30.
        multi_rules = (
            AlertRule("engine_rpm", ">", "3000"),
            AlertRule("measured_afr_b1", "between", "15.5", "30"),
        )
        self.assertFalse(
            evaluate_alert_rules(
                multi_rules,
                {"engine_rpm": 2200.0, "measured_afr_b1": 16.2},
                widget_channels=("engine_rpm", "measured_afr_b1"),
                mode="all",
            )
        )
        self.assertFalse(
            evaluate_alert_rules(
                multi_rules,
                {"engine_rpm": 4500.0, "measured_afr_b1": 35.0},
                widget_channels=("engine_rpm", "measured_afr_b1"),
                mode="all",
            )
        )
        self.assertTrue(
            evaluate_alert_rules(
                multi_rules,
                {"engine_rpm": 4500.0, "measured_afr_b1": 16.2},
                widget_channels=("engine_rpm", "measured_afr_b1"),
                mode="all",
            )
        )
        self.assertTrue(
            evaluate_alert_rules(
                multi_rules,
                {"engine_rpm": 2200.0, "measured_afr_b1": 16.2},
                widget_channels=("engine_rpm", "measured_afr_b1"),
                mode="any",
            )
        )

        # Wildcard '*' rules with widget_channels.
        wildcard_rules = (
            AlertRule("*", "between", "15.5", "30"),
            AlertRule("engine_rpm", ">", "3000"),
        )
        self.assertFalse(
            evaluate_alert_rules(
                wildcard_rules,
                {"engine_rpm": 4500.0, "afr_b1": 14.7, "afr_b2": 35.0},
                widget_channels=("afr_b1", "afr_b2"),
                mode="all",
            )
        )
        self.assertTrue(
            evaluate_alert_rules(
                wildcard_rules,
                {"engine_rpm": 4500.0, "afr_b1": 14.7, "afr_b2": 16.8},
                widget_channels=("afr_b1", "afr_b2"),
                mode="all",
            )
        )
        self.assertFalse(
            evaluate_alert_rules(
                wildcard_rules,
                {"engine_rpm": 4500.0},
                widget_channels=(),
                mode="all",
            )
        )

        # Multiple wildcard rules under ALL must match simultaneously on the same channel.
        multi_wildcard_rules = (
            AlertRule("*", ">", "15.5"),
            AlertRule("*", "<", "30"),
        )
        self.assertFalse(
            evaluate_alert_rules(
                multi_wildcard_rules,
                {"afr_b1": 35.0, "afr_b2": 14.7},
                widget_channels=("afr_b1", "afr_b2"),
                mode="all",
            )
        )
        self.assertTrue(
            evaluate_alert_rules(
                multi_wildcard_rules,
                {"afr_b1": 16.5, "afr_b2": 14.7},
                widget_channels=("afr_b1", "afr_b2"),
                mode="all",
            )
        )


class ColorAssignmentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ChannelCatalog(demo_channels()).with_channels(
            (
                ChannelSpec(key="o2_b1", label="O2 bank 1", group="Fuel & Air", unit="V", digits=3),
                ChannelSpec(key="o2_b2", label="O2 bank 2", group="Fuel & Air", unit="V", digits=3),
                ChannelSpec(
                    key="status_mode",
                    label="Status mode",
                    group="Context",
                    unit="",
                    digits=0,
                    numeric=False,
                ),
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
        self.assertEqual(significant.color_for("status_mode"), "neutral")

        all_mode = assign_workspace_colors([tab], self.catalog, color_mode="all")
        self.assertNotEqual(all_mode.color_for("status_mode"), "neutral")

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
