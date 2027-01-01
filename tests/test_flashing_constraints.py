"""Unit tests for non-stock match_kind resolution, write constraints, TOCTOU, and token binding."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any

from nulz_studio_sdk import RomImageResolution

from nulz.flashing import (
    FlashCapabilities,
    FlashPolicy,
    FlashPreflightReport,
    FlashProgress,
    FlashStateMachine,
    FlashWriteConstraints,
    ProtectedWriteWindow,
    expected_confirmation_token,
)
from nulz.rom import RomSupersession, materialize_rom_overlay
from nulz.rom.checksums import ChecksumRegistry, recalculate_checksums
from tests._supersession_helpers import (
    _build_checksummed_rom,
    _LayoutChecksumProvider,
    _SupersessionSimProvider,
)


class _ConstraintSimProvider(_SupersessionSimProvider):
    """Simulator supporting cal_region_range and optional evaluate_write_constraints() hook."""

    def __init__(
        self,
        initial_rom: bytes | bytearray,
        *,
        ecu_id: str,
        rom_id: str,
        cal_region_range: tuple[int, int] | None = (0x1000, 0x3000),
        constraint_fn: Any = None,
        part_prefixes: tuple[str, ...] = ("PART-",),
        protected_prefix_bytes: int = 0x1000,
    ) -> None:
        super().__init__(
            initial_rom,
            ecu_id=ecu_id,
            rom_id=rom_id,
            part_prefixes=part_prefixes,
            protected_prefix_bytes=protected_prefix_bytes,
        )
        self._cal_region_range = cal_region_range
        self._constraint_fn = constraint_fn
        self.constraint_calls: list[dict[str, Any]] = []

    def capabilities(self) -> FlashCapabilities:
        base = super().capabilities()
        return replace(base, cal_region_range=self._cal_region_range)

    def evaluate_write_constraints(
        self,
        image: bytes,
        *,
        reference_image: bytes | None = None,
        resolution: Any = None,
        rom_definition: Any = None,
    ) -> Any:
        self.constraint_calls.append(
            {
                "image": bytes(image),
                "reference_image": bytes(reference_image) if reference_image is not None else None,
                "resolution": resolution,
                "rom_definition": rom_definition,
            }
        )
        if self._constraint_fn is None:
            return None
        return self._constraint_fn(
            image,
            reference_image=reference_image,
            resolution=resolution,
            rom_definition=rom_definition,
        )


def _live_policy(
    *,
    allow_rom_id_mismatch: bool = False,
    require_readback_backup: bool = False,
    backup_dir: Path | None = None,
    dry_run: bool = False,
    bind_supersession_in_token: bool = False,
) -> FlashPolicy:
    return FlashPolicy(
        read_only=False,
        dry_run=dry_run,
        allow_rom_id_mismatch=allow_rom_id_mismatch,
        require_readback_backup=require_readback_backup,
        backup_dir=backup_dir,
        verify_after_write=True,
        bind_supersession_in_token=bind_supersession_in_token,
    )


class FlashingNonStockAndConstraintTests(unittest.TestCase):
    """Tests for SDK 1.6 write constraints, non-stock match_kind, TOCTOU, and token binding."""

    def setUp(self) -> None:
        self.base_img, self.base_layout, raw_base_def = _build_checksummed_rom(
            rom_id="ECU_V2", prefix_fill=0x11, body_fill=0x22
        )
        self.base_def = replace(
            raw_base_def,
            code_layout_id="layout_v2",
            checksum_layout_id="cs_v2",
        )
        self.v3_img, self.v3_layout, raw_v3_def = _build_checksummed_rom(
            rom_id="ECU_V3", prefix_fill=0x99, body_fill=0x55
        )
        self.v3_def = replace(
            raw_v3_def,
            code_layout_id="layout_v3",
            checksum_layout_id="cs_v3",
        )

        # Calibration variant: shares base_layout/size/prefix, embeds "ECU_VA" instead of "ECU_V2".
        var_buf = bytearray(self.base_img)
        var_buf[0x1100:0x1106] = b"ECU_VA"
        var_buf[0x2200] ^= 0x33
        self.variant_img = recalculate_checksums(bytes(var_buf), self.base_layout)
        self.variant_ecu_img = recalculate_checksums(
            bytes(
                bytearray(self.variant_img[:0x2200])
                + bytes([self.variant_img[0x2200] ^ 0x01])
                + self.variant_img[0x2201:]
            ),
            self.base_layout,
        )
        self.cs_registry = ChecksumRegistry((_LayoutChecksumProvider(),))
        self.fsm = FlashStateMachine(checksum_registry=self.cs_registry)

    def test_verified_calibration_variant_accepts_matching_ecu_and_rejects_mismatched_ecu(
        self,
    ) -> None:
        resolution = RomImageResolution(
            match_kind="calibration_variant",
            code_layout_id="layout_v2",
            checksum_layout_id="cs_v2",
            base_definition=self.base_def,
            base_xmlid="ECU_V2",
        )
        var_def = materialize_rom_overlay(self.base_def, resolution)
        self.assertFalse(var_def.match_image(self.variant_img))
        self.assertEqual(var_def.match_kind, "calibration_variant")

        sha = hashlib.sha256(self.variant_img).hexdigest()
        pol = _live_policy()

        # 1. Matching live ECU ("PART-ECU_VA") passes preflight and block write succeeds.
        sim_match = _ConstraintSimProvider(
            self.variant_ecu_img, ecu_id="PART-ECU_VA", rom_id="PART-ECU_VA"
        )
        tok_match = expected_confirmation_token("PART-ECU_VA", sha)
        pf_ok = self.fsm.preflight_write(
            sim_match,
            None,
            self.variant_img,
            rom_definition=var_def,
            resolution=resolution,
            policy=pol,
            confirmed=True,
            confirm_token=tok_match,
            write_mode="block",
        )
        self.assertTrue(pf_ok.passed, pf_ok.blocking_failures)
        self.assertEqual(pf_ok.image_rom_id, "ECU_VA")
        self.assertFalse(pf_ok.rom_id_mismatch)
        self.assertFalse(pf_ok.requires_full_write)

        out = self.fsm.write_rom(
            sim_match,
            None,
            self.variant_img,
            rom_definition=var_def,
            resolution=resolution,
            policy=pol,
            confirmed=True,
            confirm_token=tok_match,
            mode="block",
        )
        self.assertTrue(out.ok, out.error)
        self.assertGreater(sim_match.write_blocks_direct_calls, 0)
        self.assertEqual(sim_match.write_rom_calls, 0)

        # 2. Live ECU matches stock base xmlid ("ECU_V2"), NOT embedded variant ID ("ECU_VA"):
        # must fail closed as rom_id_mismatch (never falsely match base_def.rom_id.xmlid).
        sim_base_ecu = _ConstraintSimProvider(
            self.base_img, ecu_id="PART-ECU_V2", rom_id="PART-ECU_V2"
        )
        tok_base = expected_confirmation_token("PART-ECU_V2", sha)
        pf_mismatch = self.fsm.preflight_write(
            sim_base_ecu,
            None,
            self.variant_img,
            rom_definition=var_def,
            resolution=resolution,
            policy=pol,
            confirmed=True,
            confirm_token=tok_base,
            write_mode="block",
        )
        self.assertFalse(pf_mismatch.passed)
        self.assertTrue(pf_mismatch.rom_id_mismatch)
        self.assertTrue(pf_mismatch.requires_full_write)
        self.assertIn("rom_id_match", {c.code for c in pf_mismatch.blocking_failures})

    def test_unverified_non_stock_and_known_stock_keep_strict_match_image(self) -> None:
        resolution = RomImageResolution(
            match_kind="calibration_variant",
            code_layout_id="layout_v2",
            checksum_layout_id="cs_v2",
            base_definition=self.base_def,
            base_xmlid="ECU_V2",
        )
        var_def = materialize_rom_overlay(self.base_def, resolution)
        sim = _ConstraintSimProvider(
            self.variant_ecu_img, ecu_id="PART-ECU_VA", rom_id="PART-ECU_VA"
        )
        sha = hashlib.sha256(self.variant_img).hexdigest()
        tok = expected_confirmation_token("PART-ECU_VA", sha)
        pol = _live_policy()

        # 1. Missing resolution fails closed.
        pf_no_res = self.fsm.preflight_write(
            sim,
            None,
            self.variant_img,
            rom_definition=var_def,
            resolution=None,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            write_mode="block",
        )
        self.assertFalse(pf_no_res.passed)
        self.assertIn("rom_id_match", {c.code for c in pf_no_res.blocking_failures})

        # 2. Mismatched resolution variants (layout, match_kind, base_xmlid, checksum_layout,
        # unanchored resolution) all fail closed.
        bad_resolutions = [
            RomImageResolution(
                match_kind="calibration_variant",
                code_layout_id="other_layout",
                base_xmlid="ECU_V2",
            ),
            RomImageResolution(
                match_kind="patched",
                code_layout_id="layout_v2",
                base_xmlid="ECU_V2",
            ),
            RomImageResolution(
                match_kind="calibration_variant",
                code_layout_id="layout_v2",
                base_xmlid="OTHER_ROM",
            ),
            RomImageResolution(
                match_kind="calibration_variant",
                code_layout_id="layout_v2",
                checksum_layout_id="wrong_cs",
                base_xmlid="ECU_V2",
            ),
            RomImageResolution(match_kind="calibration_variant"),
        ]
        for bad_res in bad_resolutions:
            pf_bad = self.fsm.preflight_write(
                sim,
                None,
                self.variant_img,
                rom_definition=var_def,
                resolution=bad_res,
                policy=pol,
                confirmed=True,
                confirm_token=tok,
                write_mode="block",
            )
            self.assertFalse(pf_bad.passed, f"expected fail-closed for {bad_res!r}")
            self.assertIn("rom_id_match", {c.code for c in pf_bad.blocking_failures})

        # 3. known_stock definition NEVER bypasses strict match_image() even with resolution.
        stock_res = RomImageResolution(
            match_kind="known_stock",
            code_layout_id="layout_v2",
            base_definition=self.base_def,
        )
        pf_stock = self.fsm.preflight_write(
            sim,
            None,
            self.variant_img,
            rom_definition=self.base_def,
            resolution=stock_res,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            write_mode="block",
        )
        self.assertFalse(pf_stock.passed)
        self.assertIn("rom_id_match", {c.code for c in pf_stock.blocking_failures})

        # 4. Non-stock image with blank/unreadable embedded ID fails closed.
        blank_id_buf = bytearray(self.variant_img)
        blank_id_buf[0x1100:0x1106] = b"\x00" * 6
        blank_id_img = recalculate_checksums(bytes(blank_id_buf), self.base_layout)
        pf_blank = self.fsm.preflight_write(
            sim,
            None,
            blank_id_img,
            rom_definition=var_def,
            resolution=resolution,
            policy=pol,
            confirmed=True,
            confirm_token=expected_confirmation_token(
                "PART-ECU_VA", hashlib.sha256(blank_id_img).hexdigest()
            ),
            write_mode="block",
        )
        self.assertFalse(pf_blank.passed)
        self.assertIn("rom_id_match", {c.code for c in pf_blank.blocking_failures})

    def test_verified_patched_image_and_superseded_match_kind_guard(self) -> None:
        patched_buf = bytearray(self.variant_img)
        patched_buf[0x2400] ^= 0x77
        patched_img = recalculate_checksums(bytes(patched_buf), self.base_layout)
        patched_res = RomImageResolution(
            match_kind="patched",
            code_layout_id="layout_v2",
            base_definition=self.base_def,
        )
        patched_def = materialize_rom_overlay(self.base_def, patched_res)
        sim = _ConstraintSimProvider(
            self.variant_ecu_img, ecu_id="PART-ECU_VA", rom_id="PART-ECU_VA"
        )
        sha = hashlib.sha256(patched_img).hexdigest()
        tok = expected_confirmation_token("PART-ECU_VA", sha)
        pol = _live_policy()

        # Verified patched image matching ECU succeeds in block mode when unconstrained.
        out_patched = self.fsm.write_rom(
            sim,
            None,
            patched_img,
            rom_definition=patched_def,
            resolution=patched_res,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            mode="block",
        )
        self.assertTrue(out_patched.ok, out_patched.error)
        self.assertGreater(sim.write_blocks_direct_calls, 0)

        # Superseded match_kind fails closed on write_mode="block" even when ECU ID matches.
        sup_res = RomImageResolution(
            match_kind="superseded",
            code_layout_id="layout_v3",
            base_definition=self.v3_def,
        )
        sup_def = materialize_rom_overlay(self.v3_def, sup_res)
        sim_v3 = _ConstraintSimProvider(self.v3_img, ecu_id="PART-ECU_V3", rom_id="PART-ECU_V3")
        tuned_v3_buf = bytearray(self.v3_img)
        tuned_v3_buf[0x2200] ^= 0xAA
        tuned_v3 = recalculate_checksums(bytes(tuned_v3_buf), self.v3_layout)
        v3_sha = hashlib.sha256(tuned_v3).hexdigest()
        v3_tok = expected_confirmation_token("PART-ECU_V3", v3_sha)

        out_block = self.fsm.write_rom(
            sim_v3,
            None,
            tuned_v3,
            rom_definition=sup_def,
            resolution=sup_res,
            policy=pol,
            confirmed=True,
            confirm_token=v3_tok,
            mode="block",
        )
        self.assertFalse(out_block.ok)
        assert out_block.preflight is not None
        self.assertTrue(out_block.preflight.requires_full_write)
        self.assertIn("write_mode", {c.code for c in out_block.preflight.blocking_failures})
        self.assertEqual(sim_v3.write_rom_calls, 0)
        self.assertEqual(sim_v3.write_blocks_direct_calls, 0)

        # Full write succeeds for superseded match_kind and uses full write_rom path.
        out_full = self.fsm.write_rom(
            sim_v3,
            None,
            tuned_v3,
            rom_definition=sup_def,
            resolution=sup_res,
            policy=pol,
            confirmed=True,
            confirm_token=v3_tok,
            mode="full",
        )
        self.assertTrue(out_full.ok, out_full.error)
        self.assertEqual(sim_v3.write_rom_calls, 1)
        self.assertEqual(sim_v3.write_blocks_direct_calls, 0)

    def test_provider_write_constraints_and_cal_only_blocked_windows(self) -> None:
        tuned_buf = bytearray(self.base_img)
        tuned_buf[0x2200] ^= 0x5A
        tuned_img = recalculate_checksums(bytes(tuned_buf), self.base_layout)
        sha = hashlib.sha256(tuned_img).hexdigest()
        tok = expected_confirmation_token("PART-ECU_V2", sha)
        pol = _live_policy()

        # 1. Explicit requires_full_write=True blocks block write and succeeds on full write.
        explicit_constraints = FlashWriteConstraints(
            requires_full_write=True,
            full_write_reason="Code hook patch requires full ROM write.",
            flash_command_hint="full_write",
        )
        sim_req = _ConstraintSimProvider(
            self.base_img,
            ecu_id="PART-ECU_V2",
            rom_id="PART-ECU_V2",
            constraint_fn=lambda *_a, **_kw: explicit_constraints,
        )
        out_req_block = self.fsm.write_rom(
            sim_req,
            None,
            tuned_img,
            rom_definition=self.base_def,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            mode="block",
        )
        self.assertFalse(out_req_block.ok)
        assert out_req_block.preflight is not None
        self.assertTrue(out_req_block.preflight.requires_full_write)
        self.assertIn("Code hook patch", out_req_block.preflight.full_write_reason)
        self.assertEqual(out_req_block.preflight.write_constraints, explicit_constraints)
        self.assertEqual(sim_req.write_rom_calls, 0)
        self.assertEqual(sim_req.write_blocks_direct_calls, 0)

        out_req_full = self.fsm.write_rom(
            sim_req,
            None,
            tuned_img,
            rom_definition=self.base_def,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            mode="full",
        )
        self.assertTrue(out_req_full.ok, out_req_full.error)
        self.assertEqual(sim_req.write_rom_calls, 1)
        self.assertEqual(sim_req.write_blocks_direct_calls, 0)

        # 2. cal_only_blocked_windows intersecting cal_region_range blocks block write.
        lower_window = ProtectedWriteWindow(
            start=0x1200,
            end=0x1600,
            label="lower_patch_win",
            reason="patch stub resides inside cal_only erase region",
        )
        win_constraints = FlashWriteConstraints(
            requires_full_write=False,
            cal_only_blocked_windows=(lower_window,),
        )
        sim_overlap = _ConstraintSimProvider(
            self.base_img,
            ecu_id="PART-ECU_V2",
            rom_id="PART-ECU_V2",
            cal_region_range=(0x1000, 0x2000),
            constraint_fn=lambda *_a, **_kw: win_constraints,
        )
        out_overlap_block = self.fsm.write_rom(
            sim_overlap,
            None,
            tuned_img,
            rom_definition=self.base_def,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            mode="block",
        )
        self.assertFalse(out_overlap_block.ok)
        assert out_overlap_block.preflight is not None
        self.assertTrue(out_overlap_block.preflight.requires_full_write)
        self.assertIn("lower_patch_win", out_overlap_block.preflight.full_write_reason)
        self.assertEqual(sim_overlap.write_blocks_direct_calls, 0)
        self.assertEqual(sim_overlap.write_rom_calls, 0)

        # 3. Disjoint cal_only_blocked_windows (exact boundary [0x1200..0x1600) vs [0x1600..0x2000))
        # allows block write cleanly.
        sim_disjoint = _ConstraintSimProvider(
            self.base_img,
            ecu_id="PART-ECU_V2",
            rom_id="PART-ECU_V2",
            cal_region_range=(0x1600, 0x2000),
            constraint_fn=lambda *_a, **_kw: win_constraints,
        )
        out_disjoint = self.fsm.write_rom(
            sim_disjoint,
            None,
            tuned_img,
            rom_definition=self.base_def,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            mode="block",
        )
        self.assertTrue(out_disjoint.ok, out_disjoint.error)
        self.assertGreater(sim_disjoint.write_blocks_direct_calls, 0)

        # 4. Provider constraint error / bad return type fails closed on both block and full modes.
        sim_err = _ConstraintSimProvider(
            self.base_img,
            ecu_id="PART-ECU_V2",
            rom_id="PART-ECU_V2",
            constraint_fn=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("corrupt header")),
        )
        pf_err = self.fsm.preflight_write(
            sim_err,
            None,
            tuned_img,
            rom_definition=self.base_def,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            write_mode="full",
        )
        self.assertFalse(pf_err.passed)
        self.assertIn("write_constraints", {c.code for c in pf_err.blocking_failures})

        sim_bad_type = _ConstraintSimProvider(
            self.base_img,
            ecu_id="PART-ECU_V2",
            rom_id="PART-ECU_V2",
            constraint_fn=lambda *_a, **_kw: "not-constraints",
        )
        pf_bad_type = self.fsm.preflight_write(
            sim_bad_type,
            None,
            tuned_img,
            rom_definition=self.base_def,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            write_mode="full",
        )
        self.assertFalse(pf_bad_type.passed)
        self.assertIn("write_constraints", {c.code for c in pf_bad_type.blocking_failures})

    def test_post_readback_toctou_recheck_aborts_before_erasing_without_escalating(self) -> None:
        # Target image is clean (no lower-window marker). Live ECU image has lower-window marker.
        ecu_buf = bytearray(self.base_img)
        ecu_buf[0x1300:0x1304] = b"LWIN"
        live_ecu_img = recalculate_checksums(bytes(ecu_buf), self.base_layout)

        target_buf = bytearray(self.base_img)
        target_buf[0x2200] ^= 0x44
        target_img = recalculate_checksums(bytes(target_buf), self.base_layout)
        sha = hashlib.sha256(target_img).hexdigest()
        tok = expected_confirmation_token("PART-ECU_V2", sha)

        def _check_live_lower_window(
            _img: bytes, *, reference_image: bytes | None = None, **_kw: Any
        ) -> FlashWriteConstraints:
            if reference_image is not None and reference_image[0x1300:0x1304] == b"LWIN":
                return FlashWriteConstraints(
                    requires_full_write=False,
                    cal_only_blocked_windows=(
                        ProtectedWriteWindow(
                            start=0x1300,
                            end=0x1500,
                            label="live_lower_patch",
                            reason="live ECU has patch code inside cal_only window",
                        ),
                    ),
                )
            return FlashWriteConstraints(requires_full_write=False)

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "backups"
            sim = _ConstraintSimProvider(
                live_ecu_img,
                ecu_id="PART-ECU_V2",
                rom_id="PART-ECU_V2",
                cal_region_range=(0x1000, 0x2000),
                constraint_fn=_check_live_lower_window,
            )
            states_seen: list[str] = []

            def _on_prog(prog: FlashProgress) -> None:
                states_seen.append(prog.state)

            # 1. Live write_mode="block" with stale clean reference_image + require_readback_backup:
            # preflight passes on stale reference, then post-readback TOCTOU catches live ECU
            # conflict strictly before "erasing" and NEVER escalates to full write.
            pol_live = _live_policy(require_readback_backup=True, backup_dir=backup_dir)
            out = self.fsm.write_rom(
                sim,
                None,
                target_img,
                rom_definition=self.base_def,
                policy=pol_live,
                confirmed=True,
                confirm_token=tok,
                mode="block",
                reference_image=self.base_img,
                on_progress=_on_prog,
            )
            self.assertFalse(out.ok)
            self.assertEqual(out.state, "error")
            self.assertFalse(out.ecu_corrupted_possible)
            self.assertEqual(out.blocks_written, ())
            self.assertIsNotNone(out.backup_path)
            self.assertIsNotNone(out.compare_report)
            self.assertNotIn("erasing", states_seen)
            self.assertNotIn("writing", states_seen)
            self.assertEqual(sim.write_rom_calls, 0)
            self.assertEqual(sim.write_blocks_direct_calls, 0)
            self.assertEqual(sim.rom_bytes, live_ecu_img)
            self.assertEqual(len(sim.constraint_calls), 2)
            self.assertEqual(sim.constraint_calls[0]["reference_image"], self.base_img)
            self.assertEqual(sim.constraint_calls[1]["reference_image"], live_ecu_img)
            assert out.preflight is not None
            self.assertFalse(out.preflight.passed)
            self.assertTrue(out.preflight.requires_full_write)
            self.assertIn("live_lower_patch", out.preflight.full_write_reason)
            self.assertIn("never silently escalating", out.error)

            # 2. Dry-run block write also catches the post-readback conflict before "erasing".
            sim_dry = _ConstraintSimProvider(
                live_ecu_img,
                ecu_id="PART-ECU_V2",
                rom_id="PART-ECU_V2",
                cal_region_range=(0x1000, 0x2000),
                constraint_fn=_check_live_lower_window,
            )
            dry_states: list[str] = []
            out_dry = self.fsm.write_rom(
                sim_dry,
                None,
                target_img,
                rom_definition=self.base_def,
                policy=_live_policy(dry_run=True),
                confirmed=True,
                confirm_token=tok,
                mode="block",
                on_progress=lambda p: dry_states.append(p.state),
            )
            self.assertFalse(out_dry.ok)
            self.assertNotIn("erasing", dry_states)
            self.assertFalse(out_dry.ecu_corrupted_possible)

            # 3. Post-readback provider exception also fails closed strictly before "erasing".
            def _fail_on_readback(
                _img: bytes, *, reference_image: bytes | None = None, **_kw: Any
            ) -> FlashWriteConstraints | None:
                if reference_image is not None:
                    raise RuntimeError("live readback probe fault")
                return None

            sim_fault = _ConstraintSimProvider(
                live_ecu_img,
                ecu_id="PART-ECU_V2",
                rom_id="PART-ECU_V2",
                constraint_fn=_fail_on_readback,
            )
            fault_states: list[str] = []
            out_fault = self.fsm.write_rom(
                sim_fault,
                None,
                target_img,
                rom_definition=self.base_def,
                policy=_live_policy(),
                confirmed=True,
                confirm_token=tok,
                mode="block",
                on_progress=lambda p: fault_states.append(p.state),
            )
            self.assertFalse(out_fault.ok)
            self.assertNotIn("erasing", fault_states)
            self.assertFalse(out_fault.ecu_corrupted_possible)
            self.assertEqual(sim_fault.write_blocks_direct_calls, 0)
            self.assertEqual(sim_fault.write_rom_calls, 0)

            # 4. Explicit mode="full" succeeds cleanly on the same live ECU image.
            out_full = self.fsm.write_rom(
                sim,
                None,
                target_img,
                rom_definition=self.base_def,
                policy=_live_policy(),
                confirmed=True,
                confirm_token=tok,
                mode="full",
            )
            self.assertTrue(out_full.ok, out_full.error)
            self.assertEqual(sim.write_rom_calls, 1)

    def test_write_ops_refuses_silent_escalation_even_if_preflight_is_stubbed(self) -> None:
        tuned_buf = bytearray(self.base_img)
        tuned_buf[0x2200] ^= 0x12
        tuned_img = recalculate_checksums(bytes(tuned_buf), self.base_layout)
        sim = _ConstraintSimProvider(self.base_img, ecu_id="PART-ECU_V2", rom_id="PART-ECU_V2")

        class _StubbedPreflightMachine(FlashStateMachine):
            def _preflight_write_unlocked(self, *args: Any, **kwargs: Any) -> FlashPreflightReport:
                del args, kwargs
                return FlashPreflightReport(
                    passed=True,
                    operation="write",
                    checks=(),
                    requires_full_write=True,
                    full_write_reason="Stubbed full write requirement",
                )

        stub_fsm = _StubbedPreflightMachine(checksum_registry=self.cs_registry)
        out = stub_fsm.write_rom(
            sim,
            None,
            tuned_img,
            rom_definition=self.base_def,
            policy=_live_policy(),
            confirmed=True,
            mode="block",
        )
        self.assertFalse(out.ok)
        self.assertFalse(out.ecu_corrupted_possible)
        self.assertEqual(sim.write_rom_calls, 0)
        self.assertEqual(sim.write_blocks_direct_calls, 0)
        self.assertIn("Stubbed full write requirement", out.error)

    def test_bind_supersession_in_token_opt_in_behavior(self) -> None:
        sup = RomSupersession(
            source="ECU_V2",
            target="ECU_V3",
            kind="factory-update",
            requires_full_write=True,
        )
        supersessions = {sup.source: sup}
        sim = _ConstraintSimProvider(self.base_img, ecu_id="PART-ECU_V2", rom_id="PART-ECU_V2")
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()
        plain_tok = expected_confirmation_token("PART-ECU_V2", v3_sha)
        bound_tok = expected_confirmation_token("PART-ECU_V2", v3_sha, supersession_pair=sup)
        self.assertNotEqual(plain_tok, bound_tok)
        self.assertIn("ECU_V2->ECU_V3", bound_tok)

        # 1. Default policy (bind_supersession_in_token=False) keeps 2-part token behavior.
        pol_default = _live_policy(allow_rom_id_mismatch=True, bind_supersession_in_token=False)
        pf_def = self.fsm.preflight_write(
            sim,
            None,
            self.v3_img,
            rom_definition=self.v3_def,
            policy=pol_default,
            confirmed=True,
            confirm_token=plain_tok,
            supersessions=supersessions,
            write_mode="full",
        )
        self.assertTrue(pf_def.passed, pf_def.blocking_failures)
        self.assertEqual(pf_def.expected_token, plain_tok)
        self.assertTrue(pf_def.requires_full_write)

        # 2. Opt-in bind_supersession_in_token=True rejects 2-part token and accepts bound token.
        pol_bound = _live_policy(allow_rom_id_mismatch=True, bind_supersession_in_token=True)
        pf_wrong = self.fsm.preflight_write(
            sim,
            None,
            self.v3_img,
            rom_definition=self.v3_def,
            policy=pol_bound,
            confirmed=True,
            confirm_token=plain_tok,
            supersessions=supersessions,
            write_mode="full",
        )
        self.assertFalse(pf_wrong.passed)
        self.assertEqual(pf_wrong.expected_token, bound_tok)
        self.assertIn("operator_confirmation", {c.code for c in pf_wrong.blocking_failures})

        out_bound = self.fsm.write_rom(
            sim,
            None,
            self.v3_img,
            rom_definition=self.v3_def,
            policy=pol_bound,
            confirmed=True,
            confirm_token=bound_tok,
            mode="full",
            supersessions=supersessions,
        )
        self.assertTrue(out_bound.ok, out_bound.error)
        self.assertEqual(sim.write_rom_calls, 1)

        # 3. Recovery ignores write constraints and supersession token binding.
        sim_rec = _ConstraintSimProvider(
            self.base_img,
            ecu_id="PART-ECU_V2",
            rom_id="PART-ECU_V2",
            constraint_fn=lambda *_a, **_kw: FlashWriteConstraints(
                requires_full_write=True, full_write_reason="always full"
            ),
        )
        rec_tok = expected_confirmation_token("PART-ECU_V2", v3_sha, operation="recovery")
        pf_rec = self.fsm.preflight_write(
            sim_rec,
            None,
            self.v3_img,
            rom_definition=self.v3_def,
            policy=pol_bound,
            confirmed=True,
            confirm_token=rec_tok,
            operation="recovery",
            supersessions=supersessions,
            write_mode="block",
        )
        self.assertTrue(pf_rec.passed, pf_rec.blocking_failures)
        self.assertEqual(pf_rec.expected_token, rec_tok)
        self.assertFalse(pf_rec.requires_full_write)

    def test_planned_blocks_guard_enforces_cal_only_blocked_windows_without_cal_region_range(
        self,
    ) -> None:
        # Target image differs in block 2 ([0x2000, 0x3000)) plus checksum block 3.
        tuned_buf = bytearray(self.base_img)
        tuned_buf[0x2200] ^= 0x5A
        tuned_img = recalculate_checksums(bytes(tuned_buf), self.base_layout)
        sha = hashlib.sha256(tuned_img).hexdigest()
        tok = expected_confirmation_token("PART-ECU_V2", sha)
        pol = _live_policy()

        # 1. Provider has cal_region_range=None (like UdsFlashProvider), and post-readback
        # reports a blocked window inside block 2 ([0x2100, 0x2400)).
        # Preflight passes because cal_region_range is None, then planned-block guard aborts
        # strictly before "erasing" without escalating to full write.
        blocked_win = ProtectedWriteWindow(
            start=0x2100,
            end=0x2400,
            label="upper_code_patch",
            reason="patch code overlaps planned erase block",
        )

        def _post_readback_window(
            _img: bytes, *, reference_image: bytes | None = None, **_kw: Any
        ) -> FlashWriteConstraints:
            if reference_image is not None:
                return FlashWriteConstraints(
                    requires_full_write=False,
                    cal_only_blocked_windows=(blocked_win,),
                )
            return FlashWriteConstraints(requires_full_write=False)

        sim_none_cal = _ConstraintSimProvider(
            self.base_img,
            ecu_id="PART-ECU_V2",
            rom_id="PART-ECU_V2",
            cal_region_range=None,
            constraint_fn=_post_readback_window,
        )
        states_none: list[str] = []
        out_none = self.fsm.write_rom(
            sim_none_cal,
            None,
            tuned_img,
            rom_definition=self.base_def,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            mode="block",
            on_progress=lambda p: states_none.append(p.state),
        )
        self.assertFalse(out_none.ok)
        self.assertEqual(out_none.state, "error")
        self.assertFalse(out_none.ecu_corrupted_possible)
        self.assertEqual(out_none.blocks_written, ())
        self.assertNotIn("erasing", states_none)
        self.assertNotIn("writing", states_none)
        self.assertEqual(sim_none_cal.write_blocks_direct_calls, 0)
        self.assertEqual(sim_none_cal.write_rom_calls, 0)
        assert out_none.preflight is not None
        self.assertFalse(out_none.preflight.passed)
        self.assertTrue(out_none.preflight.requires_full_write)
        self.assertIn("upper_code_patch", out_none.preflight.full_write_reason)

        # 2. Diff outside caps.cal_region_range=(0x1000, 0x2000) intersects blocked window in
        # block 2 ([0x2100, 0x2400)): preflight cal_region_range check doesn't fire, but
        # planned-block guard fails closed before "erasing".
        sim_outside_cal = _ConstraintSimProvider(
            self.base_img,
            ecu_id="PART-ECU_V2",
            rom_id="PART-ECU_V2",
            cal_region_range=(0x1000, 0x2000),
            constraint_fn=lambda *_a, **_kw: FlashWriteConstraints(
                requires_full_write=False,
                cal_only_blocked_windows=(blocked_win,),
            ),
        )
        states_out: list[str] = []
        out_outside = self.fsm.write_rom(
            sim_outside_cal,
            None,
            tuned_img,
            rom_definition=self.base_def,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            mode="block",
            on_progress=lambda p: states_out.append(p.state),
        )
        self.assertFalse(out_outside.ok)
        self.assertFalse(out_outside.ecu_corrupted_possible)
        self.assertNotIn("erasing", states_out)
        self.assertEqual(sim_outside_cal.write_blocks_direct_calls, 0)
        self.assertEqual(sim_outside_cal.write_rom_calls, 0)

        # 3. Full write succeeds cleanly on the same image and constraints.
        out_full = self.fsm.write_rom(
            sim_outside_cal,
            None,
            tuned_img,
            rom_definition=self.base_def,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            mode="full",
        )
        self.assertTrue(out_full.ok, out_full.error)
        self.assertEqual(sim_outside_cal.write_rom_calls, 1)


if __name__ == "__main__":
    unittest.main()
