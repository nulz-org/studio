import unittest

from nulz import presets
from nulz.channels import ChannelCatalog, ChannelSpec
from nulz.model import DemoGenerator, TelemetryModel, demo_channels
from nulz.virtuals import (
    MAX_VIRTUAL_PARAMS,
    FormulaError,
    VirtualEditValidator,
    VirtualEngine,
    VirtualParam,
    compile_formula,
    evaluate_compiled,
)
from nulz.workspace import Workspace, neutral_default_workspace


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


def _replay_subset_catalog() -> ChannelCatalog:
    """Minimal replay-scoped catalog missing Demo-only channels like target_afr and baro_kpa."""
    return ChannelCatalog(
        (
            ChannelSpec("engine_rpm", "Engine RPM", "Engine", "rpm", 0),
            ChannelSpec("vehicle_speed_kmh", "Vehicle Speed", "Chassis", "km/h", 1),
            ChannelSpec("afr", "AFR", "Fuel", "AFR", 2),
            ChannelSpec("stft_pct", "Short-Term Fuel Trim", "Fuel", "%", 2),
            ChannelSpec("ltft_pct", "Long-Term Fuel Trim", "Fuel", "%", 2),
            ChannelSpec("manifold_kpa", "Manifold Pressure", "Engine", "kPa", 1),
        )
    )


