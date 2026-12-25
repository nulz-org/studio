"""Unit tests for advisory ROM supersessions and explicit cross-flash flows (#40)."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from typing import Any

from nulz.flashing import (
    FlashPolicy,
    FlashStateMachine,
    SimulatedFlashProvider,
    expected_confirmation_token,
    format_advisory_supersession,
    format_unknown_cross_flash_warning,
)
from nulz.rom import RomSupersession
from nulz.rom.checksums import ChecksumRegistry, recalculate_checksums
from tests._supersession_helpers import (
    _build_checksummed_rom,
    _LayoutChecksumProvider,
    _SupersessionSimProvider,
)


class FlashCrossFlashStateMachineTests(unittest.TestCase):
    """Tests for advisory compatibility metadata and explicit cross-flash in FlashStateMachine."""

    def setUp(self) -> None:
        self.v2_img, self.v2_layout, self.v2_def = _build_checksummed_rom(
            rom_id="ECU_V2", prefix_fill=0x11, body_fill=0x22
        )
        self.v3_img, self.v3_layout, self.v3_def = _build_checksummed_rom(
            rom_id="ECU_V3", prefix_fill=0x99, body_fill=0x55
        )
        self.v9_img, self.v9_layout, self.v9_def = _build_checksummed_rom(
            rom_id="ECU_V9", prefix_fill=0x77, body_fill=0x33
        )
        self.v2_bl_sha = hashlib.sha256(self.v2_img[:0x1000]).hexdigest().lower()
        self.sup_entry = RomSupersession(
            source="ECU_V2",
            target="ECU_V3",
            kind="factory-update",
            mcu="MCU-SIM",
            flash_size=len(self.v3_img),
            splice_offset=0x1000,
            bootloader_hash_start=0x0000,
            bootloader_hash_end=0x1000,
            required_key32=(0x11223344,),
            allowed_bootloader_sha256=(self.v2_bl_sha,),
            requires_full_write=True,
            trim_scope="Sedan 5AT",
            tcm_pairing_note="Requires matching TCM calibration.",
            evidence="bench-verified",
            notes="Direct factory software update.",
        )
        self.supersessions = {self.sup_entry.source: self.sup_entry}
        self.cs_registry = ChecksumRegistry((_LayoutChecksumProvider(),))
        self.fsm = FlashStateMachine(checksum_registry=self.cs_registry)

    def _sim(self, initial_rom: bytes | None = None, **kwargs: Any) -> _SupersessionSimProvider:
        defaults: dict[str, Any] = {
            "ecu_id": "PART-ECU_V2",
            "rom_id": "PART-ECU_V2",
            "part_prefixes": ("PART-",),
            "key32_field": "key32",
            "key32_value": "0x11223344",
        }
        defaults.update(kwargs)
        return _SupersessionSimProvider(
            self.v2_img if initial_rom is None else initial_rom, **defaults
        )

    def test_matching_rom_id_allows_block_write_without_cross_flash_flag(self) -> None:
        tuned_v2 = bytearray(self.v2_img)
        tuned_v2[0x2200] ^= 0x5A
        tuned_v2_bytes = recalculate_checksums(bytes(tuned_v2), self.v2_layout)
        sim = self._sim()
        sha = hashlib.sha256(tuned_v2_bytes).hexdigest()
        tok = expected_confirmation_token("PART-ECU_V2", sha)

        pol = FlashPolicy(
            read_only=False,
            dry_run=False,
            allow_rom_id_mismatch=False,
            require_readback_backup=False,
            verify_after_write=True,
        )
        pf = self.fsm.preflight_write(
            sim,
            None,
            tuned_v2_bytes,
            rom_definition=self.v2_def,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            supersessions=self.supersessions,
            write_mode="block",
        )
        self.assertTrue(pf.passed, pf.blocking_failures)
        self.assertFalse(pf.rom_id_mismatch)
        self.assertIsNone(pf.supersession)

        outcome = self.fsm.write_rom(
            sim,
            None,
            tuned_v2_bytes,
            rom_definition=self.v2_def,
            policy=pol,
            confirmed=True,
            confirm_token=tok,
            mode="block",
            reference_image=self.v2_img,
            supersessions=self.supersessions,
        )
        self.assertTrue(outcome.ok, outcome.error)
        self.assertEqual(sim.write_blocks_direct_calls, 1)
        self.assertEqual(sim.write_rom_calls, 0)
        self.assertEqual(sim.rom_bytes, tuned_v2_bytes)

    def test_headless_default_blocks_both_known_and_unknown_rom_id_mismatch(self) -> None:
        sim = self._sim()
        with tempfile.TemporaryDirectory() as bdir:
            pol_default = FlashPolicy(
                read_only=False,
                dry_run=False,
                backup_dir=Path(bdir),
            )
            self.assertFalse(pol_default.allow_rom_id_mismatch)

            # 1. Known supersession pair is blocked by default when allow_rom_id_mismatch=False.
            v3_sha = hashlib.sha256(self.v3_img).hexdigest()
            pf_known = self.fsm.preflight_write(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_default,
                confirmed=True,
                confirm_token=expected_confirmation_token("PART-ECU_V2", v3_sha),
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_known.passed)
            self.assertTrue(pf_known.rom_id_mismatch)
            self.assertEqual(pf_known.supersession, self.sup_entry)
            id_chk = next(c for c in pf_known.checks if c.code == "rom_id_match")
            self.assertFalse(id_chk.passed)
            self.assertIn("allow_rom_id_mismatch=True", id_chk.detail)
            self.assertIn("ECU_V2 -> ECU_V3", id_chk.detail)

            # 2. Unknown pair is also blocked by default; zero writes reach provider.
            v9_sha = hashlib.sha256(self.v9_img).hexdigest()
            out_unknown = self.fsm.write_rom(
                sim,
                None,
                self.v9_img,
                rom_definition=self.v9_def,
                policy=pol_default,
                confirmed=True,
                confirm_token=expected_confirmation_token("PART-ECU_V2", v9_sha),
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertFalse(out_unknown.ok)
            assert out_unknown.preflight is not None
            self.assertTrue(out_unknown.preflight.rom_id_mismatch)
            self.assertIsNone(out_unknown.preflight.supersession)
            self.assertEqual(sim.write_rom_calls, 0)
            self.assertEqual(sim.write_calls, 0)
            self.assertEqual(sim.rom_bytes, self.v2_img)

    def test_known_supersession_pair_is_advisory_and_enforces_full_write(self) -> None:
        # Bootloader bytes do NOT match allowed_bootloader_sha256 and key32 is absent:
        # neither blocks because supersessions is strictly advisory now.
        different_bl_v2 = bytearray(self.v2_img)
        different_bl_v2[0x120] ^= 0xFF
        sim = self._sim(initial_rom=bytes(different_bl_v2), key32_value=None)
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()
        tok = expected_confirmation_token("PART-ECU_V2", v3_sha)

        pol_cross = FlashPolicy(
            read_only=False,
            dry_run=False,
            allow_rom_id_mismatch=True,
            require_readback_backup=False,
            verify_after_write=True,
        )

        # 1. Block / Cal-Only mode is rejected on ROM ID mismatch.
        pf_block = self.fsm.preflight_write(
            sim,
            None,
            self.v3_img,
            rom_definition=self.v3_def,
            policy=pol_cross,
            confirmed=True,
            confirm_token=tok,
            supersessions=self.supersessions,
            write_mode="block",
        )
        self.assertFalse(pf_block.passed)
        wm_chk = next(c for c in pf_block.checks if c.code == "write_mode")
        self.assertFalse(wm_chk.passed)
        self.assertIn("write_mode='full'", wm_chk.detail)

        # 2. Full write passes with advisory metadata and zero warnings.
        pf_full = self.fsm.preflight_write(
            sim,
            None,
            self.v3_img,
            rom_definition=self.v3_def,
            policy=pol_cross,
            confirmed=True,
            confirm_token=tok,
            supersessions=self.supersessions,
            write_mode="full",
        )
        self.assertTrue(pf_full.passed, pf_full.blocking_failures)
        self.assertTrue(pf_full.rom_id_mismatch)
        self.assertEqual(pf_full.supersession, self.sup_entry)
        self.assertEqual(pf_full.warnings, ())
        adv_chk = next(c for c in pf_full.checks if c.code == "rom_supersession")
        self.assertTrue(adv_chk.passed)
        self.assertFalse(adv_chk.blocking)
        self.assertIn("ECU_V2 -> ECU_V3", adv_chk.detail)
        self.assertIn("factory-update", adv_chk.detail)
        self.assertIn("Sedan 5AT", adv_chk.detail)
        self.assertIn("Requires matching TCM calibration.", adv_chk.detail)
        self.assertIn("Direct factory software update.", adv_chk.detail)

        # 3. Live write runs full write without forced readback or prefix splicing.
        outcome = self.fsm.write_rom(
            sim,
            None,
            self.v3_img,
            rom_definition=self.v3_def,
            policy=pol_cross,
            confirmed=True,
            confirm_token=tok,
            mode="full",
            supersessions=self.supersessions,
        )
        self.assertTrue(outcome.ok, outcome.error)
        self.assertEqual(sim.read_calls, 0)
        self.assertEqual(sim.write_rom_calls, 1)
        self.assertEqual(sim.write_blocks_direct_calls, 0)
        self.assertIsNone(outcome.backup_path)
        self.assertEqual(sim.rom_bytes[:0x1000], bytes(different_bl_v2[:0x1000]))
        self.assertEqual(sim.rom_bytes[0x1000:], self.v3_img[0x1000:])
        self.assertEqual(outcome.sha256, v3_sha)

    def test_subsequent_cal_write_after_cross_flash_with_protected_prefix(self) -> None:
        # After cross-flashing V2 -> V3 on a protected-prefix ECU, ECU reports ECU_V3 while
        # retaining the V2 protected prefix. A subsequent calibration edit on V3 must succeed
        # in block mode with allow_rom_id_mismatch=False and verify_after_write=True.
        sim = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2", part_prefixes=())
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()
        pol_cross = FlashPolicy(
            read_only=False,
            dry_run=False,
            allow_rom_id_mismatch=True,
            require_readback_backup=False,
            verify_after_write=True,
        )
        first = self.fsm.write_rom(
            sim,
            None,
            self.v3_img,
            rom_definition=self.v3_def,
            policy=pol_cross,
            confirmed=True,
            confirm_token=expected_confirmation_token("ECU_V2", v3_sha),
            mode="full",
            supersessions=self.supersessions,
        )
        self.assertTrue(first.ok, first.error)
        self.assertEqual(sim.rom_bytes[:0x1000], self.v2_img[:0x1000])
        self.assertEqual(sim.rom_bytes[0x1000:], self.v3_img[0x1000:])

        # ECU now boots V3 and reports ECU_V3; write a calibration edit in block mode WITH
        # automatic readback backup enabled (real-world default). Protected prefix block 0
        # differs (V2 vs V3), so write_ops must ignore [:0x1000] and pass ONLY block 2.
        sim.ecu_id = "ECU_V3"
        sim.rom_id = "ECU_V3"
        tuned_v3_buf = bytearray(self.v3_img)
        tuned_v3_buf[0x2200] ^= 0x33
        tuned_v3 = recalculate_checksums(bytes(tuned_v3_buf), self.v3_layout)
        tuned_sha = hashlib.sha256(tuned_v3).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            pol_cal = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_rom_id_mismatch=False,
                require_readback_backup=True,
                backup_dir=Path(tmp),
                verify_after_write=True,
            )
            second = self.fsm.write_rom(
                sim,
                None,
                tuned_v3,
                rom_definition=self.v3_def,
                policy=pol_cal,
                confirmed=True,
                confirm_token=expected_confirmation_token("ECU_V3", tuned_sha),
                mode="block",
            )
            self.assertTrue(second.ok, second.error)
            self.assertEqual(sim.write_blocks_direct_calls, 1)
            self.assertEqual(second.blocks_written, (2, 3))
            self.assertIsNotNone(second.compare_report)
            assert second.compare_report is not None
            self.assertEqual(second.compare_report.differing_blocks, (2, 3))
            self.assertEqual(sim.rom_bytes[:0x1000], self.v2_img[:0x1000])
            self.assertEqual(sim.rom_bytes[0x1000:], tuned_v3[0x1000:])

            # Re-flashing tuned_v3 when writable [0x1000:] already matches skips erase/write
            # even though protected prefix [:0x1000] still differs (V2 vs V3).
            noop = self.fsm.write_rom(
                sim,
                None,
                tuned_v3,
                rom_definition=self.v3_def,
                policy=pol_cal,
                confirmed=True,
                confirm_token=expected_confirmation_token("ECU_V3", tuned_sha),
                mode="block",
            )
            self.assertTrue(noop.ok, noop.error)
            self.assertEqual(noop.blocks_written, ())
            self.assertEqual(sim.write_blocks_direct_calls, 1)

    def test_compare_rom_images_ignore_prefix_bytes(self) -> None:
        from nulz.flashing import compare_rom_images

        stock = bytearray(b"\x11" * 0x4000)
        tuned = bytearray(stock)
        tuned[0x100:0x110] = b"\x22" * 0x10
        tuned[0x2100] = 0x99

        ignored = compare_rom_images(stock, tuned, block_size=0x1000, ignore_prefix_bytes=0x1000)
        self.assertFalse(ignored.identical)
        self.assertEqual(ignored.differing_bytes, 1)
        self.assertEqual(ignored.differing_blocks, (2,))
        self.assertEqual(len(ignored.diff_regions), 1)
        self.assertEqual(ignored.diff_regions[0].offset, 0x2100)

        prefix_only = bytearray(stock)
        prefix_only[0x100:0x110] = b"\x55" * 0x10
        same_writable = compare_rom_images(
            stock, prefix_only, block_size=0x1000, ignore_prefix_bytes=0x1000
        )
        self.assertTrue(same_writable.identical)
        self.assertEqual(same_writable.differing_bytes, 0)
        self.assertEqual(same_writable.differing_blocks, ())
        self.assertEqual(same_writable.diff_regions, ())

        with self.assertRaises(ValueError):
            compare_rom_images(stock, tuned, block_size=0x1000, ignore_prefix_bytes=-1)

    def test_expected_ecu_rom_id_blocks_toctou_swap(self) -> None:
        sim = self._sim(ecu_id="PART-ECU_V2", rom_id="PART-ECU_V2", part_prefixes=("PART-",))
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()

        # Matching expected_ecu_rom_id (even without part prefix) allows cross-flash.
        pol_ok = FlashPolicy(
            read_only=False,
            dry_run=True,
            allow_rom_id_mismatch=True,
            expected_ecu_rom_id="ECU_V2",
            require_readback_backup=False,
        )
        pf_ok = self.fsm.preflight_write(
            sim,
            None,
            self.v3_img,
            rom_definition=self.v3_def,
            policy=pol_ok,
            confirmed=True,
            confirm_token=expected_confirmation_token("PART-ECU_V2", v3_sha),
            write_mode="full",
        )
        self.assertTrue(pf_ok.passed, pf_ok.blocking_failures)

        # If another ECU is connected at write time, expected_ecu_rom_id blocks fail-closed.
        sim.ecu_id = "PART-ECU_V9"
        sim.rom_id = "PART-ECU_V9"
        pf_swap = self.fsm.preflight_write(
            sim,
            None,
            self.v3_img,
            rom_definition=self.v3_def,
            policy=pol_ok,
            confirmed=True,
            confirm_token=expected_confirmation_token("PART-ECU_V9", v3_sha),
            write_mode="full",
        )
        self.assertFalse(pf_swap.passed)
        self.assertIn("rom_id_match", {c.code for c in pf_swap.blocking_failures})
        self.assertIn("does not match confirmed ECU ROM ID", pf_swap.blocking_failures[0].detail)

        # If live ECU fails to report any ROM ID when an expected ID was confirmed -> blocked.
        sim.ecu_id = ""
        sim.rom_id = ""
        pf_empty = self.fsm.preflight_write(
            sim,
            None,
            self.v3_img,
            rom_definition=self.v3_def,
            policy=pol_ok,
            confirmed=True,
            confirm_token=expected_confirmation_token("ECU", v3_sha),
            write_mode="full",
        )
        self.assertFalse(pf_empty.passed)
        self.assertIn("rom_id_match", {c.code for c in pf_empty.blocking_failures})

    def test_normal_write_blocked_when_ecu_in_bootloader_mode(self) -> None:
        sim = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2", part_prefixes=())
        sim.corrupted = True  # ECU is in low-ROM bootloader mode.
        v2_sha = hashlib.sha256(self.v2_img).hexdigest()
        pol = FlashPolicy(
            read_only=False,
            dry_run=False,
            allow_rom_id_mismatch=True,
            require_readback_backup=False,
            verify_after_write=False,
        )
        pf = self.fsm.preflight_write(
            sim,
            None,
            self.v2_img,
            rom_definition=self.v2_def,
            policy=pol,
            confirmed=True,
            confirm_token=expected_confirmation_token("ECU_V2", v2_sha),
            write_mode="full",
        )
        self.assertFalse(pf.passed)
        self.assertIn("ecu_mode", {c.code for c in pf.blocking_failures})
        out = self.fsm.write_rom(
            sim,
            None,
            self.v2_img,
            rom_definition=self.v2_def,
            policy=pol,
            confirmed=True,
            confirm_token=expected_confirmation_token("ECU_V2", v2_sha),
            mode="full",
        )
        self.assertFalse(out.ok)
        self.assertEqual(sim.write_rom_calls, 0)

    def test_arbitrary_cross_flash_warns_enforces_full_write_and_succeeds(self) -> None:
        sim = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2", part_prefixes=())
        v9_sha = hashlib.sha256(self.v9_img).hexdigest()
        tok = expected_confirmation_token("ECU_V2", v9_sha)

        with tempfile.TemporaryDirectory() as bdir:
            # Backup remains operator-controlled: when enabled, backup is still written.
            pol = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_rom_id_mismatch=True,
                require_readback_backup=True,
                verify_after_write=True,
                backup_dir=Path(bdir),
            )

            # Block write rejected for unknown cross-flash too.
            out_block = self.fsm.write_rom(
                sim,
                None,
                self.v9_img,
                rom_definition=self.v9_def,
                policy=pol,
                confirmed=True,
                confirm_token=tok,
                mode="block",
                supersessions=self.supersessions,
            )
            self.assertFalse(out_block.ok)
            self.assertEqual(sim.write_calls, 0)

            # Full write succeeds with advisory warning that pair is not in catalog.
            out_full = self.fsm.write_rom(
                sim,
                None,
                self.v9_img,
                rom_definition=self.v9_def,
                policy=pol,
                confirmed=True,
                confirm_token=tok,
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertTrue(out_full.ok, out_full.error)
            assert out_full.preflight is not None
            self.assertTrue(out_full.preflight.rom_id_mismatch)
            self.assertIsNone(out_full.preflight.supersession)
            self.assertEqual(len(out_full.preflight.warnings), 1)
            warn = out_full.preflight.warnings[0]
            self.assertEqual(warn.code, "rom_supersession")
            self.assertIn("ECU_V2", warn.detail)
            self.assertIn("ECU_V9", warn.detail)
            self.assertIn("compatibility catalog", warn.detail)
            self.assertEqual(sim.write_rom_calls, 1)
            self.assertEqual(sim.rom_bytes[:0x1000], self.v2_img[:0x1000])
            self.assertEqual(sim.rom_bytes[0x1000:], self.v9_img[0x1000:])
            assert out_full.backup_path is not None
            self.assertEqual(out_full.backup_path.read_bytes(), self.v2_img)

    def test_hard_safety_invariants_still_block_during_cross_flash(self) -> None:
        sim = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2", part_prefixes=())
        pol = FlashPolicy(
            read_only=False,
            dry_run=False,
            allow_rom_id_mismatch=True,
            require_readback_backup=False,
            verify_after_write=False,
        )

        # 1. Invalid target image checksums -> blocked.
        bad_cs = bytearray(self.v9_img)
        bad_cs[0x2500] ^= 0xFF
        bad_cs_bytes = bytes(bad_cs)
        pf_cs = self.fsm.preflight_write(
            sim,
            None,
            bad_cs_bytes,
            rom_definition=self.v9_def,
            policy=pol,
            confirmed=True,
            confirm_token=expected_confirmation_token(
                "ECU_V2", hashlib.sha256(bad_cs_bytes).hexdigest()
            ),
            write_mode="full",
        )
        self.assertFalse(pf_cs.passed)
        self.assertIn("checksum_valid", {c.code for c in pf_cs.blocking_failures})

        # 2. Flash size mismatch -> blocked.
        short_img = self.v9_img[:0x2000]
        pf_sz = self.fsm.preflight_write(
            sim,
            None,
            short_img,
            rom_definition=self.v9_def,
            policy=pol,
            confirmed=True,
            confirm_token=expected_confirmation_token(
                "ECU_V2", hashlib.sha256(short_img).hexdigest()
            ),
            write_mode="full",
        )
        self.assertFalse(pf_sz.passed)
        self.assertIn("image_size_match", {c.code for c in pf_sz.blocking_failures})

        # 3. Low battery voltage -> blocked.
        sim.battery_voltage = 10.9
        v9_sha = hashlib.sha256(self.v9_img).hexdigest()
        pf_vbat = self.fsm.preflight_write(
            sim,
            None,
            self.v9_img,
            rom_definition=self.v9_def,
            policy=pol,
            confirmed=True,
            confirm_token=expected_confirmation_token("ECU_V2", v9_sha),
            write_mode="full",
        )
        self.assertFalse(pf_vbat.passed)
        self.assertIn("battery_voltage", {c.code for c in pf_vbat.blocking_failures})
        sim.battery_voltage = 12.6

        # 4. Provider without allow_rom_id_mismatch kwarg on write_rom still works cleanly.
        plain_sim = SimulatedFlashProvider(
            self.v2_img,
            ecu_id="ECU_V2",
            rom_id="ECU_V2",
            block_size=0x1000,
            chunk_size=0x1000,
            write_hardware_qualified=True,
        )
        out_plain = self.fsm.write_rom(
            plain_sim,
            None,
            self.v9_img,
            rom_definition=self.v9_def,
            policy=pol,
            confirmed=True,
            confirm_token=expected_confirmation_token("ECU_V2", v9_sha),
            mode="full",
        )
        self.assertTrue(out_plain.ok, out_plain.error)
        self.assertEqual(plain_sim.rom_bytes, self.v9_img)

    def test_recovery_ignores_rom_id_mismatch_and_supersession_restrictions(self) -> None:
        sim = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2", part_prefixes=())
        sim.corrupted = True  # ECU already in low-ROM bootloader mode.
        v9_sha = hashlib.sha256(self.v9_img).hexdigest()
        rec_token = expected_confirmation_token("ECU_V2", v9_sha, operation="recovery")

        # Default policy has require_rom_id_match=True and allow_rom_id_mismatch=False.
        pol_default = FlashPolicy(
            read_only=False,
            dry_run=False,
            verify_after_write=True,
        )
        pf_rec = self.fsm.preflight_write(
            sim,
            None,
            self.v9_img,
            rom_definition=self.v9_def,
            policy=pol_default,
            confirmed=True,
            confirm_token=rec_token,
            operation="recovery",
            supersessions=self.supersessions,
            write_mode="full",
        )
        self.assertTrue(pf_rec.passed, pf_rec.blocking_failures)
        self.assertFalse(pf_rec.rom_id_mismatch)
        self.assertIsNone(pf_rec.supersession)
        self.assertFalse(any(c.code == "rom_supersession" for c in pf_rec.checks))

        rec_out = self.fsm.recover_ecu(
            sim,
            None,
            self.v9_img,
            rom_definition=self.v9_def,
            policy=pol_default,
            confirmed=True,
            confirm_token=rec_token,
        )
        self.assertTrue(rec_out.ok, rec_out.error)
        self.assertFalse(sim.corrupted)
        self.assertEqual(sim.rom_bytes[:0x1000], self.v2_img[:0x1000])
        self.assertEqual(sim.rom_bytes[0x1000:], self.v9_img[0x1000:])

    def test_protected_prefix_checksum_verification_and_advisory_formatters(self) -> None:
        # Pre-spliced readback image (V2 low-ROM + V3 body) verifies cleanly when the
        # provider protects [0..0x1000) and writable domains >= 0x1000 are valid.
        pre_spliced = self.v2_img[:0x1000] + self.v3_img[0x1000:]
        sim = self._sim(ecu_id="ECU_V3", rom_id="ECU_V3", part_prefixes=())
        pol = FlashPolicy(
            read_only=False,
            dry_run=True,
            require_readback_backup=False,
        )
        pf = self.fsm.preflight_write(
            sim,
            None,
            pre_spliced,
            rom_definition=self.v3_def,
            policy=pol,
        )
        self.assertTrue(pf.passed, pf.blocking_failures)

        # Formatter helpers cover both known and unknown pairs cleanly.
        adv = format_advisory_supersession(self.sup_entry)
        self.assertIn("ECU_V2 -> ECU_V3", adv)
        self.assertIn("factory-update", adv)
        self.assertIn("Sedan 5AT", adv)
        self.assertIn("Requires matching TCM calibration.", adv)
        self.assertIn("Direct factory software update.", adv)

        warn = format_unknown_cross_flash_warning("ECU_V2", "ECU_V9")
        self.assertIn("ECU_V2", warn)
        self.assertIn("ECU_V9", warn)
        self.assertIn("compatibility catalog", warn)


if __name__ == "__main__":
    unittest.main()
