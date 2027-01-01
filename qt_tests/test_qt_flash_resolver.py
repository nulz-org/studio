"""Offscreen PySide6 tests for resolver-backed flasher definition lookup."""

from __future__ import annotations

import json
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any, cast

from nulz_studio_sdk import (
    OverlayTableSpec,
    RomDefinitionOverlay,
    RomFeatureInfo,
    RomImageResolution,
)

from nulz.flashing import FlashEcuIdentity, SimulatedFlashProvider
from nulz.qt_ui.dialogs._flash_confirm_dialogs import _build_write_mode_options
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom import ChecksumDomainStatus, ChecksumReport, load_definition_pack
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

_ROM_SIZE = 512
_MARKER_ADDR = 0x1E0


def _build_pack(root: Path) -> Any:
    pack_doc: dict[str, Any] = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYNTH_FLASH_A",
                    "internal_id_address": 0,
                    "internal_id_string": "SFLA01",
                    "file_size": _ROM_SIZE,
                    "endian": "big",
                },
                "tables": [
                    {
                        "id": "main_fuel",
                        "type": "2D",
                        "name": "Main Fuel",
                        "category": "Fuel",
                        "description": "Stock fuel table",
                        "address": 0x0020,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "scaling": {
                            "name": "raw",
                            "units": "raw",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    }
                ],
            }
        ],
    }
    path = root / "flash_pack.romdef.json"
    path.write_text(json.dumps(pack_doc), encoding="utf-8")
    return load_definition_pack(path)


class _FlashSynthResolver:
    resolver_id = "qt.flash.resolver"
    display_name = "Qt Flash Resolver"
    priority = 10

    def __init__(self, *, match_kind: str = "patched") -> None:
        self._match_kind = match_kind

    def resolve_image(
        self,
        image: bytes,
        /,
        *,
        base_definition: Any = None,
        pack: Any = None,
    ) -> RomImageResolution | None:
        del base_definition
        if len(image) != _ROM_SIZE or image[_MARKER_ADDR : _MARKER_ADDR + 4] != b"PAT!":
            return None
        base_def = pack.by_id("SYNTH_FLASH_A") if pack is not None else None
        return RomImageResolution(
            match_kind=cast("Any", self._match_kind),
            code_layout_id="layout_flash_a",
            checksum_layout_id="cs_flash_a",
            base_definition=base_def,
            base_xmlid="SYNTH_FLASH_A",
            resolver_id=self.resolver_id,
        )


class _FlashSynthOverlay:
    provider_id = "qt.flash.overlay"
    display_name = "Qt Flash Overlay"
    priority = 10

    def __init__(self, *, collide: bool = False) -> None:
        self._collide = collide

    def resolve_overlay(self, image: bytes, base_definition: Any, /) -> RomDefinitionOverlay | None:
        del base_definition
        if image[_MARKER_ADDR : _MARKER_ADDR + 4] != b"PAT!":
            return None
        table_id = "main_fuel" if self._collide else "custom_boost"
        added = OverlayTableSpec.from_dict(
            {
                "id": table_id,
                "type": "2D",
                "name": "Custom Boost",
                "category": "Custom",
                "description": "Overlay table",
                "address": 0x0080,
                "storage_type": "uint8",
                "endian": "big",
                "size_x": 4,
                "size_y": 1,
                "scaling": {
                    "name": "raw",
                    "units": "raw",
                    "expression": "x",
                    "to_raw": "x",
                    "format": "0",
                },
            },
            feature_id="boost_ctrl",
        )
        return RomDefinitionOverlay(
            detected_features=(
                RomFeatureInfo(id="boost_ctrl", label="Boost Control", source="qt-test"),
            ),
            table_renames={"main_fuel": "Main Fuel (Patched)"},
            added_tables=(added,),
        )


class QtFlashResolverLookupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_resolve_flash_rom_definition_uses_resolvers_and_overlays(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pack = _build_pack(root)
            settings_path = root / "flash_resolver_env" / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            orig_rom_plugin = getattr(win, "rom_plugin", None)
            try:
                self.app.processEvents()
                win.rom_plugin = cast("Any", types.SimpleNamespace(session=None, pack=pack))
                win.plugin_host.rom_image_resolvers.register(_FlashSynthResolver())
                win.plugin_host.rom_overlay_providers.register(_FlashSynthOverlay())

                # Patched calibration variant: bare pack.match_image() returns None,
                # but resolver + overlay lookup materializes the effective definition.
                patched_variant = bytearray(_ROM_SIZE)
                patched_variant[0:6] = b"SFLV99"
                patched_variant[_MARKER_ADDR : _MARKER_ADDR + 4] = b"PAT!"
                patched_bytes = bytes(patched_variant)
                self.assertIsNone(pack.match_image(patched_bytes))

                resolved = win._resolve_flash_rom_definition(patched_bytes)
                assert resolved is not None
                self.assertEqual(resolved.rom_id.xmlid, "SYNTH_FLASH_A")
                self.assertEqual(resolved.match_kind, "patched")
                self.assertEqual(resolved.code_layout_id, "layout_flash_a")
                self.assertEqual(resolved.checksum_layout_id, "cs_flash_a")
                self.assertIsNotNone(resolved.table_by_id("custom_boost"))
                main_fuel = resolved.table_by_id("main_fuel")
                assert main_fuel is not None
                self.assertEqual(main_fuel.name, "Main Fuel (Patched)")
                self.assertEqual(len(resolved.detected_features), 1)
                self.assertEqual(resolved.detected_features[0].id, "boost_ctrl")

                # Empty / unknown payloads return None cleanly.
                self.assertIsNone(win._resolve_flash_rom_definition(b""))
                self.assertIsNone(win._resolve_flash_rom_definition(b"\x00" * _ROM_SIZE))

                # Invalid overlay materialization drops ONLY the broken overlay while preserving
                # match_kind, code_layout_id, and checksum_layout_id (including superseded).
                win.plugin_host.rom_image_resolvers.register(
                    _FlashSynthResolver(match_kind="superseded"), replace=True
                )
                win.plugin_host.rom_overlay_providers.register(
                    _FlashSynthOverlay(collide=True), replace=True
                )
                fallback_def, fallback_res = win._resolve_flash_rom_image(patched_bytes)
                assert fallback_def is not None
                assert fallback_res is not None
                self.assertEqual(fallback_def.rom_id.xmlid, "SYNTH_FLASH_A")
                self.assertEqual(fallback_def.match_kind, "superseded")
                self.assertEqual(fallback_def.code_layout_id, "layout_flash_a")
                self.assertEqual(fallback_def.checksum_layout_id, "cs_flash_a")
                self.assertEqual(fallback_res.match_kind, "superseded")
                self.assertIsNone(fallback_res.overlay)
                self.assertIsNone(fallback_def.table_by_id("custom_boost"))

                # End-to-end FlashDialog resolution handoff: non-stock variant writes when
                # live ECU matches embedded ID, audits mismatch against base donor ID, and
                # locks superseded images to full write mode.
                win.plugin_host.rom_image_resolvers.register(
                    _FlashSynthResolver(match_kind="patched"), replace=True
                )
                win.plugin_host.rom_overlay_providers.register(_FlashSynthOverlay(), replace=True)

                ecu_img = bytearray(patched_bytes)
                ecu_img[0x20] ^= 0x11
                sim_variant = SimulatedFlashProvider(
                    bytes(ecu_img),
                    provider_id="sim.qt.variant",
                    ecu_id="SFLV99",
                    rom_id="SFLV99",
                    block_size=0x100,
                    chunk_size=0x100,
                    battery_voltage=12.6,
                    write_hardware_qualified=True,
                )
                win.plugin_host.flash_providers.register(sim_variant, replace=True)
                dlg = FlashDialog(
                    win.plugin_host.flash_providers,
                    checksum_registry=win.plugin_host.checksums,
                    transport_registry=win.plugin_host.transports,
                    rom_definition_resolver=win._resolve_flash_rom_definition,
                    rom_image_resolver=win._resolve_flash_rom_image,
                    parent=win,
                )
                try:
                    dlg.set_checksum_verifier(
                        lambda _img: ChecksumReport(
                            layout_key="sim",
                            domains=(ChecksumDomainStatus("main", "sum16", 0, 1, 1),),
                        )
                    )
                    self.assertTrue(dlg.select_provider("sim.qt.variant"))
                    dlg.set_target_image(
                        patched_bytes,
                        reference_image=bytes(ecu_img),
                        label="SFLV99_patched.bin",
                    )
                    assert dlg._rom_definition is not None
                    assert dlg._target_resolution is not None
                    self.assertEqual(dlg._target_resolution.match_kind, "patched")

                    # Audit against base donor ID ("SFLA01") must detect mismatch (not match xmlid).
                    dlg._last_identity = FlashEcuIdentity(
                        ecu_id="SFLA01", rom_id="SFLA01", rom_size=_ROM_SIZE
                    )
                    dlg._run_local_image_audit()
                    self.assertTrue(dlg._last_rom_id_mismatch)

                    # Audit against matching embedded ID ("SFLV99") passes and write_rom succeeds.
                    dlg._last_identity = FlashEcuIdentity(
                        ecu_id="SFLV99", rom_id="SFLV99", rom_size=_ROM_SIZE
                    )
                    dlg._run_local_image_audit()
                    self.assertFalse(dlg._last_rom_id_mismatch)
                    out = dlg.run_write(mode="block")
                    self.assertTrue(out.ok, out.error)

                    # Superseded match_kind restricts confirm write mode options to full flash only.
                    win.plugin_host.rom_image_resolvers.register(
                        _FlashSynthResolver(match_kind="superseded"), replace=True
                    )
                    dlg.set_target_image(
                        patched_bytes,
                        reference_image=bytes(ecu_img),
                        label="SFLV99_superseded.bin",
                    )
                    opts, note = _build_write_mode_options(dlg, patched_bytes)
                    self.assertEqual([val for _lbl, val in opts], ["full"])
                    self.assertIn("Superseded", note)
                finally:
                    dlg.cleanup_signals()
                    dlg.close()
            finally:
                win.rom_plugin = orig_rom_plugin
                win.close()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
