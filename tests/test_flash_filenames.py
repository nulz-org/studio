"""Toolkit-free unit tests for rich, dot-free ECU ROM and EEPROM readback filenames."""

from __future__ import annotations

import datetime as dt
import re
import unittest

from nulz.flashing import (
    FlashEcuIdentity,
    default_readback_filename,
    sanitize_filename_segment,
)


class FlashReadbackFilenameTest(unittest.TestCase):
    def test_full_identity_rom_and_eeprom_filenames(self) -> None:
        ts = dt.datetime(2026, 12, 25, 14, 30, 5, tzinfo=dt.UTC)
        ident = FlashEcuIdentity(
            ecu_id="ECU99",
            rom_id="SYN01",
            mcu="MCU-32X",
            rom_size=1_572_864,  # 1.5 MiB
            extra={"cal_id": "CAL42"},
        )
        rom_name = default_readback_filename(ident, kind="rom", timestamp=ts)
        self.assertEqual(rom_name, "SYN01_MCU-32X_1_5MB_CAL42_20261225-143005_read.bin")
        self.assertEqual(rom_name.count("."), 1)
        self.assertTrue(rom_name.endswith(".bin"))

        eep_name = default_readback_filename(
            ident,
            kind="eeprom",
            image_size=4096,
            timestamp=ts,
        )
        self.assertEqual(eep_name, "SYN01_MCU-32X_4KB_CAL42_20261225-143005_eeprom.bin")
        self.assertEqual(eep_name.count("."), 1)
        self.assertTrue(eep_name.endswith(".bin"))

    def test_partial_identity_and_duplicate_cal_id_omission(self) -> None:
        ts = dt.datetime(2026, 12, 25, 9, 5, 1, tzinfo=dt.UTC)

        # cal_id duplicates rom_id (case-insensitively) -> omitted cleanly.
        dup_ident = FlashEcuIdentity(
            rom_id="ROM7A",
            mcu="MCU16",
            rom_size=1_048_576,  # 1.0 MiB -> 1MB
            extra={"cal_id": "rom7a"},
        )
        self.assertEqual(
            default_readback_filename(dup_ident, kind="rom", timestamp=ts),
            "ROM7A_MCU16_1MB_20261225-090501_read.bin",
        )

        # Partial identity with only ecu_id and fallback provider image_size.
        partial = FlashEcuIdentity(ecu_id="ECU12")
        self.assertEqual(
            default_readback_filename(partial, kind="rom", image_size=524_288, timestamp=ts),
            "ECU12_512KB_20261225-090501_read.bin",
        )

        # Partial identity with zero sizes omits the size segment cleanly.
        self.assertEqual(
            default_readback_filename(partial, kind="eeprom", image_size=0, timestamp=ts),
            "ECU12_20261225-090501_eeprom.bin",
        )

    def test_dot_and_special_character_sanitization(self) -> None:
        ts = dt.datetime(2026, 12, 25, 18, 0, 0, tzinfo=dt.UTC)
        ident = FlashEcuIdentity(
            rom_id="REV.1.2/A",
            mcu="MCU.705.X (rev.2)",
            rom_size=1_310_720,  # 1.25 MiB -> 1_25MB
            extra={"cal_id": "CAL.9.0 beta"},
        )
        name = default_readback_filename(ident, kind="rom", timestamp=ts)
        self.assertEqual(
            name,
            "REV_1_2_A_MCU_705_X_rev_2_1_25MB_CAL_9_0_beta_20261225-180000_read.bin",
        )
        stem, dot, ext = name.rpartition(".")
        self.assertEqual(dot, ".")
        self.assertEqual(ext, "bin")
        self.assertNotIn(".", stem)
        self.assertEqual(sanitize_filename_segment("...a.b.."), "a_b")
        self.assertEqual(sanitize_filename_segment("..."), "")

    def test_unidentified_fallback_uses_provider_slug_or_ecu(self) -> None:
        ts = dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=dt.UTC)

        # Fallback to provider_id slug when Identify ECU has not been executed.
        rom_from_pid = default_readback_filename(
            None,
            kind="rom",
            provider_id="acme.can.flasher",
            provider_name="Acme CAN Flasher v1.2",
            image_size=1_572_864,
            timestamp=ts,
        )
        self.assertEqual(rom_from_pid, "acme_can_flasher_1_5MB_20261225-120000_read.bin")
        self.assertEqual(rom_from_pid.count("."), 1)

        # Fallback to provider_name when provider_id is absent.
        eep_from_name = default_readback_filename(
            None,
            kind="eeprom",
            provider_name="Acme K-Line v2.0",
            image_size=4096,
            timestamp=ts,
        )
        self.assertEqual(eep_from_name, "Acme_K-Line_v2_0_4KB_20261225-120000_eeprom.bin")
        self.assertEqual(eep_from_name.count("."), 1)

        # Ultimate fallback to "ecu" when neither identity nor provider metadata exists.
        bare = default_readback_filename(None, kind="rom", timestamp=ts)
        self.assertEqual(bare, "ecu_20261225-120000_read.bin")

        # Default live timestamp matches YYYYMMDD-HHMMSS and keeps stem dot-free.
        live = default_readback_filename(None, kind="rom", provider_id="sim.basic")
        self.assertRegex(live, r"^sim_basic_\d{8}-\d{6}_read\.bin$")
        self.assertEqual(live.count("."), 1)
        self.assertIsNotNone(re.fullmatch(r"[^.]+\.bin", live))


if __name__ == "__main__":
    unittest.main()
