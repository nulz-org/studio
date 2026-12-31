"""Standalone SDK unit tests for Plugin API 1.6 ROM builders and flash write constraints."""

from __future__ import annotations

import hashlib
import math
import tempfile
import textwrap
import threading
import unittest
import zipfile
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

import nulz_studio_sdk as sdk
import nulz_studio_sdk.api as sdk_api
import nulz_studio_sdk.flashing as sdk_flashing
import nulz_studio_sdk.rom as sdk_rom
import nulz_studio_sdk.rom_builder as rb
import nulz_studio_sdk.verify as sdk_verify

if TYPE_CHECKING:
    from collections.abc import Sequence

_IMG = b"\x11\x22\x33\x44" * 64
_SHA = hashlib.sha256(_IMG).hexdigest()
_ALT_SHA = hashlib.sha256(b"alternate-rom-image").hexdigest()

_Excl, _Win, _Span = rb.ExcludedAddressRange, rb.MemoryWindowSpec, rb.MemoryAllocationSpan
_Budget, _Diag, _Fit = (
    rb.ResourceBudgetSummary,
    rb.RomBuilderDiagnostic,
    rb.RomBuilderFeatureFitHint,
)
_Choice, _Opt = rb.RomBuilderFeatureOptionChoice, rb.RomBuilderFeatureOptionSpec


class _ContractCase(unittest.TestCase):
    def _bad_val(self, fn: Any, cases: Sequence[dict[str, Any]], /, *a: Any, **base: Any) -> None:
        for kw in cases:
            with self.assertRaises(ValueError):
                fn(*a, **{**base, **kw})

    def _bad_type(self, fn: Any, cases: Sequence[dict[str, Any]], /, *a: Any, **base: Any) -> None:
        for kw in cases:
            with self.assertRaises(TypeError):
                fn(*a, **{**base, **kw})


class _FakeBuilder:
    """Configurable in-memory RomBuilderProvider used across registry and host tests."""

    def __init__(self, provider_id: str, **cfg: Any) -> None:
        self.provider_id = provider_id
        self.display_name = str(cfg.get("display_name") or f"Builder {provider_id}")
        if cfg.get("priority", 100) is not None:
            self.priority: Any = cfg.get("priority", 100)
        self._cfg = cfg
        self.inspect_calls: list[Any] = []
        self.plan_calls: list[Any] = []

    def capabilities(self) -> rb.RomBuilderCapabilities:
        return rb.RomBuilderCapabilities(
            supports_rebuild=True, supported_match_kinds=("known_stock", "patched")
        )

    def inspect(
        self, image: bytes, /, *, resolution: Any = None, base_definition: Any = None
    ) -> Any:
        self.inspect_calls.append((image, resolution, base_definition))
        if self._cfg.get("inspect_error") is not None:
            raise self._cfg["inspect_error"]
        return self._cfg.get("inspect_result")

    def plan(self, image: bytes, req: rb.RomBuilderRequest, /, **kw: Any) -> Any:
        self.plan_calls.append((image, req, kw.get("resolution"), kw.get("base_definition")))
        if "plan_result" in self._cfg:
            return self._cfg["plan_result"]
        f = req.selected_features
        return rb.RomBuilderPlan(self.provider_id, True, effective_features=f, added_features=f)

    def build(self, image: bytes, req: rb.RomBuilderRequest, /, **kw: Any) -> Any:
        on_progress, is_cancelled = kw.get("on_progress"), kw.get("is_cancelled")
        check_cancel = bool(self._cfg.get("check_cancel", False))
        for step in self._cfg.get("emit_progress", ()):
            if check_cancel and is_cancelled is not None and is_cancelled():
                raise rb.RomBuilderCancelledError
            if on_progress is not None:
                on_progress(step)
        if check_cancel and is_cancelled is not None and is_cancelled():
            raise rb.RomBuilderCancelledError("build cancelled by caller")
        if "build_result" in self._cfg:
            return self._cfg["build_result"]
        return rb.RomBuilderResult(
            self.provider_id, image, effective_features=req.selected_features
        )


