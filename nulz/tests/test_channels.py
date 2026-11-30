import unittest

from tools.can_dashboard import channels
from tools.can_dashboard.channels import (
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
from tools.can_dashboard.workspace import TabSpec, WidgetSpec


class ChannelCatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ChannelCatalog.from_profile()

    def test_catalog_exposes_schema_stock_observer_and_dynamic_channels(self):
        for expected in (
            "rpm",
            "vehicle_speed_kmh",
            "vehicle_speed_284_kmh",
            "tcm_target_gear",
            "maf_b1",
            "maf_b2",
            "maf_total",
            "normalized_load",
            "calculated_load",
            "bfs",
            "final_timing",
            "apc_command",
            "coolant",
            "stft_b1",
            "ltft_b2",
            "measured_afr_b1",
            "knock_timing_state",
            "knock_margin_min_ch1",
            "rolling_launch_phase",
            "rolling_launch_torque_fraction",
            "ignition_dwell_angle",
            "page_configuration",
        ):
            self.assertIn(expected, self.catalog, f"missing channel {expected}")

    def test_aliases_are_unique_and_avoid_reserved_identifiers(self):
        aliases = [spec.alias for spec in self.catalog]
        self.assertEqual(len(aliases), len(set(aliases)))
        for alias in aliases:
            self.assertTrue(alias)
            self.assertNotIn(alias, channels.RESERVED_FORMULA_IDENTIFIERS)
        self.assertEqual(self.catalog.alias_for("maf_b1"), "mafb1")
        self.assertEqual(self.catalog.alias_for("stft_b2"), "stft2")
        self.assertEqual(self.catalog.alias_for("rpm"), "rpm")

    def test_resolve_key_supports_canonical_alias_and_label(self):
        self.assertEqual(self.catalog.resolve_key("maf_b1"), "maf_b1")
        self.assertEqual(self.catalog.resolve_key("mafb1"), "maf_b1")
        self.assertEqual(
            self.catalog.resolve_key("MAF bank 1", prefer_exact=True), "maf_b1"
        )
        self.assertEqual(
            self.catalog.resolve_key("maf bank 1", prefer_exact=True), "maf_b1"
        )
        self.assertIsNone(self.catalog.resolve_key("nonexistent_signal"))

    def test_sanitize_alias_handles_digits_punctuation_and_reserved_words(self):
        self.assertEqual(sanitize_alias("0-100 km/h"), "ch_0_100_km_h")
        self.assertEqual(sanitize_alias("min"), "min_ch")
        self.assertEqual(sanitize_alias("  A/F Sensor #1  "), "a_f_sensor_1")
        self.assertEqual(sanitize_alias(""), "ch")

    def test_dynamic_page_inactivity_matches_schema_configurations(self):
        # Fixed field is always active regardless of active config ID.
        self.assertIsNone(self.catalog.inactive_dynamic_page("maf_b1", None))
        self.assertIsNone(self.catalog.inactive_dynamic_page("maf_b1", 0))
        self.assertIsNone(self.catalog.inactive_dynamic_page("maf_b1", 3))

        # Page 3 default field is active only on config 0.
        self.assertIsNone(
            self.catalog.inactive_dynamic_page("exhaust_cvtc_actual_b1", 0)
        )
        self.assertEqual(
            self.catalog.inactive_dynamic_page("exhaust_cvtc_actual_b1", 3),
            "Default",
        )

        # rolling_launch_integrator is only in config 2.
        self.assertIsNone(
            self.catalog.inactive_dynamic_page("rolling_launch_integrator", 2)
        )
        self.assertEqual(
            self.catalog.inactive_dynamic_page("rolling_launch_integrator", 0),
            "Rolling Launch law and integrator",
        )

        # ignition_dwell_angle is carried by configs 1, 2, and 5.
        for active_id in (1, 2, 5):
            self.assertIsNone(
                self.catalog.inactive_dynamic_page(
                    "ignition_dwell_angle", active_id
                )
            )
        self.assertIsNotNone(
            self.catalog.inactive_dynamic_page("ignition_dwell_angle", 0)
        )

        # Virtual channel inherits dynamic-page requirement transitively.
        with_fx = self.catalog.with_virtuals(
            (
                ChannelSpec(
                    key="fx:dwell_x2",
                    label="Dwell x2",
                    group="Virtual (fx)",
                    is_virtual=True,
                    depends_on=("ignition_dwell_angle",),
                ),
            )
        )
        self.assertIsNone(with_fx.inactive_dynamic_page("fx:dwell_x2", 1))
        self.assertIsNotNone(with_fx.inactive_dynamic_page("fx:dwell_x2", 0))

    def test_bank_part_pairs_canonical_keys_and_labels(self):
        self.assertEqual(bank_part("maf_b1"), ("maf", 1))
        self.assertEqual(bank_part("maf_b2"), ("maf", 2))
        self.assertEqual(bank_part("throttle_target_channel_0"), ("throttle_target_channel", 1))
        self.assertEqual(bank_part("throttle_target_channel_1"), ("throttle_target_channel", 2))
        self.assertEqual(bank_part("app1"), ("app", 1))
        self.assertEqual(bank_part("app2"), ("app", 2))
        self.assertIsNone(bank_part("rpm"))


class AlertRuleTest(unittest.TestCase):
    def test_numeric_operators(self):
        self.assertTrue(eval_alert_rule(AlertRule("coolant", ">", "100"), 102.5))
        self.assertFalse(eval_alert_rule(AlertRule("coolant", ">", "100"), 100.0))
        self.assertTrue(eval_alert_rule(AlertRule("coolant", ">=", "100"), 100.0))
        self.assertTrue(eval_alert_rule(AlertRule("knock_timing_state", "<", "0"), -1.5))
        self.assertTrue(eval_alert_rule(AlertRule("battery_voltage", "<=", "12.0"), "12.0"))
        self.assertFalse(eval_alert_rule(AlertRule("coolant", ">", "100"), None))
        self.assertFalse(eval_alert_rule(AlertRule("coolant", ">", "100"), "N/A"))
        self.assertFalse(eval_alert_rule(AlertRule("coolant", ">", "0"), True))

    def test_equality_handles_numbers_and_case_insensitive_text(self):
        self.assertTrue(
            eval_alert_rule(
                AlertRule("knock_surface_state", "==", "High Detonation"),
                "HIGH DETONATION",
            )
        )
        self.assertTrue(
            eval_alert_rule(
                AlertRule("knock_surface_state", "!=", "High Octane"),
                "HIGH DETONATION",
            )
        )
        self.assertTrue(eval_alert_rule(AlertRule("rpm", "==", "4000"), 4000.0))
        self.assertFalse(eval_alert_rule(AlertRule("rpm", "!=", "4000"), "4000.0"))

    def test_wildcard_and_threshold_extraction(self):
        rules = sanitize_alerts([
            {"channel": "*", "op": "<", "value": "20"},
            {"channel": "knock_surface_state", "op": "==", "value": "HIGH DETONATION"},
            {"channel": "bad", "op": "<", "value": "not-a-number"},
            {"channel": "", "op": ">", "value": "10"},
        ])
        self.assertEqual(len(rules), 2)
        self.assertTrue(is_channel_alerted(rules, "knock_margin_min_ch1", 12))
        self.assertFalse(is_channel_alerted(rules, "knock_margin_min_ch1", 25))
        thresholds = numeric_alert_thresholds(rules, "knock_margin_min_ch1")
        self.assertEqual(len(thresholds), 1)
        self.assertEqual(thresholds[0][1], 20.0)


class ColorAssignmentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ChannelCatalog.from_profile()

    def test_plot_clique_and_bank_pairs_receive_distinct_colors(self):
        tab = TabSpec(
            id="t1",
            name="Main",
            widgets=(
                WidgetSpec(
                    id="p1",
                    type="plot",
                    title="MAF",
                    ids=("maf_b1", "maf_b2", "maf_total", "bfs"),
                    x=0,
                    y=0,
                    w=14,
                    h=8,
                ),
            ),
        )
        result = assign_workspace_colors([tab], self.catalog, color_mode="plots")
        plot_colors = {result.color_for(k) for k in ("maf_b1", "maf_b2", "maf_total", "bfs")}
        self.assertEqual(len(plot_colors), 4)
        self.assertNotIn("neutral", plot_colors)
        # Non-visual channel stays neutral in 'plots' mode.
        self.assertEqual(result.color_for("coolant"), "neutral")

    def test_color_modes_and_manual_overrides(self):
        tab = TabSpec(id="t1", name="Empty", widgets=())
        significant = assign_workspace_colors([tab], self.catalog, color_mode="significant")
        self.assertNotEqual(significant.color_for("maf_b1"), "neutral")
        self.assertNotEqual(
            significant.color_for("maf_b1"), significant.color_for("maf_b2")
        )
        self.assertEqual(significant.color_for("ascd_button"), "neutral")

        all_mode = assign_workspace_colors([tab], self.catalog, color_mode="all")
        self.assertNotEqual(all_mode.color_for("ascd_button"), "neutral")

        overridden = assign_workspace_colors(
            [tab],
            self.catalog,
            color_mode="significant",
            overrides={
                "maf_b1": "red",
                "maf_b2": "#50D934",
                "rpm": "white",
            },
        )
        self.assertEqual(overridden.color_for("maf_b1"), "red")
        self.assertEqual(overridden.color_for("maf_b2"), "#50d934")
        self.assertEqual(overridden.color_for("rpm"), "neutral")
        self.assertTrue(is_valid_color_spec("#abcdef"))
        self.assertFalse(is_valid_color_spec("#abc"))
        self.assertFalse(is_valid_color_spec("magenta"))


if __name__ == "__main__":
    unittest.main()
