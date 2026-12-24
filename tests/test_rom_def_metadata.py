"""Toolkit-free unit tests for ROM definition pack display name and origin resolution."""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from nulz.rom.def_manager import (
    PluginRomDefSource,
    resolve_definition_source_display_info,
)


class RomDefMetadataTest(unittest.TestCase):
    def test_plugin_source_uses_plugin_name_and_version_or_pack_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin_dir = root / "acme_plugin"
            defs_dir = plugin_dir / "data" / "rom-defs"
            defs_dir.mkdir(parents=True)
            (plugin_dir / "data" / "pack.toml").write_text(
                '[pack]\nid = "acme.ecu"\nrom_defs = "rom-defs"\n',
                encoding="utf-8",
            )
            ps = PluginRomDefSource(
                path=defs_dir.resolve(),
                plugin_id="acme.ecu",
                plugin_name="Acme ECU Suite",
                plugin_version="1.4.2",
                builtin=False,
                plugin_root=plugin_dir.resolve(),
            )
            info = resolve_definition_source_display_info(defs_dir, plugin_sources=(ps,))
            self.assertEqual(info.display_name, "Acme ECU Suite ROM Definitions")
            self.assertEqual(info.origin, "Plugin: Acme ECU Suite v1.4.2")
            self.assertEqual(info.resolved_path, str(defs_dir.resolve()))

            # Explicit pack name in data/pack.toml overrides generic "<Plugin> ROM Definitions".
            (plugin_dir / "data" / "pack.toml").write_text(
                '[pack]\nid = "acme.ecu"\nname = "Acme Stage 2 ROM Pack"\nrom_defs = "rom-defs"\n',
                encoding="utf-8",
            )
            info_named = resolve_definition_source_display_info(defs_dir, plugin_sources=(ps,))
            self.assertEqual(info_named.display_name, "Acme Stage 2 ROM Pack")
            self.assertEqual(info_named.origin, "Plugin: Acme ECU Suite v1.4.2")

            # Built-in plugin reports Built-in origin.
            builtin_ps = PluginRomDefSource(
                path=defs_dir.resolve(),
                plugin_id="core.builtin_defs",
                plugin_name="Core Built-in",
                plugin_version="1.0.0",
                builtin=True,
                plugin_root=plugin_dir.resolve(),
            )
            info_builtin = resolve_definition_source_display_info(
                defs_dir, plugin_sources=(builtin_ps,)
            )
            self.assertEqual(info_builtin.origin, "Built-in")

    def test_local_folder_file_and_named_json_or_zip_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Plain local folder falls back to folder name.
            plain_dir = root / "my-custom-defs"
            plain_dir.mkdir()
            dir_info = resolve_definition_source_display_info(plain_dir)
            self.assertEqual(dir_info.display_name, "my-custom-defs")
            self.assertEqual(dir_info.origin, "Local folder")
            self.assertEqual(dir_info.resolved_path, str(plain_dir.resolve()))

            # Local folder with named index.json displays human-readable pack name.
            named_dir = root / "rom-defs"
            named_dir.mkdir()
            (named_dir / "index.json").write_text(
                json.dumps({"schema_version": 1, "name": "Track Calibration Pack", "shards": []}),
                encoding="utf-8",
            )
            named_dir_info = resolve_definition_source_display_info(named_dir)
            self.assertEqual(named_dir_info.display_name, "Track Calibration Pack")
            self.assertEqual(named_dir_info.origin, "Local folder")

            # Plain local XML file falls back to filename.
            xml_file = root / "custom_ecu.xml"
            xml_file.write_text("<roms/>", encoding="utf-8")
            xml_info = resolve_definition_source_display_info(xml_file)
            self.assertEqual(xml_info.display_name, "custom_ecu.xml")
            self.assertEqual(xml_info.origin, "Local file")
            self.assertEqual(xml_info.resolved_path, str(xml_file.resolve()))

            # Named ZIP pack reads pack_name from index.json inside archive.
            zip_path = root / "bundle.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr(
                    "rom-defs/index.json",
                    json.dumps({"schema_version": 1, "pack_name": "Dyno ZIP Pack"}),
                )
            zip_info = resolve_definition_source_display_info(zip_path)
            self.assertEqual(zip_info.display_name, "Dyno ZIP Pack")
            self.assertEqual(zip_info.origin, "Local file")
            self.assertEqual(zip_info.resolved_path, str(zip_path.resolve()))


if __name__ == "__main__":
    unittest.main()