class VirtualEditValidatorTest(unittest.TestCase):
    def test_inspect_candidate_separates_missing_channels_from_syntax_and_cycles(self):
        catalog = _replay_subset_catalog()
        params = (
            VirtualParam("vp-a", "A", "b + baro_kpa", alias="a"),
            VirtualParam("vp-b", "B", "a + 1", alias="b"),
        )
        engine = VirtualEngine(catalog, params)

        # Missing base channels only, with deduplicated repeated identifier.
        missing = engine.inspect_candidate(
            "((afr - target_afr) / target_afr) * 100",
            self_key="fx:lambda_error_pct",
        )
        self.assertFalse(missing.ok)
        self.assertTrue(missing.missing_channels_only)
        self.assertEqual(missing.missing_channels, ("target_afr",))
        self.assertEqual(missing.dependencies, ("afr",))
        self.assertIn("target_afr", missing.error)

        # Syntax error is never classified as missing_channels_only.
        bad_syntax = engine.inspect_candidate("target_afr + (", self_key="fx:bad")
        self.assertFalse(bad_syntax.ok)
        self.assertFalse(bad_syntax.missing_channels_only)
        self.assertIn("Syntax error", bad_syntax.error)

        # Cycle through a virtual that also references a missing base channel is caught.
        cyc_b = engine.inspect_candidate("a + 1", self_key="fx:b")
        self.assertFalse(cyc_b.ok)
        self.assertFalse(cyc_b.missing_channels_only)
        self.assertIn("Circular reference", cyc_b.error)

        # Self-cycle with missing base channel is caught as a hard error.
        self_cyc = engine.inspect_candidate("self_x + baro_kpa", self_key="fx:self_x")
        self.assertFalse(self_cyc.ok)
        self.assertFalse(self_cyc.missing_channels_only)
        self.assertIn("Circular reference", self_cyc.error)

    def test_untouched_demo_virtuals_with_missing_source_channels_do_not_block_save(self):
        catalog = _replay_subset_catalog()
        initial = presets.default_virtuals()
        validator = VirtualEditValidator(catalog, initial)

        # Active virtuals validate cleanly; Demo virtuals missing replay channels are unavailable.
        self.assertEqual(validator.check_index(0, initial).status, "valid")
        self.assertEqual(validator.check_index(1, initial).status, "valid")
        lambda_err_check = validator.check_index(2, initial)
        self.assertEqual(lambda_err_check.status, "unavailable")
        self.assertTrue(lambda_err_check.allows_save)
        self.assertEqual(lambda_err_check.check.missing_channels, ("target_afr",))

        # Adding a new valid virtual saves without touching the 6 unavailable Demo virtuals.
        added = VirtualParam("vp-new", "Power Index", "abs(rpm - vss * 10)", alias="pwr_idx")
        with_added = [*initial, added]
        self.assertIsNone(validator.first_blocking_index(with_added))

        # Metadata-only edits on an untouched unavailable virtual remain non-blocking.
        renamed = [
            VirtualParam(
                id=vp.id,
                name="Lambda Err (Renamed)" if vp.id == "vp-lambda-error" else vp.name,
                formula=vp.formula,
                alias=vp.alias,
                unit=vp.unit,
                digits=3 if vp.id == "vp-lambda-error" else vp.digits,
                description="Updated note" if vp.id == "vp-lambda-error" else vp.description,
            )
            for vp in initial
        ]
        self.assertIsNone(validator.first_blocking_index(renamed))

        # Saving empty list succeeds.
        self.assertIsNone(validator.first_blocking_index([]))

    def test_new_duplicated_and_edited_formulas_require_full_channel_validation(self):
        catalog = _replay_subset_catalog()
        initial = presets.default_virtuals()
        validator = VirtualEditValidator(catalog, initial)

        # New virtual referencing a missing source channel blocks save.
        bad_new = VirtualParam("vp-new", "Bad New", "target_afr + 1", alias="bad_new")
        self.assertEqual(validator.first_blocking_index([*initial, bad_new]), len(initial))

        # Duplicating an unavailable pre-existing virtual creates a new ID and blocks save.
        src = initial[2]
        dup = VirtualParam("vp-dup-new", f"{src.name} Copy", src.formula, alias="lambda_err_2")
        self.assertEqual(validator.first_blocking_index([*initial, dup]), len(initial))

        # Editing formula of a pre-existing unavailable virtual requires full validation.
        edited = list(initial)
        edited[2] = VirtualParam(
            id=src.id,
            name=src.name,
            formula="afr - target_afr + 1",
            alias=src.alias,
            unit=src.unit,
            digits=src.digits,
            description=src.description,
        )
        self.assertEqual(validator.first_blocking_index(edited), 2)
        self.assertEqual(validator.check_index(2, edited).status, "error")

        # Reverting the formula restores non-blocking unavailable status.
        edited[2] = src
        self.assertIsNone(validator.first_blocking_index(edited))
        self.assertEqual(validator.check_index(2, edited).status, "unavailable")

    def test_untouched_syntax_errors_cycles_and_broken_dependents_still_block_save(self):
        catalog = _replay_subset_catalog()

        # Pre-existing syntax error blocks save even when untouched.
        broken_syntax = (
            VirtualParam("vp-ok", "OK", "rpm / 1000", alias="ok_rpm"),
            VirtualParam("vp-bad", "Corrupt", "rpm + (", alias="bad_syn"),
        )
        syn_validator = VirtualEditValidator(catalog, broken_syntax)
        self.assertEqual(syn_validator.first_blocking_index(broken_syntax), 1)
        self.assertEqual(syn_validator.check_index(1, broken_syntax).status, "error")

        # Pre-existing cycle with a missing base channel blocks save until cycle is resolved.
        cyclic = (
            VirtualParam("vp-a", "A", "b + baro_kpa", alias="a"),
            VirtualParam("vp-b", "B", "a + 1", alias="b"),
        )
        cyc_validator = VirtualEditValidator(catalog, cyclic)
        self.assertEqual(cyc_validator.first_blocking_index(cyclic), 0)
        fixed_cycle = (
            cyclic[0],
            VirtualParam("vp-b", "B", "rpm * 2", alias="b"),
        )
        self.assertIsNone(cyc_validator.first_blocking_index(fixed_cycle))
        self.assertEqual(cyc_validator.check_index(0, fixed_cycle).status, "unavailable")

        # Deleting a virtual referenced by an untouched dependent blocks save on that dependent,
        # even when the dependent already referenced an unrelated missing base channel.
        chained = (
            VirtualParam("vp-base", "Base", "baro_kpa + 1", alias="base_v"),
            VirtualParam("vp-dep", "Dependent", "base_v + target_afr", alias="dep_v"),
        )
        chain_validator = VirtualEditValidator(catalog, chained)
        self.assertIsNone(chain_validator.first_blocking_index(chained))
        without_base = (chained[1],)
        self.assertEqual(chain_validator.first_blocking_index(without_base), 0)
        self.assertEqual(chain_validator.check_index(0, without_base).status, "error")

    def test_schema_uniqueness_and_limits_block_save_even_on_unavailable_virtuals(self):
        catalog = _replay_subset_catalog()
        initial = (
            VirtualParam("vp-1", "Alpha", "target_afr + 1", alias="alpha"),
            VirtualParam("vp-2", "Beta", "rpm / 1000", alias="beta"),
        )
        validator = VirtualEditValidator(catalog, initial)
        self.assertIsNone(validator.first_blocking_index(initial))

        # Duplicate key blocks both colliding rows and respects prefer_index.
        dup_key = (
            initial[0],
            VirtualParam("vp-2", "Beta", "rpm / 1000", alias="alpha"),
        )
        self.assertEqual(validator.check_index(0, dup_key).status, "error")
        self.assertEqual(validator.check_index(1, dup_key).status, "error")
        self.assertIn("Duplicate virtual key", validator.check_index(1, dup_key).check.error)
        self.assertEqual(validator.first_blocking_index(dup_key), 0)
        self.assertEqual(validator.first_blocking_index(dup_key, prefer_index=1), 1)

        # Duplicate exact name (even with distinct aliases) blocks save.
        dup_name = (
            initial[0],
            VirtualParam("vp-2", "Alpha", "rpm / 1000", alias="beta"),
        )
        self.assertEqual(validator.check_index(1, dup_name).status, "error")
        self.assertIn(
            "Duplicate virtual parameter name", validator.check_index(1, dup_name).check.error
        )
        self.assertEqual(validator.first_blocking_index(dup_name), 0)

        # Field bounds (name > 64, unit > 16, desc > 256) block save even on unavailable items.
        for bad_param in (
            VirtualParam("vp-1", "N" * 65, "target_afr + 1", alias="alpha"),
            VirtualParam("vp-1", "Alpha", "target_afr + 1", alias="alpha", unit="U" * 17),
            VirtualParam("vp-1", "Alpha", "target_afr + 1", alias="alpha", description="D" * 257),
        ):
            with self.subTest(bad_param=bad_param):
                candidate = (bad_param, initial[1])
                self.assertEqual(validator.check_index(0, candidate).status, "error")
                self.assertEqual(validator.first_blocking_index(candidate), 0)

        # Exceeding MAX_VIRTUAL_PARAMS blocks save.
        too_many = tuple(
            VirtualParam(f"vp-{i}", f"Param {i}", "rpm", alias=f"p_{i}")
            for i in range(MAX_VIRTUAL_PARAMS + 1)
        )
        limit_validator = VirtualEditValidator(catalog, ())
        self.assertEqual(limit_validator.first_blocking_index(too_many), 0)
        self.assertIn(str(MAX_VIRTUAL_PARAMS), limit_validator.check_index(0, too_many).check.error)

        # Valid saved set round-trips cleanly through Workspace.from_dict(ws.to_dict()).
        ws = neutral_default_workspace()
        ws_with_virtuals = Workspace(
            version=ws.version,
            active_tab_id=ws.active_tab_id,
            tabs=ws.tabs,
            color_mode=ws.color_mode,
            colors=ws.colors,
            virtuals=initial,
        )
        self.assertEqual(
            Workspace.from_dict(ws_with_virtuals.to_dict()).virtuals,
            initial,
        )


if __name__ == "__main__":
    unittest.main()
