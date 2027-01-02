"""Unit tests for SDK 1.7 Auto int feature option specs and effective plan options."""

from __future__ import annotations

import unittest
from types import MappingProxyType
from typing import Any, cast

import nulz_studio_sdk as sdk
import nulz_studio_sdk.rom_builder as rb
from nulz_studio_sdk._verify_capabilities import CAPABILITY_MIN_API_VERSIONS


class RomBuilderAutoOptionsContractTest(unittest.TestCase):
    def test_sdk_version_and_api_16_rom_builder_compat_preserved(self) -> None:
        self.assertEqual(sdk.__version__, "1.7.0")
        self.assertEqual(sdk.PLUGIN_API_VERSION, "1.7")
        self.assertEqual(CAPABILITY_MIN_API_VERSIONS["rom_builder"], "1.6")
        self.assertTrue(sdk.is_api_compatible("1.6", sdk.PLUGIN_API_VERSION))
        self.assertTrue(sdk.is_api_compatible("1.7", sdk.PLUGIN_API_VERSION))

    def test_option_spec_auto_label_defaults_normalization_and_validation(self) -> None:
        # Existing API 1.6 positional construction remains unchanged and defaults auto_label="".
        legacy_int = rb.RomBuilderFeatureOptionSpec(
            "base_id",
            "Base ID",
            "int",
            0x6F0,
            "Base arbitration ID.",
            "",
            0x001,
            0x6F0,
            1,
            (),
        )
        self.assertEqual(legacy_int.auto_label, "")
        self.assertFalse(legacy_int.supports_auto)
        self.assertEqual(legacy_int.display_format, "decimal")
        self.assertFalse(legacy_int.advanced)

        # Auto-capable bounded int option with default=None.
        auto_pool = rb.RomBuilderFeatureOptionSpec(
            option_id="lt_pool_size",
            label="RAM Pool Size",
            kind="int",
            default=None,
            description="Dynamic RAM overlay pool size.",
            unit="B",
            min_value=256,
            max_value=24192,
            step=64,
            auto_label="  Auto (Maximum Fit)  ",
        )
        self.assertEqual(auto_pool.auto_label, "Auto (Maximum Fit)")
        self.assertTrue(auto_pool.supports_auto)
        self.assertIsNone(auto_pool.default)

        # Non-empty auto_label requires default=None so omitted keys unambiguously mean Auto.
        with self.assertRaises(ValueError):
            rb.RomBuilderFeatureOptionSpec(
                option_id="lt_pool_size",
                label="RAM Pool Size",
                kind="int",
                default=2048,
                min_value=256,
                max_value=4096,
                step=64,
                unit="B",
                auto_label="Auto (Maximum Fit)",
            )

        # Whitespace-only auto_label normalizes to empty string (no Auto mode).
        blank_auto = rb.RomBuilderFeatureOptionSpec(
            option_id="count",
            label="Count",
            kind="int",
            default=4,
            auto_label="   ",
        )
        self.assertEqual(blank_auto.auto_label, "")
        self.assertFalse(blank_auto.supports_auto)

        # Non-string auto_label fails closed.
        for bad_label in (123, True, None):
            with self.assertRaises(ValueError):
                rb.RomBuilderFeatureOptionSpec(
                    option_id="opt",
                    label="Opt",
                    kind="int",
                    auto_label=cast("Any", bad_label),
                )

        # Non-empty auto_label is rejected on non-int kinds.
        with self.assertRaises(ValueError):
            rb.RomBuilderFeatureOptionSpec(
                option_id="flag",
                label="Flag",
                kind="bool",
                default=True,
                auto_label="Auto",
            )
        with self.assertRaises(ValueError):
            rb.RomBuilderFeatureOptionSpec(
                option_id="gain",
                label="Gain",
                kind="float",
                default=1.0,
                auto_label="Auto",
            )
        with self.assertRaises(ValueError):
            rb.RomBuilderFeatureOptionSpec(
                option_id="mode",
                label="Mode",
                kind="choice",
                default="a",
                choices=(rb.RomBuilderFeatureOptionChoice("a", "A"),),
                auto_label="Auto",
            )
        with self.assertRaises(ValueError):
            rb.RomBuilderFeatureOptionSpec(
                option_id="tag",
                label="Tag",
                kind="string",
                default="v1",
                auto_label="Auto",
            )

    def test_plan_effective_feature_options_freezing_and_lookup(self) -> None:
        # Default empty mapping for API 1.6 providers.
        legacy_plan = rb.RomBuilderPlan(provider_id="acme.builder", valid=True)
        self.assertIsInstance(legacy_plan.effective_feature_options, MappingProxyType)
        self.assertEqual(dict(legacy_plan.effective_feature_options), {})
        self.assertIsNone(legacy_plan.effective_option_value("live_tuning", "lt_pool_size"))
        self.assertEqual(
            legacy_plan.effective_option_value("live_tuning", "lt_pool_size", default=512), 512
        )

        # Deep-freezing and whitespace normalization.
        raw_opts: dict[str, Any] = {
            " live_tuning ": {
                " lt_pool_size ": 3712,
                "zero_val": 0,
                "bool_false": False,
                "unresolved": None,
                "nested": {"spans": [64, 128], "raw": bytearray(b"\x01\x02")},
            }
        }
        plan = rb.RomBuilderPlan(
            provider_id="acme.builder",
            valid=True,
            effective_features=("live_tuning",),
            effective_feature_options=raw_opts,
        )
        raw_opts[" live_tuning "][" lt_pool_size "] = 9999
        raw_opts[" live_tuning "]["nested"]["spans"].append(256)
        raw_opts[" live_tuning "]["nested"]["raw"][0] = 0xFF

        self.assertIsInstance(plan.effective_feature_options, MappingProxyType)
        self.assertIsInstance(plan.effective_feature_options["live_tuning"], MappingProxyType)
        self.assertEqual(plan.effective_option_value("live_tuning", "lt_pool_size"), 3712)
        self.assertEqual(plan.effective_option_value(" live_tuning ", " lt_pool_size "), 3712)
        # Falsy resolved values (0, False) are preserved, while None falls back to default.
        self.assertEqual(plan.effective_option_value("live_tuning", "zero_val", default=99), 0)
        self.assertIs(plan.effective_option_value("live_tuning", "bool_false", default=True), False)
        self.assertEqual(plan.effective_option_value("live_tuning", "unresolved", default=256), 256)
        self.assertIsNone(plan.effective_option_value("live_tuning", "missing"))
        self.assertIsNone(plan.effective_option_value("other_feat", "lt_pool_size"))
        self.assertEqual(
            plan.effective_feature_options["live_tuning"]["nested"]["spans"], (64, 128)
        )
        self.assertEqual(
            plan.effective_feature_options["live_tuning"]["nested"]["raw"], b"\x01\x02"
        )
        with self.assertRaises(TypeError):
            cast("Any", plan.effective_feature_options)["other"] = {}
        with self.assertRaises(TypeError):
            cast("Any", plan.effective_feature_options["live_tuning"])["lt_pool_size"] = 0

        # Invalid outer/inner types and blank keys fail closed.
        with self.assertRaises(TypeError):
            rb.RomBuilderPlan(
                provider_id="acme.builder",
                valid=True,
                effective_feature_options=cast("Any", ["not-a-mapping"]),
            )
        with self.assertRaises(TypeError):
            rb.RomBuilderPlan(
                provider_id="acme.builder",
                valid=True,
                effective_feature_options=cast("Any", {"live_tuning": [1, 2]}),
            )
        with self.assertRaises(ValueError):
            rb.RomBuilderPlan(
                provider_id="acme.builder",
                valid=True,
                effective_feature_options={"   ": {"lt_pool_size": 3712}},
            )
        with self.assertRaises(ValueError):
            rb.RomBuilderPlan(
                provider_id="acme.builder",
                valid=True,
                effective_feature_options={"live_tuning": {"  ": 3712}},
            )

    def test_request_feature_options_accepts_omitted_none_and_zero_auto_representations(
        self,
    ) -> None:
        req_omitted = rb.RomBuilderRequest(selected_features=("live_tuning",))
        self.assertEqual(dict(req_omitted.feature_options), {})

        req_none = rb.RomBuilderRequest(
            selected_features=("live_tuning",),
            feature_options={"live_tuning": {"lt_pool_size": None}},
        )
        self.assertIsNone(req_none.feature_options["live_tuning"]["lt_pool_size"])

        req_zero = rb.RomBuilderRequest(
            selected_features=("live_tuning",),
            feature_options={"live_tuning": {"lt_pool_size": 0}},
        )
        self.assertEqual(req_zero.feature_options["live_tuning"]["lt_pool_size"], 0)

    def test_option_spec_hex_display_format_and_advanced_validation(self) -> None:
        self.assertEqual(sdk.VALID_ROM_BUILDER_INT_DISPLAY_FORMATS, frozenset({"decimal", "hex"}))
        self.assertEqual(rb.VALID_ROM_BUILDER_INT_DISPLAY_FORMATS, frozenset({"decimal", "hex"}))

        hex_opt = rb.RomBuilderFeatureOptionSpec(
            option_id="base_can_id",
            label="Base CAN ID",
            kind="int",
            default=0x6F0,
            min_value=0x001,
            max_value=0x6F0,
            step=1,
            display_format="hex",
            advanced=True,
        )
        self.assertEqual(hex_opt.display_format, "hex")
        self.assertTrue(hex_opt.advanced)
        self.assertFalse(hex_opt.supports_auto)

        # Hex display_format composes cleanly with auto_label (default=None) and non-negative range.
        auto_hex = rb.RomBuilderFeatureOptionSpec(
            option_id="dyn_id",
            label="Dynamic ID",
            kind="int",
            default=None,
            min_value=0x100,
            max_value=0x7FF,
            step=0x10,
            auto_label="Auto",
            display_format="hex",
            advanced=True,
        )
        self.assertTrue(auto_hex.supports_auto)
        self.assertEqual(auto_hex.display_format, "hex")

        # Advanced flag works on any option kind.
        adv_bool = rb.RomBuilderFeatureOptionSpec(
            option_id="debug_flag",
            label="Debug Flag",
            kind="bool",
            default=False,
            advanced=True,
        )
        self.assertTrue(adv_bool.advanced)
        self.assertEqual(adv_bool.display_format, "decimal")

        # Invalid display_format values fail closed.
        for bad_fmt in ("octal", "HEX", "", 16, None):
            with self.assertRaises(ValueError):
                rb.RomBuilderFeatureOptionSpec(
                    option_id="opt",
                    label="Opt",
                    kind="int",
                    display_format=cast("Any", bad_fmt),
                )

        # display_format='hex' is rejected on non-int kinds.
        for kind, default, choices in (
            ("bool", True, ()),
            ("float", 1.0, ()),
            ("string", "x", ()),
            ("choice", "a", (rb.RomBuilderFeatureOptionChoice("a", "A"),)),
        ):
            with self.assertRaises(ValueError):
                rb.RomBuilderFeatureOptionSpec(
                    option_id="opt",
                    label="Opt",
                    kind=cast("Any", kind),
                    default=default,
                    choices=choices,
                    display_format="hex",
                )

        # Negative bounds or default are rejected for display_format='hex'.
        with self.assertRaises(ValueError):
            rb.RomBuilderFeatureOptionSpec(
                option_id="neg_min",
                label="Neg Min",
                kind="int",
                min_value=-1,
                max_value=0x10,
                display_format="hex",
            )
        with self.assertRaises(ValueError):
            rb.RomBuilderFeatureOptionSpec(
                option_id="neg_max",
                label="Neg Max",
                kind="int",
                max_value=-1,
                display_format="hex",
            )
        with self.assertRaises(ValueError):
            rb.RomBuilderFeatureOptionSpec(
                option_id="neg_default",
                label="Neg Default",
                kind="int",
                default=-16,
                display_format="hex",
            )

        # Non-bool advanced flag fails closed.
        for bad_adv in (1, 0, "true", None):
            with self.assertRaises(ValueError):
                rb.RomBuilderFeatureOptionSpec(
                    option_id="opt",
                    label="Opt",
                    kind="bool",
                    advanced=cast("Any", bad_adv),
                )


if __name__ == "__main__":
    unittest.main()
