import unittest

from tools.can_dashboard.channels import ChannelCatalog
from tools.can_dashboard.model import DashboardModel, DemoGenerator
from tools.can_dashboard.virtuals import (
    FormulaError,
    VirtualEngine,
    VirtualParam,
    compile_formula,
    evaluate_compiled,
)


class FormulaParserAndSecurityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ChannelCatalog.from_profile()

    def test_arithmetic_comparison_boolean_and_functions(self):
        values = {
            "maf_b1": 2.84,
            "maf_b2": 2.80,
            "rpm": 4000.0,
            "normalized_load": 80.0,
        }
        cases = (
            ("(mafb1 + mafb2) / 2", 2.82),
            ("[MAF bank 1] - [maf_b2]", 0.04),
            ("abs(mafb2 - mafb1)", 0.04),
            ("min(mafb1, mafb2, 3.0)", 2.80),
            ("max(mafb1, mafb2, 1.0)", 2.84),
            ("avg(mafb1, mafb2)", 2.82),
            ("clamp(eng_load, 0, 50)", 50.0),
            ("sqrt(16) + pow(2, 3)", 12.0),
            ("2 ^ 3 + 1", 9.0),
            ("round(mafb1, 1)", 2.8),
            ("if(mafb2 != 0, (mafb1 - mafb2) / mafb2 * 100, 0)", (0.04 / 2.80) * 100),
            ("rpm > 3000 && eng_load >= 80", 1.0),
            ("rpm < 1000 || !0", 1.0),
            ("not (rpm > 5000) and eng_load == 80", 1.0),
        )
        for formula, expected in cases:
            with self.subTest(formula=formula):
                compiled = compile_formula(formula, self.catalog)
                result = evaluate_compiled(compiled, values.get)
                self.assertIsNotNone(result)
                self.assertAlmostEqual(result, expected, places=6)

    def test_unsafe_ast_constructs_and_bad_syntax_are_rejected(self):
        unsafe_formulas = (
            "",
            "   ",
            "__import__('os').system('echo hi')",
            "(1).__class__.__bases__",
            "mafb1.real",
            "[x for x in [1, 2]]",
            "lambda x: x",
            "{'a': 1}",
            "'string'",
            "eval('1 + 1')",
            "open('/etc/passwd')",
            "unknown_fn(mafb1)",
            "if(mafb1, 1)",
            "min(mafb1)",
            "mafb1 + unknown_channel_xyz",
            "[Unclosed ref",
            "[]",
            "__vq_if__(1, 2, 3)",
            "1 + 2; 3",
            "mafb1 = 5",
            "1" + " + 1" * 300,
        )
        for bad in unsafe_formulas:
            with self.subTest(formula=bad):
                with self.assertRaises(FormulaError):
                    compile_formula(bad, self.catalog)

    def test_edge_math_returns_none_safely(self):
        values = {"maf_b1": 2.0, "maf_b2": 0.0, "coolant": -10.0}
        for formula in (
            "mafb1 / mafb2",
            "mafb1 % mafb2",
            "sqrt(ect)",
            "pow(10, 1000)",
            "10 ^ 500",
            "(-2) ^ 0.5",
        ):
            with self.subTest(formula=formula):
                compiled = compile_formula(formula, self.catalog)
                self.assertIsNone(evaluate_compiled(compiled, values.get))

    def test_if_evaluates_only_selected_branch(self):
        compiled = compile_formula("if(mafb2 != 0, mafb1 / mafb2, 99)", self.catalog)
        self.assertEqual(
            evaluate_compiled(compiled, {"maf_b1": 3.0, "maf_b2": 0.0}.get),
            99.0,
        )


class VirtualEngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ChannelCatalog.from_profile()

    def test_chained_virtuals_and_cycle_detection(self):
        params = (
            VirtualParam("vp-avg", "MAF AVG", "(mafb1 + mafb2) / 2", alias="maf_avg"),
            VirtualParam("vp-pct", "MAF B1 Share", "mafb1 / maf_avg * 100", alias="maf_b1_pct"),
        )
        engine = VirtualEngine(self.catalog, params)
        self.assertIsNone(engine.error_for("fx:maf_avg"))
        self.assertIsNone(engine.error_for("fx:maf_b1_pct"))

        values = {"maf_b1": 3.0, "maf_b2": 1.0}
        all_out = engine.evaluate_all(values.get)
        self.assertAlmostEqual(all_out["fx:maf_avg"], 2.0, places=6)
        self.assertAlmostEqual(all_out["fx:maf_b1_pct"], 150.0, places=6)

        # Direct self-cycle.
        self_cyc = engine.validate_candidate("maf_avg + 1", self_key="fx:maf_avg")
        self.assertFalse(self_cyc.ok)
        self.assertIn("Circular reference", self_cyc.error)

        # Indirect 3-node cycle A -> B -> C -> A.
        cyclic_params = (
            VirtualParam("vp-a", "A", "b + 1", alias="a"),
            VirtualParam("vp-b", "B", "c + 1", alias="b"),
            VirtualParam("vp-c", "C", "a + 1", alias="c"),
        )
        cyc_engine = VirtualEngine(self.catalog, cyclic_params)
        for key in ("fx:a", "fx:b", "fx:c"):
            self.assertIsNotNone(cyc_engine.error_for(key))
            self.assertIsNone(cyc_engine.evaluate(key, values.get))

    def test_dynamic_page_inactivity_propagates_to_none(self):
        # In v3 all core channels are always active, so virtuals over core channels
        # always evaluate without fixed dynamic-page gating.
        params = (
            VirtualParam(
                "vp-trim-sum",
                "Trim Sum",
                "stft1 + ltft1",
                alias="trim_sum",
            ),
            VirtualParam(
                "vp-trim-margin",
                "Trim Margin",
                "100 - trim_sum",
                alias="trim_margin",
            ),
        )
        engine = VirtualEngine(self.catalog, params)
        self.assertIsNone(engine.inactive_dynamic_page("fx:trim_margin", 0))
        row = {"stft_b1": 5.0, "ltft_b1": 10.0}
        self.assertAlmostEqual(
            engine.evaluate(
                "fx:trim_margin", row.get, active_config_id=0, check_dynamic_page=True
            ),
            85.0,
            places=6,
        )

    def test_live_model_and_replay_row_evaluate_identically(self):
        model = DashboardModel()
        demo = DemoGenerator()
        for tick in range(1, 16):
            for frame in demo.stock_context(tick):
                model.process_frame(frame)
            for frame in demo.group(tick):
                model.process_frame(frame)
        self.assertTrue(model.schema_verified)

        params = (
            VirtualParam("vp-avg", "MAF AVG", "(mafb1 + mafb2) / 2", alias="maf_avg"),
            VirtualParam("vp-delta", "MAF Delta", "mafb1 - mafb2", alias="maf_delta"),
        )
        engine = VirtualEngine(self.catalog, params)

        def read_live(key: str):
            return model.value(key)

        replay_row = {
            "maf_b1": model.value("maf_b1"),
            "maf_b2": model.value("maf_b2"),
        }
        self.assertEqual(
            engine.evaluate_all(read_live),
            engine.evaluate_all(replay_row.get),
        )
        self.assertAlmostEqual(
            engine.evaluate("fx:maf_avg", read_live),
            (replay_row["maf_b1"] + replay_row["maf_b2"]) / 2,
            places=6,
        )

    def test_evaluate_column_slice_vector_and_infinity_sanitization(self):
        from array import array
        import math

        params = (
            VirtualParam("vp-avg", "MAF AVG", "(mafb1 + mafb2) / 2", alias="maf_avg"),
            VirtualParam("vp-delta", "MAF Delta", "mafb1 - mafb2", alias="maf_delta"),
        )
        engine = VirtualEngine(self.catalog, params)
        cols = {
            "maf_b1": array("f", [1.0, 2.0, math.nan, math.inf, 5.0, 6.0]),
            "maf_b2": array("f", [0.5, 1.0, 1.0, 1.0, 2.0, 3.0]),
        }
        sl_avg = engine.evaluate_column_slice("fx:maf_avg", cols, 1, 5)
        self.assertEqual(len(sl_avg), 4)
        self.assertAlmostEqual(sl_avg[0], 1.5, places=5)
        self.assertTrue(math.isnan(sl_avg[1]))
        self.assertTrue(math.isnan(sl_avg[2]))
        self.assertAlmostEqual(sl_avg[3], 3.5, places=5)

        sl_delta = engine.evaluate_column_slice("fx:maf_delta", cols, 1, 5)
        self.assertAlmostEqual(sl_delta[0], 1.0, places=5)
        self.assertTrue(math.isnan(sl_delta[1]))
        self.assertTrue(math.isnan(sl_delta[2]))
        self.assertAlmostEqual(sl_delta[3], 3.0, places=5)


if __name__ == "__main__":
    unittest.main()
