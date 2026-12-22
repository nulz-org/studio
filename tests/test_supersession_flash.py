"""Unit tests for flash state machine ROM supersession flows."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from typing import Any

from nulz.flashing import (
    FlashEcuIdentity,
    FlashPolicy,
    FlashStateMachine,
    expected_confirmation_token,
)
from nulz.rom import (
    RomSupersession,
)
from nulz.rom.checksums import ChecksumRegistry
from tests._supersession_helpers import (
    _build_checksummed_rom,
    _LayoutChecksumProvider,
    _SupersessionSimProvider,
)


class FlashSupersessionStateMachineTests(unittest.TestCase):
    """Tests for two-stage fail-closed ROM supersession in FlashStateMachine."""

    def setUp(self) -> None:
        self.v2_img, self.v2_layout, self.v2_def = _build_checksummed_rom(
            rom_id="ECU_V2", prefix_fill=0x11, body_fill=0x22
        )
        self.v3_img, self.v3_layout, self.v3_def = _build_checksummed_rom(
            rom_id="ECU_V3", prefix_fill=0x99, body_fill=0x55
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
        )
        self.supersessions = {self.sup_entry.source: self.sup_entry}
        self.cs_registry = ChecksumRegistry((_LayoutChecksumProvider(),))
        self.fsm = FlashStateMachine(checksum_registry=self.cs_registry)

    def _sim(self, **kwargs: Any) -> _SupersessionSimProvider:
        defaults: dict[str, Any] = {
            "ecu_id": "PART-ECU_V2",
            "rom_id": "PART-ECU_V2",
            "part_prefixes": ("PART-",),
            "key32_field": "key32",
            "key32_value": "0x11223344",
        }
        defaults.update(kwargs)
        return _SupersessionSimProvider(self.v2_img, **defaults)

    def test_stage_a_fail_closed_defaults_and_gates(self) -> None:
        sim = self._sim()
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()

        with tempfile.TemporaryDirectory() as bdir:
            # 1. Fail-closed default: allow_declared_supersession=False rejects supersession.
            pol_default = FlashPolicy(
                read_only=False,
                dry_run=False,
                backup_dir=Path(bdir),
            )
            pf_default = self.fsm.preflight_write(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_default,
                confirmed=True,
                confirm_token=expected_confirmation_token("ECU_V2", v3_sha),
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_default.passed)
            self.assertIsNone(pf_default.supersession)
            id_chk = next(c for c in pf_default.checks if c.code == "rom_id_match")
            self.assertFalse(id_chk.passed)
            self.assertIn("allow_declared_supersession is disabled", id_chk.detail)

            # 2. Block write mode rejected when requires_full_write=True
            pol_sup = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                backup_dir=Path(bdir),
            )
            sup_token = expected_confirmation_token(
                "PART-ECU_V2",
                v3_sha,
                supersession_pair=("ECU_V2", "ECU_V3"),
            )
            pf_block = self.fsm.preflight_write(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="block",
            )
            self.assertFalse(pf_block.passed)
            self.assertIsNone(pf_block.supersession)
            sup_chk_blk = next(c for c in pf_block.checks if c.code == "rom_supersession")
            self.assertFalse(sup_chk_blk.passed)
            self.assertIn("write_mode='full'", sup_chk_blk.detail)

            # 3. Disabled readback backup rejected
            pol_nobkp = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=False,
                backup_dir=Path(bdir),
            )
            pf_nobkp = self.fsm.preflight_write(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_nobkp,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_nobkp.passed)
            sup_chk_nb = next(c for c in pf_nobkp.checks if c.code == "rom_supersession")
            self.assertIn("require_readback_backup=True", sup_chk_nb.detail)

            # 4. Missing or mismatched key32 rejected; key32_5fe0 accepted
            sim_nokey = self._sim(key32_value=None)
            pf_nokey = self.fsm.preflight_write(
                sim_nokey,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_nokey.passed)
            self.assertIn(
                "key32", next(c for c in pf_nokey.checks if c.code == "rom_supersession").detail
            )

            sim_badkey = self._sim(key32_value="0xDEADBEEF")
            pf_badkey = self.fsm.preflight_write(
                sim_badkey,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_badkey.passed)
            self.assertIn(
                "0xDEADBEEF",
                next(c for c in pf_badkey.checks if c.code == "rom_supersession").detail,
            )

            sim_altkey = self._sim(key32_field="key32_5fe0", key32_value="0x11223344")
            # 5. Same-ID confirmation token MUST NOT authorize supersession
            same_id_token = expected_confirmation_token("PART-ECU_V2", v3_sha)
            self.assertNotEqual(same_id_token, sup_token)
            self.assertIn("ECU_V2->ECU_V3", sup_token)
            pf_badtok = self.fsm.preflight_write(
                sim_altkey,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=same_id_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_badtok.passed)
            self.assertEqual(pf_badtok.expected_token, sup_token)
            self.assertFalse(
                next(c for c in pf_badtok.checks if c.code == "operator_confirmation").passed
            )

            # 6. Full valid Stage A preflight passes with supersession details
            pf_ok = self.fsm.preflight_write(
                sim_altkey,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertTrue(pf_ok.passed, pf_ok.blocking_failures)
            self.assertEqual(pf_ok.supersession, self.sup_entry)
            sup_chk_ok = next(c for c in pf_ok.checks if c.code == "rom_supersession")
            self.assertTrue(sup_chk_ok.passed)
            self.assertIn("ECU_V2 -> ECU_V3", sup_chk_ok.detail)
            self.assertIn("Sedan 5AT", sup_chk_ok.detail)
            self.assertIn("Requires matching TCM calibration.", sup_chk_ok.detail)

            # 7. Recovery operation never permits supersession
            pf_rec = self.fsm.preflight_write(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=expected_confirmation_token(
                    "PART-ECU_V2",
                    v3_sha,
                    operation="recovery",
                    supersession_pair=("ECU_V2", "ECU_V3"),
                ),
                operation="recovery",
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_rec.passed)
            self.assertIsNone(pf_rec.supersession)

    def test_stage_b_aborts_before_erase_on_bootloader_sha256_mismatch(self) -> None:
        # Same ECU ID and same key32, but different bootloader bytes inside [0..0x1000)
        rogue_v2 = bytearray(self.v2_img)
        rogue_v2[0x120] ^= 0xFF
        sim = _SupersessionSimProvider(
            bytes(rogue_v2),
            ecu_id="ECU_V2",
            rom_id="ECU_V2",
            key32_value="0x11223344",
        )
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()
        sup_token = expected_confirmation_token(
            "ECU_V2", v3_sha, supersession_pair=("ECU_V2", "ECU_V3")
        )
        with tempfile.TemporaryDirectory() as bdir:
            pol = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                backup_dir=Path(bdir),
            )
            outcome = self.fsm.write_rom(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertFalse(outcome.ok)
            self.assertEqual(outcome.state, "error")
            self.assertFalse(outcome.ecu_corrupted_possible)
            self.assertEqual(outcome.blocks_written, ())
            self.assertIn("bootloader SHA-256", outcome.error)
            # Backup was persisted, and ZERO write/erase calls reached provider
            self.assertIsNotNone(outcome.backup_path)
            assert outcome.backup_path is not None
            self.assertTrue(outcome.backup_path.is_file())
            self.assertEqual(sim.write_rom_calls, 0)
            self.assertEqual(sim.write_blocks_direct_calls, 0)
            self.assertEqual(sim.write_calls, 0)
            self.assertEqual(sim.rom_bytes, bytes(rogue_v2))

    def test_stage_b_in_memory_splice_and_full_v2_to_v3_write_success(self) -> None:
        sim = self._sim()
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()
        sup_token = expected_confirmation_token(
            "PART-ECU_V2", v3_sha, supersession_pair=("ECU_V2", "ECU_V3")
        )
        # Ensure target V3 image has a different prefix from ECU V2 before flashing
        self.assertNotEqual(self.v3_img[:0x1000], self.v2_img[:0x1000])
        expected_spliced = self.v2_img[:0x1000] + self.v3_img[0x1000:]

        with tempfile.TemporaryDirectory() as bdir:
            pol = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                verify_after_write=True,
                backup_dir=Path(bdir),
            )
            outcome = self.fsm.write_rom(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertTrue(outcome.ok, outcome.error)
            self.assertEqual(outcome.state, "complete")
            self.assertFalse(outcome.ecu_corrupted_possible)
            self.assertEqual(sim.write_rom_calls, 1)
            self.assertEqual(sim.write_blocks_direct_calls, 0)
            self.assertEqual(sim.last_reference_image, self.v2_img)
            self.assertEqual(sim.last_written_image, expected_spliced)
            self.assertEqual(sim.rom_bytes, expected_spliced)
            self.assertEqual(outcome.sha256, hashlib.sha256(expected_spliced).hexdigest())
            self.assertIn("spliced ECU prefix", outcome.detail)
            self.assertIsNotNone(outcome.backup_path)
            assert outcome.backup_path is not None
            self.assertEqual(outcome.backup_path.read_bytes(), self.v2_img)

    def test_stage_b_pre_spliced_offline_image_passthrough(self) -> None:
        sim = self._sim()
        # Pre-spliced offline image: V2 bootloader prefix + V3 body
        pre_spliced = self.v2_img[:0x1000] + self.v3_img[0x1000:]
        pre_sha = hashlib.sha256(pre_spliced).hexdigest()
        sup_token = expected_confirmation_token(
            "PART-ECU_V2", pre_sha, supersession_pair=("ECU_V2", "ECU_V3")
        )
        with tempfile.TemporaryDirectory() as bdir:
            pol = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                verify_after_write=True,
                backup_dir=Path(bdir),
            )
            outcome = self.fsm.write_rom(
                sim,
                None,
                pre_spliced,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertTrue(outcome.ok, outcome.error)
            self.assertEqual(sim.write_rom_calls, 1)
            self.assertEqual(sim.write_blocks_direct_calls, 0)
            self.assertEqual(sim.rom_bytes, pre_spliced)
            self.assertIn("pre-spliced prefix", outcome.detail)

    def test_stage_b_aborts_before_erase_if_post_splice_checksum_breaks(self) -> None:
        # Target writable checksum domain covers [0x0000..end), so replacing [0..0x1000)
        # invalidates it.
        v3_coupled_img, _lay, v3_coupled_def = _build_checksummed_rom(
            rom_id="ECU_V3",
            prefix_fill=0x99,
            body_fill=0x55,
            writable_covers_prefix=True,
        )
        sim = self._sim()
        img_sha = hashlib.sha256(v3_coupled_img).hexdigest()
        sup_token = expected_confirmation_token(
            "PART-ECU_V2", img_sha, supersession_pair=("ECU_V2", "ECU_V3")
        )
        with tempfile.TemporaryDirectory() as bdir:
            pol = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                backup_dir=Path(bdir),
            )
            outcome = self.fsm.write_rom(
                sim,
                None,
                v3_coupled_img,
                rom_definition=v3_coupled_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertFalse(outcome.ok)
            self.assertFalse(outcome.ecu_corrupted_possible)
            self.assertIn("post-splice checksum", outcome.error)
            self.assertEqual(sim.write_rom_calls, 0)
            self.assertEqual(sim.write_calls, 0)
            self.assertEqual(sim.rom_bytes, self.v2_img)

    def test_stage_a_hardening_bootloader_protected_prefix_conflicting_key32_and_cs_fallback(
        self,
    ) -> None:
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()
        sup_token = expected_confirmation_token(
            "ECU_V2", v3_sha, supersession_pair=("ECU_V2", "ECU_V3")
        )
        with tempfile.TemporaryDirectory() as bdir:
            pol = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                backup_dir=Path(bdir),
            )

            # 1. ECU in low-ROM bootloader mode rejected in Stage A
            sim_boot = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2")
            sim_boot.corrupted = True
            pf_boot = self.fsm.preflight_write(
                sim_boot,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_boot.passed)
            self.assertIn(
                "bootloader",
                next(c for c in pf_boot.checks if c.code == "rom_supersession").detail.lower(),
            )

            # 2. splice_offset < provider protected_prefix_bytes rejected in Stage A
            sim_prot = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2", protected_prefix_bytes=0x2000)
            pf_prot = self.fsm.preflight_write(
                sim_prot,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_prot.passed)
            self.assertIn(
                "protected_prefix_bytes",
                next(c for c in pf_prot.checks if c.code == "rom_supersession").detail,
            )

            # 3. Conflicting key32 vs key32_5fe0 in ident.extra rejected fail-closed
            sim_conflict = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2")
            orig_ident = sim_conflict.identify_ecu()
            conflict_ident = FlashEcuIdentity(
                ecu_id=orig_ident.ecu_id,
                rom_id=orig_ident.rom_id,
                mcu=orig_ident.mcu,
                rom_size=orig_ident.rom_size,
                protocol=orig_ident.protocol,
                battery_voltage=orig_ident.battery_voltage,
                extra={"key32": "0x11223344", "key32_5fe0": "0x55667788"},
            )
            pf_conflict = self.fsm.preflight_write(
                sim_conflict,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                ecu_identity=conflict_ident,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_conflict.passed)
            self.assertIn(
                "conflicting ECU key32",
                next(c for c in pf_conflict.checks if c.code == "rom_supersession").detail,
            )

            # 4. Stage A checksum fallback to definition.checksum_layout when registry is empty
            empty_fsm = FlashStateMachine(checksum_registry=ChecksumRegistry())
            sim_ok = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2")
            pf_fallback = empty_fsm.preflight_write(
                sim_ok,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertTrue(pf_fallback.passed, pf_fallback.blocking_failures)
            self.assertTrue(
                next(c for c in pf_fallback.checks if c.code == "checksum_valid").passed
            )

            # 5. Live write outcome returns spliced rom_bytes
            out = empty_fsm.write_rom(
                sim_ok,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertTrue(out.ok, out.error)
            self.assertEqual(out.rom_bytes, self.v2_img[:0x1000] + self.v3_img[0x1000:])


if __name__ == "__main__":
    unittest.main()