def _write_plugin(
    root: Path,
    pid: str,
    code: str,
    *,
    api: str = "1.6",
    caps: str = '["rom_builder"]',
    extra: dict[str, str] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    toml = (
        f'[plugin]\nid = "{pid}"\nname = "Acme ROM Builder"\nversion = "1.0.0"\n'
        f'api_version = "{api}"\nentrypoint = "plugin:create_plugin"\ncapabilities = {caps}\n'
    )
    (root / "plugin.toml").write_text(toml, encoding="utf-8")
    (root / "plugin.py").write_text(code, encoding="utf-8")
    for rel, content in (extra or {}).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return root


def _zip_dir(src: Path, dst: Path) -> Path:
    with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(src.rglob("*")):
            if f.is_file():
                zf.write(f, f.relative_to(src).as_posix())
    return dst


def _plugin_code(
    pid: str = "acme.rom_builder",
    *,
    api: str = "1.6",
    caps: str = '("rom_builder",)',
    register: bool = True,
) -> str:
    reg = "ctx.register_rom_builder(_B())" if register else "del ctx"
    return textwrap.dedent(
        f"""\
        import nulz_studio_sdk as sdk
        class _B:
            provider_id, display_name, priority = "acme.rom_builder", "Acme Builder", 25
            def capabilities(self): return sdk.RomBuilderCapabilities(supports_rebuild=True)
            def inspect(self, img, /, **kw):
                return sdk.RomBuilderInspection(
                    self.provider_id, True, image_size=len(img), code_layout_id="layout_a"
                )
            def plan(self, img, req, /, **kw):
                f = req.selected_features
                return sdk.RomBuilderPlan(
                    self.provider_id, True, effective_features=f, added_features=f
                )
            def build(self, img, req, /, **kw):
                return sdk.RomBuilderResult(
                    self.provider_id, img, effective_features=req.selected_features
                )
        class _P:
            manifest = sdk.PluginManifest(
                "{pid}", "Acme", "1.0.0", api_version="{api}", capabilities={caps}
            )
            def register_core(self, ctx): {reg}
        def create_plugin(): return _P()
        """
    )


class RomBuilderApiSurfaceTest(_ContractCase):
    def test_sdk_version_and_api_1_6_compatibility(self) -> None:
        self.assertEqual((sdk.__version__, sdk.PLUGIN_API_VERSION), ("1.6.0", "1.6"))
        for minor in range(7):
            self.assertTrue(sdk.is_api_compatible(f"1.{minor}", "1.6"))
        self.assertFalse(sdk.is_api_compatible("1.7", "1.6"))
        self.assertFalse(sdk.is_api_compatible("2.0", "1.6"))

    def test_all_rom_builder_symbols_exported_across_public_modules(self) -> None:
        expected = set(rb.__all__)
        self.assertGreater(len(expected), 30)
        for mod in (sdk, sdk_rom, sdk_api):
            mod_all = set(mod.__all__)
            for name in expected:
                self.assertIn(name, mod_all, f"{name!r} missing from {mod.__name__}.__all__")
                self.assertIs(getattr(mod, name), getattr(rb, name))
        for name in ("FlashWriteConstraints", "ProtectedWriteWindow"):
            for mod in (sdk, sdk_api, sdk_flashing):
                self.assertIn(name, mod.__all__)
                self.assertIs(getattr(mod, name), getattr(sdk_flashing, name))
        for actual, vals in (
            (rb.VALID_MEMORY_SPACE_KINDS, {"flash", "ram"}),
            (
                rb.VALID_ROM_BUILDER_CALIBRATION_MODES,
                {"clean_defaults", "discard_source", "preserve"},
            ),
            (
                rb.VALID_ROM_BUILDER_ACTION_KINDS,
                {"build", "rebuild", "rollback_to_stock", "superseded_upgrade", "noop"},
            ),
            (
                rb.VALID_ROM_BUILDER_FEATURE_OPTION_KINDS,
                {"bool", "int", "float", "choice", "string"},
            ),
            (rb.VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES, {"info", "warning", "error"}),
        ):
            self.assertEqual(actual, frozenset(vals))


class RomBuilderErrorHierarchyTest(_ContractCase):
    def test_all_eleven_codes_and_typed_subclasses(self) -> None:
        subclasses: tuple[tuple[type[rb.RomBuilderError], str], ...] = (
            (rb.RomBuilderUnsupportedImageError, "unsupported_image"),
            (rb.RomBuilderFeatureSelectionError, "invalid_feature_selection"),
            (rb.RomBuilderBudgetError, "budget_exceeded"),
            (rb.RomBuilderMailboxError, "mailbox_unavailable"),
            (rb.RomBuilderRollbackError, "rollback_failed"),
            (rb.RomBuilderSupersededConfirmationError, "superseded_confirmation_required"),
            (rb.RomBuilderTargetBaseImageError, "invalid_target_base_image"),
            (rb.RomBuilderSourceMismatchError, "source_mismatch"),
            (rb.RomBuilderChecksumError, "checksum_failed"),
            (rb.RomBuilderCancelledError, "cancelled"),
        )
        expected = frozenset({c for _, c in subclasses} | {"internal_error"})
        self.assertEqual(rb.VALID_ROM_BUILDER_ERROR_CODES, expected)
        self.assertEqual(len(rb.VALID_ROM_BUILDER_ERROR_CODES), 11)

        base = rb.RomBuilderError("generic internal failure")
        self.assertIsInstance(base, RuntimeError)
        self.assertEqual(base.code, "internal_error")
        self.assertIsInstance(base.details, MappingProxyType)
        for code in rb.VALID_ROM_BUILDER_ERROR_CODES:
            self.assertEqual(rb.RomBuilderError("msg", code=cast("Any", code)).code, code)

        for err_cls, code in subclasses:
            self.assertTrue(issubclass(err_cls, rb.RomBuilderError))
            err = err_cls("detail message")
            self.assertIsInstance(err, rb.RomBuilderError)
            self.assertEqual(err.code, code)
            self.assertEqual(err_cls("ok", code=cast("Any", code)).code, code)
            with self.assertRaises(ValueError):
                err_cls("mismatch", code="internal_error")

        cancel = rb.RomBuilderCancelledError()
        self.assertEqual((cancel.code, str(cancel)), ("cancelled", "ROM build cancelled"))

    def test_error_validation_and_deep_frozen_details(self) -> None:
        bad_err = [
            {"code": "not_a_code"},
            {"code": 123},
            {"details": {"  ": 1}},
            {"message": ""},
            {"message": "   "},
            {"message": None},
        ]
        self._bad_val(rb.RomBuilderError, bad_err, message="msg")
        self._bad_type(rb.RomBuilderError, [{"details": ["not", "mapping"]}], "msg")

        raw: dict[str, Any] = {
            "meta": {"window": "window_high", "offsets": [0x100, 0x200]},
            "tags": {"a", "b"},
            "blob": bytearray(b"\xaa\xbb"),
        }
        err = rb.RomBuilderBudgetError("flash full", details=raw)
        raw["meta"]["window"] = "mutated"
        raw["meta"]["offsets"].append(0x300)
        raw["tags"].add("c")
        raw["blob"][0] = 0x00

        self.assertIsInstance(err.details, MappingProxyType)
        self.assertIsInstance(err.details["meta"], MappingProxyType)
        self.assertEqual(err.details["meta"]["window"], "window_high")
        self.assertEqual(err.details["meta"]["offsets"], (0x100, 0x200))
        self.assertEqual(err.details["tags"], frozenset({"a", "b"}))
        self.assertEqual(err.details["blob"], b"\xaa\xbb")
        with self.assertRaises(TypeError):
            cast("Any", err.details)["new"] = 1
        with self.assertRaises(TypeError):
            err.details["meta"]["window"] = "other"


class RomBuilderCapabilitiesAndFeaturesTest(_ContractCase):
    def test_capabilities_defaults_dedup_and_validation(self) -> None:
        caps = rb.RomBuilderCapabilities()
        self.assertTrue(caps.supports_plan and caps.supports_build)
        self.assertFalse(caps.supports_rebuild or caps.supports_rollback_to_stock)
        self.assertFalse(caps.supports_superseded_upgrade or caps.supports_feature_options)
        self.assertIs(caps.supports_patch_settings_transfer, False)
        self.assertEqual(caps.supported_match_kinds, ("known_stock",))

        deduped = rb.RomBuilderCapabilities(
            supports_patch_settings_transfer=True,
            supported_match_kinds=("patched", "known_stock", "patched", "superseded"),
            notes="  layout_a notes  ",
        )
        self.assertEqual(deduped.supported_match_kinds, ("patched", "known_stock", "superseded"))
        self.assertEqual(deduped.notes, "layout_a notes")

        bool_fields = (
            "supports_plan",
            "supports_build",
            "supports_rebuild",
            "supports_rollback_to_stock",
            "supports_superseded_upgrade",
            "supports_feature_options",
            "supports_patch_settings_transfer",
        )
        self._bad_val(
            rb.RomBuilderCapabilities,
            [*({f: 1} for f in bool_fields), {"supported_match_kinds": ("bad",)}, {"notes": 42}],
        )
        self._bad_type(
            rb.RomBuilderCapabilities,
            [{"supported_match_kinds": x} for x in ("known_stock", b"known_stock", 123)],
        )

    def test_feature_option_choices_and_specs_all_five_kinds(self) -> None:
        c_t = _Choice(True, "T")
        c_1 = _Choice(1, "1")
        c_f = _Choice(False, "F")
        c_0 = _Choice(0, "0")
        specs = (
            _Opt("b", "Bool", kind="bool", default=True),
            _Opt("i", "Int", kind="int", default=4, min_value=1, max_value=8, step=1),
            _Opt("f", "Float", kind="float", default=1.25, min_value=0.5, max_value=2.0, step=0.5),
            _Opt(
                "c",
                "Choice",
                kind="choice",
                default="a",
                choices=(_Choice("a", "A"), _Choice("b", "B")),
            ),
            _Opt("s", "Str", kind="string", default="header_v1"),
        )
        self.assertEqual(tuple(s.kind for s in specs), ("bool", "int", "float", "choice", "string"))
        self.assertEqual((specs[2].min_value, specs[2].max_value, specs[2].step), (0.5, 2.0, 0.5))

        # Bool and int choice keys are distinguished (True != 1, False != 0).
        mixed = _Opt("mixed", "Mixed", kind="choice", default=True, choices=(c_t, c_1, c_f, c_0))
        self.assertEqual(len(mixed.choices), 4)
        self.assertIs(mixed.default, True)

        self._bad_val(
            _Choice,
            [{"value": math.nan}, {"value": math.inf}, {"label": " "}],
            value="x",
            label="L",
        )
        self._bad_type(_Choice, [{"value": None}], label="None")

        self._bad_val(
            _Opt,
            [
                {"kind": "bytes"},
                {"kind": "int", "default": True},
                {"kind": "float", "default": False},
                {"kind": "int", "default": 1.5},
                *(
                    {"kind": "float", k: v}
                    for k, v in (
                        ("default", math.nan),
                        ("default", math.inf),
                        ("min_value", math.nan),
                        ("max_value", -math.inf),
                        ("step", -0.25),
                    )
                ),
                {"kind": "int", "min_value": 10, "max_value": 5},
                {"kind": "int", "step": 0},
                {"kind": "int", "min_value": True},
                {"kind": "int", "min_value": 1.5},
                {"kind": "int", "max_value": 2.5},
                {"kind": "int", "step": 0.5},
                {"kind": "choice", "choices": ()},
                {"kind": "choice", "choices": (c_t, _Choice(True, "Dup"))},
                {"kind": "choice", "choices": (c_1, _Choice(1, "Dup"))},
                {"kind": "choice", "default": True, "choices": (c_1,)},
                {"kind": "choice", "default": 0, "choices": (c_f,)},
                {"kind": "bool", "default": 1},
                {"kind": "string", "default": 123},
                {"kind": "int", "min_value": 2, "max_value": 5, "default": 1},
                {"kind": "float", "min_value": 0, "max_value": 1, "default": 2},
            ],
            "opt_x",
            "Opt X",
        )
        self._bad_type(
            _Opt, [{"kind": "choice", "choices": x} for x in ("abc", ("raw",))], "o", "L"
        )

    def test_feature_spec_relations_availability_estimates_options_and_details(self) -> None:
        opt_a = _Opt("opt_a", "Opt A", kind="bool", default=False)
        raw: dict[str, Any] = {"header": "header_v1", "nested": {"flags": [1, 2]}}
        spec = rb.RomBuilderFeatureSpec(
            "feat_alpha",
            "Feature Alpha",
            requires=("feat_base", "feat_base"),
            conflicts_with=("feat_legacy",),
            enhances=("feat_beta",),
            estimated_flash_bytes=1024,
            estimated_ram_bytes=64,
            options=(opt_a,),
            details=raw,
        )
        raw["nested"]["flags"].append(3)
        self.assertEqual(spec.requires, ("feat_base",))
        self.assertIsInstance(spec.details, MappingProxyType)
        self.assertEqual(spec.details["nested"]["flags"], (1, 2))
        with self.assertRaises(TypeError):
            cast("Any", spec.details)["x"] = 1

        feat_cls = rb.RomBuilderFeatureSpec
        self._bad_val(
            feat_cls,
            [
                *({k: ("feat_alpha",)} for k in ("requires", "conflicts_with", "enhances")),
                {"requires": ("feat_beta",), "conflicts_with": ("feat_beta",)},
                {"available": False, "default_selected": True},
                *({"estimated_flash_bytes": v} for v in (-1, True)),
                *({"estimated_ram_bytes": v} for v in (-4, False)),
                {"options": (opt_a, opt_a)},
            ],
            "feat_alpha",
            "Alpha",
        )
        self._bad_type(feat_cls, [{"options": "opt_a"}, {"options": ("opt_a",)}], "feat_alpha", "A")


class RomBuilderMemoryBudgetTest(_ContractCase):
    def test_excluded_range_window_spec_and_allocation_span(self) -> None:
        rng = _Excl(0x100, 0x200, reason="  reserved  ")
        self.assertEqual((rng.size, rng.reason), (0x100, "reserved"))
        self.assertFalse(rng.overlaps(0x200, 0x300) or rng.overlaps(0x050, 0x100))
        self.assertTrue(rng.overlaps(0x1FF, 0x250) and rng.overlaps(0x120, 0x180))
        self.assertFalse(rng.overlaps(0x150, 0x150) or rng.overlaps(0x180, 0x120))
        self._bad_val(
            _Excl,
            [{"start": -1}, {"end": 0x100}, {"end": 0x50}, {"start": True}],
            start=0x100,
            end=0x200,
        )
        with self.assertRaises(ValueError):
            rng.overlaps(cast("Any", True), 0x200)

        excls = (
            _Excl(0x1100, 0x1200, "a"),
            _Excl(0x1180, 0x1280, "overlap"),
            _Excl(0x1280, 0x1300, "adjacent"),
            _Excl(0x1500, 0x1600, "disjoint"),
        )
        win = _Win(
            "window_cal", 0x1000, 0x2000, in_cal_region=True, audited=False, excluded_ranges=excls
        )
        self.assertEqual(win.display_label, "window_cal")
        self.assertTrue(win.in_cal_region and not win.audited)
        self.assertEqual(
            (win.total_bytes, win.excluded_bytes, win.usable_bytes), (0x1000, 0x300, 0xD00)
        )

        self._bad_val(
            _Win,
            [
                {"space": "eeprom"},
                {"end": 0x1000},
                {"excluded_ranges": (_Excl(0x0F00, 0x1100),)},
                {"excluded_ranges": (_Excl(0x1F00, 0x2100),)},
                {"in_cal_region": 1},
            ],
            window_id="w_bad",
            start=0x1000,
            end=0x2000,
        )
        self._bad_type(_Win, [{"excluded_ranges": "bad"}], "w", 0x1000, 0x2000)

        span = _Span("window_high", 0x4000, 0x4200, "feat_alpha")
        self.assertEqual((span.size, span.display_label), (0x200, "feat_alpha"))
        self.assertEqual(
            _Span("window_high", 0x4000, 0x4200, "feat_alpha", label="H").display_label, "H"
        )
        span_base: dict[str, Any] = {
            "window_id": "window_high",
            "start": 0x4000,
            "end": 0x4200,
            "feature_id": "feat_alpha",
            "kind": "code",
        }
        self._bad_val(
            _Span,
            [
                {"window_id": ""},
                {"feature_id": " "},
                {"end": 0x4000},
                {"kind": " "},
                {"start": False},
            ],
            **span_base,
        )

    def test_resource_budget_summary_invariants_and_fragmentation(self) -> None:
        win_cal = _Win(
            "window_cal",
            0x1000,
            0x1800,
            in_cal_region=True,
            audited=False,
            excluded_ranges=(_Excl(0x1200, 0x1300, "table"),),
        )
        win_high = _Win("window_high", 0x4000, 0x5000, audited=True)
        span_a = _Span("window_cal", 0x1000, 0x1200, "feat_alpha")
        span_b = _Span("window_high", 0x4000, 0x4400, "feat_beta")
        span_c = _Span("window_high", 0x4400, 0x4600, "feat_gamma")

        budget = _Budget(
            "flash",
            windows=(win_cal, win_high),
            allocations=(span_a, span_b, span_c),
            by_feature_bytes={"feat_alpha": 0x200, "feat_beta": 0x400, "feat_gamma": 0x200},
        )
        self.assertEqual(budget.total_bytes, win_cal.usable_bytes + win_high.usable_bytes)
        self.assertEqual(
            (budget.used_bytes, budget.free_bytes), (0x800, budget.total_bytes - 0x800)
        )
        self.assertTrue(budget.has_unaudited_windows and budget.has_cal_region_allocations)
        self.assertEqual(budget.allocations_for_window("window_high"), (span_b, span_c))
        self.assertIsInstance(budget.by_feature_bytes, MappingProxyType)
        with self.assertRaises(TypeError):
            cast("Any", budget.by_feature_bytes)["feat_alpha"] = 0

        frag = _Budget(
            "flash",
            windows=(_Win("window_a", 0x2000, 0x2400), _Win("window_b", 0x3000, 0x3400)),
            allocations=(_Span("window_a", 0x2000, 0x2100, "feat_alpha"),),
            fits=False,
            fragmentation_blocked=True,
            largest_free_gap_bytes=0x400,
            unplaced_unit_label="feat_beta_table",
            unplaced_unit_bytes=0x500,
        )
        self.assertTrue((not frag.fits) and frag.fragmentation_blocked)
        self.assertGreater(frag.free_bytes, frag.unplaced_unit_bytes)
        self.assertLess(frag.largest_free_gap_bytes, frag.unplaced_unit_bytes)
        self.assertFalse(frag.has_unaudited_windows or frag.has_cal_region_allocations)

        ram_win = _Win("window_ram", 0xFFFF8000, 0xFFFF8400, space="ram")
        ov_wins = (_Win("w_ov_a", 0x1000, 0x2000), _Win("w_ov_b", 0x1800, 0x2800))
        s_oob = _Span("window_high", 0x3F00, 0x4100, "a")
        s_ov = (
            _Span("window_high", 0x4000, 0x4200, "a"),
            _Span("window_high", 0x4180, 0x4300, "b"),
        )
        self._bad_val(
            _Budget,
            [
                {"space": "eeprom"},
                {"windows": (ram_win,)},
                {"windows": (win_high, win_high)},
                {"windows": ov_wins},
                {"windows": (), "allocations": (_Span("w", 0x1000, 0x1100, "a"),)},
                {"windows": (win_high,), "allocations": (_Span("unknown", 0x4000, 0x4100, "a"),)},
                {"windows": (win_high,), "allocations": (s_oob,)},
                {"windows": (win_cal,), "allocations": (_Span("window_cal", 0x1180, 0x1240, "a"),)},
                {"windows": (win_high,), "allocations": s_ov},
                {"total_bytes": 256, "used_bytes": 512, "fits": True},
                *(
                    {"fits": True, k: v}
                    for k, v in (
                        ("overflow_bytes", 16),
                        ("fragmentation_blocked", True),
                        ("unplaced_unit_bytes", 32),
                    )
                ),
                *({"by_feature_bytes": {"feat_alpha": v}} for v in (-1, True)),
            ],
            space="flash",
        )
        self._bad_type(_Budget, [{"by_feature_bytes": [("a", 1)]}], space="flash")


class RomBuilderModelsTest(_ContractCase):
    def test_diagnostic_and_feature_fit_hint(self) -> None:
        raw: dict[str, Any] = {"items": ["a", "b"], "nested": {"k": 1}}
        for sev in ("info", "warning", "error"):
            diag = _Diag("c", "msg", severity=cast("Any", sev), feature_id=" ", details=raw)
            self.assertEqual((diag.severity, diag.feature_id), (sev, None))
            self.assertEqual(diag.details["items"], ("a", "b"))
            with self.assertRaises(TypeError):
                diag.details["nested"]["k"] = 2

        self._bad_val(
            _Diag, [{"severity": "fatal"}, {"code": ""}, {"message": "  "}], code="c", message="m"
        )
        self.assertTrue(_Fit("feat_alpha", fits=True, required_flash_bytes=64).fits)
        self.assertFalse(
            _Fit("feat_beta", fits=False, overflow_flash_bytes=64, fragmentation_blocked=True).fits
        )
        self._bad_val(
            _Fit,
            [
                {"fits": True, "overflow_flash_bytes": 1},
                {"fits": True, "overflow_ram_bytes": 1},
                {"fits": True, "fragmentation_blocked": True},
                {"fits": False, "required_flash_bytes": -1},
            ],
            "feat_alpha",
        )

    def test_inspection_models_reuse_and_helpers(self) -> None:
        res = sdk.RomImageResolution(
            match_kind="patched", code_layout_id="layout_a", base_xmlid="ROM_SRC_100"
        )
        sup = sdk.RomSupersession(source="ROM_SRC_100", target="ROM_TGT_200")
        feat_a = rb.RomBuilderFeatureSpec("feat_alpha", "Alpha", installed=True)
        feat_b = rb.RomBuilderFeatureSpec("feat_beta", "Beta", installed=False)
        win_f = _Win("window_high", 0x4000, 0x5000)
        win_r = _Win("window_ram", 0xFFFF8000, 0xFFFF8400, space="ram")
        err_d = _Diag("e1", "err msg", severity="error")

        insp_cls = rb.RomBuilderInspection
        insp = insp_cls(
            "acme.rom_builder",
            True,
            resolution=res,
            source_sha256=_SHA.upper(),
            image_size=len(_IMG),
            rom_id="ROM_SRC_100",
            code_layout_id="layout_a",
            features=(feat_a, feat_b),
            flash_windows=(win_f,),
            ram_windows=(win_r,),
            supersession=sup,
            requires_target_base_image=True,
            can_rebuild_in_place=True,
            patch_format="header_v1",
            diagnostics=(_Diag("w1", "warn", severity="warning"), err_d),
            details={"meta": {"rev": 2}},
        )
        self.assertEqual((insp.source_sha256, insp.match_kind), (_SHA, "patched"))
        self.assertEqual((insp.installed_features, insp.errors), (("feat_alpha",), (err_d,)))
        self.assertIs(insp.feature_by_id(" feat_beta "), feat_b)
        self.assertIsNone(insp.feature_by_id("missing"))
        self.assertTrue(insp.requires_target_base_image and insp.supersession is sup)
        self.assertIsInstance(insp.details["meta"], MappingProxyType)
        self.assertIsNone(insp_cls("acme.rom_builder", False).match_kind)

        ov_flash = (_Win("w_ov_a", 0x1000, 0x2000), _Win("w_ov_b", 0x1800, 0x2800))
        ov_ram = (
            _Win("r_ov_a", 0xFFFF8000, 0xFFFF8400, space="ram"),
            _Win("r_ov_b", 0xFFFF8200, 0xFFFF8600, space="ram"),
        )
        self._bad_val(
            insp_cls,
            [
                {"supported": False, "can_rebuild_in_place": True},
                {"source_sha256": "deadbeef"},
                {"features": (feat_a, feat_a)},
                {"flash_windows": (win_f, win_f)},
                {"flash_windows": ov_flash},
                {"ram_windows": ov_ram},
                {"flash_windows": (win_r,)},
                {"ram_windows": (win_f,)},
            ],
            "acme.rom_builder",
            supported=True,
        )
        self._bad_type(
            insp_cls, [{"resolution": {}}, {"supersession": {}}], "acme.rom_builder", True
        )

    def test_request_modes_freezing_sha_and_target_image(self) -> None:
        raw_opts: dict[str, Any] = {"feat_alpha": {"slots": 4, "nested": {"arr": [1, 2]}}}
        req_cls = rb.RomBuilderRequest
        req = req_cls(
            selected_features=("feat_alpha", "feat_beta", "feat_alpha"),
            feature_options=raw_opts,
            calibration_mode="preserve",
            confirm_superseded=True,
            expected_source_sha256=_SHA.upper(),
            target_base_image=cast("Any", bytearray(b"\xaa\xbb\xcc\xdd")),
        )
        raw_opts["feat_alpha"]["nested"]["arr"].append(3)

        self.assertEqual(req.selected_features, ("feat_alpha", "feat_beta"))
        self.assertEqual(req.expected_source_sha256, _SHA)
        self.assertIs(type(req.target_base_image), bytes)
        self.assertEqual(req.target_base_image, b"\xaa\xbb\xcc\xdd")
        self.assertIsInstance(req.feature_options, MappingProxyType)
        self.assertIsInstance(req.feature_options["feat_alpha"], MappingProxyType)
        self.assertEqual(req.feature_options["feat_alpha"]["nested"]["arr"], (1, 2))
        with self.assertRaises(TypeError):
            cast("Any", req.feature_options)["feat_beta"] = {}
        with self.assertRaises(TypeError):
            cast("Any", req.feature_options["feat_alpha"])["slots"] = 2

        for mode in ("clean_defaults", "discard_source", "preserve"):
            self.assertEqual(req_cls(calibration_mode=cast("Any", mode)).calibration_mode, mode)
        self._bad_val(
            req_cls,
            [
                {"calibration_mode": "invalid_mode"},
                {"expected_source_sha256": "not-a-sha256"},
                {"target_base_image": b""},
                {"target_base_image": bytearray()},
                {"confirm_superseded": 1},
            ],
        )
        self._bad_type(req_cls, [{"target_base_image": "raw-bytes"}])

    def test_plan_actions_feature_sets_budgets_hints_and_validity(self) -> None:
        w_hi = _Win("window_high", 0x4000, 0x5000)
        w_ram = _Win("window_ram", 0xFFFF8000, 0xFFFF8400, space="ram")
        flash_ok = _Budget("flash", (w_hi,), (_Span("window_high", 0x4000, 0x4200, "feat_alpha"),))
        ram_ok = _Budget("ram", (w_ram,), (_Span("window_ram", 0xFFFF8000, 0xFFFF8040, "a"),))
        blk_w = sdk.ProtectedWriteWindow(0x1000, 0x1800, label="window_cal")
        constraints = sdk.FlashWriteConstraints(True, "code in cal region", (blk_w,))
        hint_beta = _Fit("feat_beta", fits=True, required_flash_bytes=256)
        warn_d = _Diag("w", "warn", severity="warning")
        plan_cls = rb.RomBuilderPlan

        for action in ("build", "rebuild", "rollback_to_stock", "superseded_upgrade", "noop"):
            plan = plan_cls(
                "acme.rom_builder",
                True,
                action_kind=cast("Any", action),
                effective_features=("feat_alpha", "feat_base"),
                added_features=("feat_alpha",),
                kept_features=("feat_base",),
                removed_features=("feat_old",),
                auto_enabled_dependencies=("feat_base",),
                flash_budget=flash_ok,
                ram_budget=ram_ok,
                write_constraints=constraints,
                feature_fit_hints={"feat_beta": hint_beta},
                diagnostics=(warn_d,),
            )
            self.assertEqual(
                (plan.action_kind, plan.warnings, plan.errors), (action, (warn_d,), ())
            )
            self.assertIsInstance(plan.feature_fit_hints, MappingProxyType)
            self.assertIs(plan.write_constraints, constraints)

        with self.assertRaises(TypeError):
            cast("Any", plan.feature_fit_hints)["feat_gamma"] = hint_beta

        flash_bad = _Budget("flash", fits=False, overflow_bytes=32)
        ram_bad = _Budget("ram", fits=False, overflow_bytes=8)
        err_d, fa = _Diag("e_fit", "overflow", severity="error"), ("feat_alpha",)

        self._bad_val(
            plan_cls,
            [
                {"effective_features": fa, "added_features": fa, "removed_features": fa},
                {"effective_features": fa, "added_features": fa, "kept_features": fa},
                {"effective_features": fa, "kept_features": fa, "removed_features": fa},
                {"effective_features": fa, "removed_features": fa},
                {"effective_features": fa, "auto_enabled_dependencies": ("feat_missing",)},
                {"effective_features": fa, "added_features": ("feat_outside",)},
                {"effective_features": fa, "kept_features": ("feat_outside",)},
                {"action_kind": "flash_now"},
                {"flash_budget": ram_ok},
                {"ram_budget": flash_ok},
                {"feature_fit_hints": {"feat_other": hint_beta}},
                {"flash_budget": flash_bad},
                {"ram_budget": ram_bad},
                {"diagnostics": (err_d,)},
                {"requires_superseded_confirmation": True},
                {"requires_target_base_image": True},
            ],
            "acme.rom_builder",
            True,
        )
        self._bad_type(plan_cls, [{"write_constraints": {"x": 1}}], "acme.rom_builder", True)
        invalid = plan_cls("acme.rom_builder", False, flash_budget=flash_bad, diagnostics=(err_d,))
        self.assertEqual(invalid.errors, (err_d,))
        for flag in ("requires_superseded_confirmation", "requires_target_base_image"):
            preview = plan_cls(
                "acme.rom_builder", False, flash_budget=flash_ok, **cast("Any", {flag: True})
            )
            self.assertFalse(preview.valid)
            self.assertIs(preview.flash_budget, flash_ok)

    def test_progress_and_result_validation(self) -> None:
        prog_cls = rb.RomBuilderProgress
        self.assertEqual(prog_cls("prep", 0.0, step_index=0, step_total=3).fraction, 0.0)
        self.assertEqual(prog_cls("done", 1.0, step_index=3, step_total=3).fraction, 1.0)
        bad_fracs = [{"fraction": f} for f in (-0.01, 1.01, math.nan, math.inf, -math.inf, True)]
        self._bad_val(
            prog_cls,
            [*bad_fracs, {"step_index": 4, "step_total": 3}, {"step_total": 0}, {"stage": "  "}],
            stage="step",
        )

        cs = sdk.ChecksumReport(
            "layout_a",
            (sdk.ChecksumDomainStatus("d0", "sum16", 0x10, 1, 1),),
            provider_id="acme.cs",
        )
        resolution = sdk.RomImageResolution(match_kind="patched", code_layout_id="layout_a")
        raw_manifest: dict[str, Any] = {"format": "header_v1", "features": ["feat_alpha"]}
        res_cls = rb.RomBuilderResult
        res = res_cls(
            "acme.rom_builder",
            cast("Any", bytearray(_IMG)),
            action_kind="rebuild",
            effective_features=("feat_alpha",),
            checksum_report=cs,
            resolution=resolution,
            suggested_filename="layout_a_custom.bin",
            manifest=raw_manifest,
        )
        raw_manifest["features"].append("mutated")

        self.assertIs(type(res.rom_bytes), bytes)
        self.assertEqual((res.sha256, res.suggested_filename), (_SHA, "layout_a_custom.bin"))
        self.assertTrue(res.checksum_report is cs and res.resolution is resolution)
        self.assertIsInstance(res.manifest, MappingProxyType)
        self.assertEqual(res.manifest["features"], ("feat_alpha",))
        with self.assertRaises(TypeError):
            cast("Any", res.manifest)["format"] = "other"

        warn_res = res_cls(
            "acme.rom_builder",
            _IMG,
            sha256=_SHA.upper(),
            diagnostics=(_Diag("w1", "advisory warning", severity="warning"),),
        )
        self.assertEqual(warn_res.sha256, _SHA)
        self.assertEqual(len(warn_res.diagnostics), 1)
        bad_names = [
            {"suggested_filename": n}
            for n in ("a/b", "a\\b", "..", ".", "a\x00b", "C:evil.bin", "rom.bin:stream")
        ]
        self._bad_val(
            res_cls,
            [
                {"sha256": _ALT_SHA},
                {"rom_bytes": b""},
                {"rom_bytes": bytearray()},
                {"flash_budget": _Budget("flash", fits=False, overflow_bytes=16)},
                {"ram_budget": _Budget("ram", fits=False, overflow_bytes=8)},
                {"diagnostics": (_Diag("e1", "build error", severity="error"),)},
                *bad_names,
            ],
            provider_id="acme.rom_builder",
            rom_bytes=_IMG,
        )
        self._bad_type(
            res_cls,
            [{"rom_bytes": "not-bytes"}, {"checksum_report": {}}, {"resolution": {}}],
            provider_id="acme.rom_builder",
            rom_bytes=_IMG,
        )


class FlashWriteConstraintsContractTest(_ContractCase):
    def test_protected_write_window_and_constraints(self) -> None:
        pww = sdk.ProtectedWriteWindow
        win = pww(0x8000, 0x9000, label="  window_cal  ", reason="  code hook  ")
        self.assertEqual((win.size, win.label, win.reason), (0x1000, "window_cal", "code hook"))
        self.assertFalse(win.overlaps(0x9000, 0xA000) or win.overlaps(0x7000, 0x8000))
        self.assertTrue(win.overlaps(0x8F00, 0x9100) and win.overlaps(0x8100, 0x8200))
        self.assertFalse(win.overlaps(0x8500, 0x8500) or win.overlaps(0x8600, 0x8500))
        self._bad_val(
            pww,
            [{"start": -1}, {"end": 0x100}, {"end": 0x50}, {"start": True}, {"label": 123}],
            start=0x100,
            end=0x200,
        )
        with self.assertRaises(ValueError):
            win.overlaps(0x8000, cast("Any", True))

        fwc = sdk.FlashWriteConstraints
        c = fwc(
            requires_full_write=True,
            full_write_reason="  patched code placed in cal region  ",
            cal_only_blocked_windows=(win,),
            flash_command_hint="  full-write  ",
        )
        self.assertTrue(c.requires_full_write)
        self.assertEqual(c.full_write_reason, "patched code placed in cal region")
        self.assertEqual(c.flash_command_hint, "full-write")
        self.assertTrue(c.blocks_range(0x8800, 0x9800) and not c.blocks_range(0x9000, 0xA000))
        self.assertTrue(c.blocks_cal_region((0x7800, 0x8800)))
        self.assertFalse(c.blocks_cal_region((0x9000, 0xA000)) or c.blocks_cal_region(None))

        self._bad_val(
            fwc, [{"requires_full_write": 1}, {"full_write_reason": 42}, {"flash_command_hint": 42}]
        )
        self._bad_type(
            fwc,
            [
                {"cal_only_blocked_windows": "bad"},
                {"cal_only_blocked_windows": ((0x1000, 0x2000),)},
            ],
        )

    def test_preflight_report_backwards_compat_and_flash_policy(self) -> None:
        chk = sdk.FlashPreflightCheck("size", passed=True, blocking=True, detail="ok")
        pre = sdk.FlashPreflightReport
        compat = pre(passed=True, operation="write", checks=(chk,))
        self.assertEqual((compat.requires_full_write, compat.full_write_reason), (False, ""))
        self.assertIsNone(compat.write_constraints)

        c = sdk.FlashWriteConstraints(
            True, "code in cal block", (sdk.ProtectedWriteWindow(0x8000, 0x9000),)
        )
        full = pre(
            True,
            "write",
            (chk,),
            requires_full_write=True,
            full_write_reason=" full ",
            write_constraints=c,
        )
        self.assertEqual((full.requires_full_write, full.full_write_reason), (True, "full"))
        self.assertIs(full.write_constraints, c)

        self._bad_val(
            pre,
            [
                {"requires_full_write": "y"},
                {"full_write_reason": 1},
                {"requires_full_write": False, "write_constraints": c},
            ],
            True,
            "write",
            (chk,),
        )
        self._bad_type(pre, [{"write_constraints": {"x": 1}}], True, "write", (chk,))

        self.assertIs(sdk.FlashPolicy().bind_supersession_in_token, False)
        self.assertTrue(sdk.FlashPolicy(bind_supersession_in_token=True).bind_supersession_in_token)
        self._bad_val(sdk.FlashPolicy, [{"bind_supersession_in_token": x} for x in (1, "true")])


class RomBuilderRegistryTest(_ContractCase):
    def test_ordering_replace_unregister_and_atomic_rejection(self) -> None:
        reg = rb.RomBuilderRegistry()
        p_def = _FakeBuilder("acme.default", priority=None)
        p_low = _FakeBuilder("acme.low", priority=200)
        p_tie_1 = _FakeBuilder("acme.tie_1", priority=50)
        p_tie_2 = _FakeBuilder("acme.tie_2", priority=50)
        p_high = _FakeBuilder("acme.high", priority=10)

        self.assertIsInstance(p_def, rb.RomBuilderProvider)
        for prov in (p_low, p_def, p_tie_1, p_tie_2, p_high):
            reg.register(prov)
        order = ["acme.high", "acme.tie_1", "acme.tie_2", "acme.default", "acme.low"]
        self.assertEqual([p.provider_id for p in reg.providers()], order)

        p_tie_1_v2 = _FakeBuilder("ACME.TIE_1", priority=50, display_name="Tie 1 v2")
        with self.assertRaises(ValueError):
            reg.register(p_tie_1_v2, replace=False)
        reg.register(p_tie_1_v2, replace=True)
        self.assertEqual([p.provider_id.lower() for p in reg.providers()], order)
        self.assertIs(reg.get("acme.tie_1"), p_tie_1_v2)

        snap = reg.providers()
        for bad_prio in (True, False, 1.5, "10"):
            with self.assertRaises(ValueError):
                reg.register(_FakeBuilder("acme.bad_prio", priority=bad_prio))
            self.assertEqual((reg.providers(), reg.get("acme.bad_prio")), (snap, None))
            with self.assertRaises(ValueError):
                reg.register(_FakeBuilder("acme.high", priority=bad_prio), replace=True)
            self.assertEqual((reg.providers(), reg.get("acme.high")), (snap, p_high))

        with self.assertRaises(ValueError):
            reg.register(_FakeBuilder("  "))
        for missing_method in ("capabilities", "inspect", "plan", "build"):
            broken = _FakeBuilder("acme.incomplete")
            setattr(broken, missing_method, "not-callable")
            with self.assertRaises(TypeError):
                reg.register(cast("Any", broken))

        for pid in ("acme.high", "acme.high", "acme.unknown"):
            reg.unregister(pid)
        self.assertEqual((reg.get("acme.high"), len(reg.providers())), (None, 4))

    def test_inspect_dispatch_fallback_isolation_and_explicit_provider(self) -> None:
        insp_hi = rb.RomBuilderInspection("acme.hi_unsup", False, unsupported_reason="no cs")
        insp_lo = rb.RomBuilderInspection("acme.lo_unsup", False, unsupported_reason="bad hdr")
        insp_s1 = rb.RomBuilderInspection("acme.sup_1", True, code_layout_id="layout_a")
        insp_s2 = rb.RomBuilderInspection("acme.sup_2", True, code_layout_id="layout_b")

        p_crash = _FakeBuilder("acme.crash", priority=5, inspect_error=RuntimeError("boom"))
        p_unsup = _FakeBuilder("acme.hi_unsup", priority=10, inspect_result=insp_hi)
        p_none = _FakeBuilder("acme.none", priority=15, inspect_result=None)
        p_sup_1 = _FakeBuilder("acme.sup_1", priority=20, inspect_result=insp_s1)
        p_sup_2 = _FakeBuilder("acme.sup_2", priority=30, inspect_result=insp_s2)
        reg = rb.RomBuilderRegistry((p_sup_2, p_unsup, p_crash, p_sup_1, p_none))

        self.assertEqual(reg.inspect_with_provider(_IMG), (p_sup_1, insp_s1))
        self.assertEqual(len(p_sup_2.inspect_calls), 0)
        self.assertIs(reg.inspect(_IMG), insp_s1)

        reg_fb = rb.RomBuilderRegistry(
            (
                _FakeBuilder("acme.lo_unsup", priority=40, inspect_result=insp_lo),
                _FakeBuilder("acme.crash", priority=1, inspect_error=RuntimeError("boom")),
                _FakeBuilder("acme.hi_unsup", priority=10, inspect_result=insp_hi),
            )
        )
        fb = reg_fb.inspect_with_provider(_IMG)
        assert fb is not None
        self.assertEqual((fb[0].provider_id, fb[1]), ("acme.hi_unsup", insp_hi))
        self.assertIsNone(rb.RomBuilderRegistry((_FakeBuilder("acme.none"),)).inspect(_IMG))

        self.assertEqual(
            reg.inspect_with_provider(_IMG, provider_id="ACME.HI_UNSUP"), (p_unsup, insp_hi)
        )
        self.assertIsNone(reg.inspect_with_provider(_IMG, provider_id="acme.none"))
        self.assertIsNone(reg.inspect_with_provider(_IMG, provider_id="acme.missing"))

        reg_bad = rb.RomBuilderRegistry((_FakeBuilder("acme.bad_ret", inspect_result="bad"),))
        with self.assertRaises(TypeError):
            reg_bad.inspect(_IMG)
        with self.assertRaises(TypeError):
            reg_bad.inspect(_IMG, provider_id="acme.bad_ret")

    def test_plan_and_build_dispatch_progress_cancellation_and_errors(self) -> None:
        steps = (
            rb.RomBuilderProgress("validate", 0.25, step_index=1, step_total=2),
            rb.RomBuilderProgress("assemble", 1.0, step_index=2, step_total=2),
        )
        provider = _FakeBuilder("acme.rom_builder", emit_progress=steps, check_cancel=True)
        reg = rb.RomBuilderRegistry((provider,))
        req = rb.RomBuilderRequest(selected_features=("feat_alpha",))
        res_meta = sdk.RomImageResolution(match_kind="known_stock", code_layout_id="layout_a")

        plan = reg.plan("ACME.ROM_BUILDER", _IMG, req, resolution=res_meta)
        self.assertTrue(plan.valid)
        self.assertEqual(
            (plan.effective_features, provider.plan_calls[0][2]), (("feat_alpha",), res_meta)
        )

        seen: list[rb.RomBuilderProgress] = []
        built = reg.build(
            "acme.rom_builder",
            _IMG,
            req,
            resolution=res_meta,
            on_progress=seen.append,
            is_cancelled=lambda: False,
        )
        self.assertEqual((built.sha256, tuple(seen)), (_SHA, steps))

        cancel_steps: list[rb.RomBuilderProgress] = []
        with self.assertRaises(rb.RomBuilderCancelledError):
            reg.build(
                "acme.rom_builder",
                _IMG,
                req,
                on_progress=cancel_steps.append,
                is_cancelled=lambda: len(cancel_steps) >= 1,
            )
        self.assertEqual(len(cancel_steps), 1)

        reg.register(_FakeBuilder("acme.bad_plan", plan_result="bad"))
        reg.register(_FakeBuilder("acme.bad_build", build_result="bad"))
        for fn, pid, bad_req, exc in (
            (reg.plan, "acme.unknown", req, rb.RomBuilderUnsupportedImageError),
            (reg.build, "acme.unknown", req, rb.RomBuilderUnsupportedImageError),
            (reg.plan, "acme.rom_builder", cast("Any", {}), TypeError),
            (reg.build, "acme.rom_builder", cast("Any", {}), TypeError),
            (reg.plan, "acme.bad_plan", req, TypeError),
            (reg.build, "acme.bad_build", req, TypeError),
        ):
            with self.assertRaises(exc):
                fn(pid, _IMG, bad_req)

    def test_provider_id_parity_enforced_across_inspect_plan_and_build(self) -> None:
        typo_provider = _FakeBuilder(
            "acme.real",
            inspect_result=rb.RomBuilderInspection("acme.typo", supported=True),
            plan_result=rb.RomBuilderPlan("acme.typo", True),
            build_result=rb.RomBuilderResult("acme.typo", _IMG),
        )
        reg = rb.RomBuilderRegistry((typo_provider,))
        req = rb.RomBuilderRequest()
        with self.assertRaises(ValueError):
            reg.inspect(_IMG)
        with self.assertRaises(ValueError):
            reg.inspect(_IMG, provider_id="acme.real")
        with self.assertRaises(ValueError):
            reg.plan("acme.real", _IMG, req)
        with self.assertRaises(ValueError):
            reg.build("acme.real", _IMG, req)

    def test_concurrent_register_unregister_providers_and_inspect(self) -> None:
        base = _FakeBuilder(
            "acme.base", priority=50, inspect_result=rb.RomBuilderInspection("acme.base", True)
        )
        reg = rb.RomBuilderRegistry((base,))
        errors: list[Exception] = []
        barrier = threading.Barrier(6)

        def _mutator(worker_id: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                pid = f"acme.worker_{worker_id}"
                for idx in range(60):
                    insp = rb.RomBuilderInspection(pid, supported=(idx % 2 == 0))
                    reg.register(_FakeBuilder(pid, priority=10 + worker_id, inspect_result=insp))
                    reg.providers()
                    reg.unregister(pid)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def _reader() -> None:
            try:
                barrier.wait(timeout=5.0)
                for _ in range(120):
                    self.assertGreaterEqual(len(reg.providers()), 1)
                    self.assertIsNotNone(reg.inspect(_IMG))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            *(threading.Thread(target=_mutator, args=(i,)) for i in range(4)),
            *(threading.Thread(target=_reader) for _ in range(2)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
            self.assertFalse(t.is_alive())
        self.assertEqual((errors, [p.provider_id for p in reg.providers()]), ([], ["acme.base"]))


class RomBuilderPluginHostAndContractTest(_ContractCase):
    def test_valid_1_6_plugin_directory_and_zip_contract_reload_and_unload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = _write_plugin(root / "dir" / "acme_rb", "acme.rom_builder", _plugin_code())
            zdir = root / "zip"
            zdir.mkdir()
            zpath = _zip_dir(pdir, zdir / "acme.rom_builder.zip")

            for target in (pdir, zpath):
                rep = sdk.verify_plugin_contract(target)
                self.assertTrue(rep.passed, msg=str(rep.issues))
                self.assertEqual((rep.errors, rep.warnings), ((), ()))
                self.assertEqual(rep.owned_capabilities, {"rom_builder": ("acme.rom_builder",)})

            for source_root in (root / "dir", zdir):
                host = sdk.PluginHost()
                host.load_core(plugin_dirs=(source_root,), include_entry_points=False)
                rec = host.status("acme.rom_builder")
                assert rec is not None
                self.assertEqual((rec.state, len(host.rom_builders.providers())), ("loaded", 1))
                again = host.load_core(plugin_dirs=(source_root,), include_entry_points=False)
                self.assertTrue(all(r.state == "loaded" for r in again))
                self.assertEqual(len(host.rom_builders.providers()), 1)

                insp = host.rom_builders.inspect(_IMG)
                assert insp is not None
                self.assertEqual((insp.supported, insp.code_layout_id), (True, "layout_a"))
                self.assertTrue(host.unload_plugin("acme.rom_builder"))
                self.assertEqual(host.rom_builders.providers(), ())

    def test_partial_registration_failure_rolls_back_rom_builders_in_lifo_order(self) -> None:
        class _RecordingRegistry(rb.RomBuilderRegistry):
            def __init__(self) -> None:
                super().__init__()
                self.unregistered: list[str] = []

            def unregister(self, provider_id: str) -> None:
                self.unregistered.append(provider_id.strip().lower())
                super().unregister(provider_id)

        class _FailingPlugin:
            manifest = sdk.PluginManifest(
                "acme.partial_fail",
                "Fail",
                "1.0.0",
                api_version="1.6",
                capabilities=("rom_builder",),
            )

            def register_core(self, ctx: sdk.PluginContext) -> None:
                ctx.register_rom_builder(_FakeBuilder("acme.first", priority=10))
                ctx.register_rom_builder(_FakeBuilder("acme.second", priority=20))
                raise RuntimeError("simulated registration failure")

        registry = _RecordingRegistry()
        host = sdk.PluginHost(rom_builders=registry)
        host.register_builtin(_FailingPlugin())
        records = host.load_core(include_entry_points=False)
        self.assertEqual((len(records), records[0].state), (1, "failed"))
        self.assertEqual(registry.providers(), ())
        self.assertEqual(registry.unregistered, ["acme.second", "acme.first"])

    def test_unregistered_capability_and_forbidden_imports_in_1_6_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_miss = _write_plugin(
                root / "miss", "acme.miss", _plugin_code("acme.miss", register=False)
            )
            r_miss = sdk.verify_plugin_contract(p_miss)
            self.assertTrue(r_miss.passed)
            self.assertIn("unregistered_capability", [w.code for w in r_miss.warnings])

            p_nulz = _write_plugin(
                root / "nulz",
                "acme.bad_nulz",
                _plugin_code("acme.bad_nulz"),
                extra={"helper.py": "from nulz.rom.engine import RomSession\n"},
            )
            r_nulz = sdk.verify_plugin_contract(p_nulz)
            self.assertFalse(r_nulz.passed)
            self.assertIn("forbidden_nulz_import", [e.code for e in r_nulz.errors])

            qt_code = "from PySide6.QtWidgets import QWidget\n" + _plugin_code("acme.bad_qt")
            r_qt = sdk.verify_plugin_contract(_write_plugin(root / "qt", "acme.bad_qt", qt_code))
            self.assertFalse(r_qt.passed)
            self.assertIn("top_level_qt_import", [e.code for e in r_qt.errors])

    def test_api_version_gating_between_1_5_and_1_6_hosts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d16, d15 = root / "p16", root / "p15"
            p16 = _write_plugin(d16 / "v16", "acme.v16", _plugin_code("acme.v16"))
            _write_plugin(
                d15 / "v15",
                "acme.v15",
                _plugin_code("acme.v15", api="1.5", caps="()", register=False),
                api="1.5",
                caps="[]",
            )

            for host_api, pdir, pid, expected_state in (
                ("1.6", d16, "acme.v16", "loaded"),
                ("1.5", d16, "acme.v16", "incompatible"),
                ("1.6", d15, "acme.v15", "loaded"),
            ):
                host = sdk.PluginHost(api_version=host_api)
                host.load_core(plugin_dirs=(pdir,), include_entry_points=False)
                rec = host.status(pid)
                assert rec is not None
                self.assertEqual(rec.state, expected_state)
                if expected_state == "incompatible":
                    self.assertEqual(host.rom_builders.providers(), ())

            incompat = sdk.verify_plugin_contract(p16, api_version="1.5")
            self.assertFalse(incompat.passed)
            self.assertIn("api_incompatible", [e.code for e in incompat.errors])

    def test_capability_min_api_version_mismatch_for_rom_builder(self) -> None:
        self.assertEqual(sdk_verify.CAPABILITY_MIN_API_VERSIONS["rom_builder"], "1.6")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_declared = _write_plugin(
                root / "declared_15",
                "acme.decl15",
                _plugin_code("acme.decl15", api="1.5", caps='("rom_builder",)', register=True),
                api="1.5",
                caps='["rom_builder"]',
            )
            r_declared = sdk.verify_plugin_contract(p_declared)
            self.assertFalse(r_declared.passed)
            self.assertIn("capability_api_version_mismatch", [e.code for e in r_declared.errors])

            p_unlisted = _write_plugin(
                root / "unlisted_15",
                "acme.unlisted15",
                _plugin_code("acme.unlisted15", api="1.5", caps="()", register=True),
                api="1.5",
                caps="[]",
            )
            r_unlisted = sdk.verify_plugin_contract(p_unlisted)
            self.assertFalse(r_unlisted.passed)
            self.assertIn("capability_api_version_mismatch", [e.code for e in r_unlisted.errors])


if __name__ == "__main__":
    unittest.main()
