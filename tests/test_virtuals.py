import unittest

from nulz.channels import ChannelCatalog
from nulz.model import DemoGenerator, TelemetryModel, demo_channels
from nulz.virtuals import (
    FormulaError,
    VirtualEngine,
    VirtualParam,
    compile_formula,
    evaluate_compiled,
)


class FormulaParserAndSecurityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ChannelCatalog(demo_channels())

    def test_arithmetic_comparison_boolean_and_functions(self):
        values = {
            "stft_pct": 2.84,
            "ltft_pct": 2.80,
            "engine_rpm": 4000.0,
            "engine_load_pct": 80.0,
        }
        cases = (
            ("(stft + ltft) / 2", 2.82),
            ("[Short-term fuel trim] - [ltft_pct]", 0.04),
            ("abs(ltft - stft)", 0.04),
            ("min(stft, ltft, 3.0)", 2.80),
            ("max(stft, ltft, 1.0)", 2.84),
            ("avg(stft, ltft)", 2.82),
            ("clamp(load, 0, 50)", 50.0),
            ("sqrt(16) + pow(2, 3)", 12.0),
            ("2 ^ 3 + 1", 9.0),
            ("round(stft, 1)", 2.8),
            ("if(ltft != 0, (stft - ltft) / ltft * 100, 0)", (0.04 / 2.80) * 100),
            ("rpm > 3000 && load >= 80", 1.0),
            ("rpm < 1000 || !0", 1.0),
            ("not (rpm > 5000) and load == 80", 1.0),
        )
        for formula, expected in cases:
            with self.subTest(formula=formula):
                compiled = compile_formula(formula, self.catalog)
                result = evaluate_compiled(compiled, values.get)
                self.assertIsNotNone(result)
                assert result is not None
                self.assertAlmostEqual(result, expected, places=6)

    def test_unsafe_ast_constructs_and_bad_syntax_are_rejected(self):
        unsafe_formulas = (
            "",
            "   ",
            "__import__('os').system('echo hi')",
            "(1).__class__.__bases__",
            "stft.real",
            "[x for x in [1, 2]]",
            "lambda x: x",
            "{'a': 1}",
            "'string'",
            "eval('1 + 1')",
            "open('/etc/passwd')",
            "unknown_fn(stft)",
            "if(stft, 1)",
            "min(stft)",
            "stft + unknown_channel_xyz",
            "[Unclosed ref",
            "[]",
            "__nulz_if__(1, 2, 3)",
            "1 + 2; 3",
            "stft = 5",
            "1" + " + 1" * 300,
        )
        for bad in unsafe_formulas:
            with self.subTest(formula=bad), self.assertRaises(FormulaError):
                compile_formula(bad, self.catalog)

    def test_edge_math_returns_none_safely(self):
        values = {"stft_pct": 2.0, "ltft_pct": 0.0, "coolant_temp_c": -10.0}
        for formula in (
            "stft / ltft",
            "stft % ltft",
            "sqrt(ect)",
            "pow(10, 1000)",
            "10 ^ 500",
            "(-2) ^ 0.5",
        ):
            with self.subTest(formula=formula):
                compiled = compile_formula(formula, self.catalog)
                self.assertIsNone(evaluate_compiled(compiled, values.get))

    def test_if_evaluates_only_selected_branch(self):
        compiled = compile_formula("if(ltft != 0, stft / ltft, 99)", self.catalog)
        self.assertEqual(
            evaluate_compiled(compiled, {"stft_pct": 3.0, "ltft_pct": 0.0}.get),
            99.0,
        )


class VirtualEngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ChannelCatalog(demo_channels())

    def test_chained_virtuals_and_cycle_detection(self):
        params = (
            VirtualParam("vp-avg", "Trim AVG", "(stft + ltft) / 2", alias="trim_avg"),
            VirtualParam("vp-pct", "STFT Share", "stft / trim_avg * 100", alias="stft_pct_share"),
        )
        engine = VirtualEngine(self.catalog, params)
        self.assertIsNone(engine.error_for("fx:trim_avg"))
        self.assertIsNone(engine.error_for("fx:stft_pct_share"))

        values = {"stft_pct": 3.0, "ltft_pct": 1.0}
        all_out = engine.evaluate_all(values.get)
        trim_avg = all_out["fx:trim_avg"]
        stft_share = all_out["fx:stft_pct_share"]
        assert trim_avg is not None and stft_share is not None
        self.assertAlmostEqual(trim_avg, 2.0, places=6)
        self.assertAlmostEqual(stft_share, 150.0, places=6)

        # Direct self-cycle.
        self_cyc = engine.validate_candidate("trim_avg + 1", self_key="fx:trim_avg")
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

    def test_chained_virtual_parameters_evaluate_cleanly(self):
        params = (
            VirtualParam(
                "vp-trim-sum",
                "Trim Sum",
                "stft + ltft",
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
        row = {"stft_pct": 5.0, "ltft_pct": 10.0}
        margin = engine.evaluate("fx:trim_margin", row.get)
        assert margin is not None
        self.assertAlmostEqual(
            margin,
            85.0,
            places=6,
        )

    def test_live_model_and_replay_row_evaluate_identically(self):
        model = TelemetryModel()
        demo = DemoGenerator()
        for step_idx in range(1, 16):
            model.ingest_snapshot(demo.step(0.1, received_monotonic=step_idx * 0.1))

        params = (
            VirtualParam("vp-trim", "Total Trim", "stft + ltft", alias="total_trim"),
            VirtualParam("vp-delta", "Trim Delta", "stft - ltft", alias="trim_delta"),
        )
        engine = VirtualEngine(self.catalog, params)

        def read_live(key: str):
            return model.value(key)

        replay_row = {
            "stft_pct": model.value("stft_pct"),
            "ltft_pct": model.value("ltft_pct"),
        }
        self.assertEqual(
            engine.evaluate_all(read_live),
            engine.evaluate_all(replay_row.get),
        )
        self.assertAlmostEqual(
            engine.evaluate("fx:total_trim", read_live),
            replay_row["stft_pct"] + replay_row["ltft_pct"],
            places=6,
        )

    def test_evaluate_column_slice_vector_and_infinity_sanitization(self):
        import math
        from array import array

        params = (
            VirtualParam("vp-avg", "Trim AVG", "(stft + ltft) / 2", alias="trim_avg"),
            VirtualParam("vp-delta", "Trim Delta", "stft - ltft", alias="trim_delta"),
        )
        engine = VirtualEngine(self.catalog, params)
        cols = {
            "stft_pct": array("f", [1.0, 2.0, math.nan, math.inf, 5.0, 6.0]),
            "ltft_pct": array("f", [0.5, 1.0, 1.0, 1.0, 2.0, 3.0]),
        }
        sl_avg = engine.evaluate_column_slice("fx:trim_avg", cols, 1, 5)
        self.assertEqual(len(sl_avg), 4)
        self.assertAlmostEqual(sl_avg[0], 1.5, places=5)
        self.assertTrue(math.isnan(sl_avg[1]))
        self.assertTrue(math.isnan(sl_avg[2]))
        self.assertAlmostEqual(sl_avg[3], 3.5, places=5)

        sl_delta = engine.evaluate_column_slice("fx:trim_delta", cols, 1, 5)
        self.assertAlmostEqual(sl_delta[0], 1.0, places=5)
        self.assertTrue(math.isnan(sl_delta[1]))
        self.assertTrue(math.isnan(sl_delta[2]))
        self.assertAlmostEqual(sl_delta[3], 3.0, places=5)


if __name__ == "__main__":
    unittest.main()
