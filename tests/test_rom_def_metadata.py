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

    def test_rom_defs_name_precedence_and_zip_priority_and_limits(self) -> None:
        from nulz.rom.def_sharded import MAX_DEF_ZIP_ENTRIES

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Multi-purpose pack.toml prefers rom_defs_name over generic pack name (folder).
            pack_root = root / "multi_pack"
            defs_dir = pack_root / "rom-defs"
            defs_dir.mkdir(parents=True)
            (pack_root / "pack.toml").write_text(
                "[pack]\n"
                'id = "acme.multi"\n'
                'name = "Acme Platform Data Pack"\n'
                'rom_defs_name = "Acme Platform ROM Definitions"\n'
                'rom_defs = "rom-defs"\n',
                encoding="utf-8",
            )
            (defs_dir / "index.json").write_text(
                json.dumps({"schema_version": 1, "name": "Fallback JSON Name"}),
                encoding="utf-8",
            )
            folder_info = resolve_definition_source_display_info(defs_dir)
            self.assertEqual(folder_info.display_name, "Acme Platform ROM Definitions")

            # ZIP pack: pack.toml beats index.json, shallow beats nested, rom_defs_name beats name.
            prio_zip = root / "priority_pack.zip"
            with zipfile.ZipFile(prio_zip, "w") as zf:
                zf.writestr(
                    "index.json",
                    json.dumps({"schema_version": 1, "name": "Root JSON Name"}),
                )
                zf.writestr(
                    "a/deep/pack.toml",
                    '[pack]\nname = "Deep Pack Name"\nrom_defs_name = "Deep ROM Defs"\n',
                )
                zf.writestr(
                    "z/pack.toml",
                    '[pack]\nname = "Shallow Data Pack"\nrom_defs_name = "Shallow ROM Defs"\n',
                )
            prio_info = resolve_definition_source_display_info(prio_zip)
            self.assertEqual(prio_info.display_name, "Shallow ROM Defs")

            # Shallow index.json beats lexicographically earlier deep index.json.
            json_zip = root / "depth_json.zip"
            with zipfile.ZipFile(json_zip, "w") as zf:
                zf.writestr(
                    "a/deep/index.json",
                    json.dumps({"schema_version": 1, "name": "Deep JSON"}),
                )
                zf.writestr(
                    "z/index.json",
                    json.dumps({"schema_version": 1, "name": "Shallow JSON"}),
                )
            json_info = resolve_definition_source_display_info(json_zip)
            self.assertEqual(json_info.display_name, "Shallow JSON")

            # Archive exceeding MAX_DEF_ZIP_ENTRIES falls back safely to filename.
            many_zip = root / "too_many_entries.zip"
            with zipfile.ZipFile(many_zip, "w") as zf:
                zf.writestr("pack.toml", '[pack]\nname = "Ignored Pack"\n')
                for idx in range(MAX_DEF_ZIP_ENTRIES + 2):
                    zf.writestr(f"e/{idx}.txt", "")
            many_info = resolve_definition_source_display_info(many_zip)
            self.assertEqual(many_info.display_name, "too_many_entries.zip")

            # Oversized metadata entry is rejected cleanly by safe_read_zip_member.
            big_zip = root / "oversized_meta.zip"
            with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(
                    "pack.toml",
                    '[pack]\nname = "Huge"\n# ' + ("x" * (3 * 1024 * 1024)),
                )
            big_info = resolve_definition_source_display_info(big_zip)
            self.assertEqual(big_info.display_name, "oversized_meta.zip")

    def test_zip_metadata_decrements_total_budget_across_candidates(self) -> None:
        from unittest import mock

        from nulz.rom import def_metadata

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            multi_zip = root / "multi_meta.zip"
            a_bytes = b'[pack]\nid = "a"\n'
            b_bytes = b'[pack]\nid = "b"\n'
            c_bytes = b'[pack]\nrom_defs_name = "Third Pack"\n'
            with zipfile.ZipFile(multi_zip, "w") as zf:
                zf.writestr("a/pack.toml", a_bytes)
                zf.writestr("b/pack.toml", b_bytes)
                zf.writestr("c/pack.toml", c_bytes)

            recorded: list[tuple[str, int, int]] = []
            orig_reader = def_metadata.safe_read_zip_member

            def _spy_reader(
                archive: zipfile.ZipFile,
                member: str,
                *,
                max_file_bytes: int,
                remaining_total_bytes: int,
            ) -> bytes:
                recorded.append((member, max_file_bytes, remaining_total_bytes))
                return orig_reader(
                    archive,
                    member,
                    max_file_bytes=max_file_bytes,
                    remaining_total_bytes=remaining_total_bytes,
                )

            with mock.patch.object(def_metadata, "safe_read_zip_member", side_effect=_spy_reader):
                info = resolve_definition_source_display_info(multi_zip)

            self.assertEqual(info.display_name, "Third Pack")
            total = def_metadata._MAX_TOTAL_META_BYTES
            self.assertEqual(
                [rem for _m, _mf, rem in recorded],
                [total, total - len(a_bytes), total - len(a_bytes) - len(b_bytes)],
            )

            # Once total budget reaches 0, subsequent candidates are skipped without reading.
            recorded.clear()
            tight_budget = len(a_bytes) + len(b_bytes)
            with (
                mock.patch.object(def_metadata, "_MAX_TOTAL_META_BYTES", tight_budget),
                mock.patch.object(def_metadata, "safe_read_zip_member", side_effect=_spy_reader),
            ):
                exhausted_info = resolve_definition_source_display_info(multi_zip)

            self.assertEqual(exhausted_info.display_name, "multi_meta.zip")
            self.assertEqual([m for m, _mf, _rem in recorded], ["a/pack.toml", "b/pack.toml"])

    def test_zip_metadata_ignores_macos_artifacts_and_preserves_json_depth_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # __MACOSX entries, AppleDouble ._ files, and directory entries are ignored.
            macos_toml_zip = root / "macos_toml.zip"
            with zipfile.ZipFile(macos_toml_zip, "w") as zf:
                zf.writestr("pack.toml/", "")
                zf.writestr("__MACOSX/pack.toml", '[pack]\nname = "Garbage"\n')
                zf.writestr("a/__MACOSX/pack.toml", '[pack]\nname = "Nested Garbage"\n')
                zf.writestr("._pack.toml", '[pack]\nname = "AppleDouble"\n')
                zf.writestr("data/pack.toml", '[pack]\nname = "Real Pack"\n')
            self.assertEqual(
                resolve_definition_source_display_info(macos_toml_zip).display_name,
                "Real Pack",
            )

            macos_json_zip = root / "macos_json.zip"
            with zipfile.ZipFile(macos_json_zip, "w") as zf:
                zf.writestr("__MACOSX/index.json", json.dumps({"name": "Garbage JSON"}))
                zf.writestr("._index.json", json.dumps({"name": "AppleDouble JSON"}))
                zf.writestr("data/index.json", json.dumps({"name": "Real JSON Pack"}))
            self.assertEqual(
                resolve_definition_source_display_info(macos_json_zip).display_name,
                "Real JSON Pack",
            )

            # Shallower rom-defs.json beats deeper index.json.
            root_defs_zip = root / "root_defs.zip"
            with zipfile.ZipFile(root_defs_zip, "w") as zf:
                zf.writestr("rom-defs.json", json.dumps({"name": "Root ROM Defs"}))
                zf.writestr("examples/index.json", json.dumps({"name": "Examples Index"}))
            self.assertEqual(
                resolve_definition_source_display_info(root_defs_zip).display_name,
                "Root ROM Defs",
            )

            # At the same depth, index.json still takes precedence over rom-defs.json.
            same_depth_zip = root / "same_depth.zip"
            with zipfile.ZipFile(same_depth_zip, "w") as zf:
                zf.writestr("a/rom-defs.json", json.dumps({"name": "Folder ROM Defs"}))
                zf.writestr("z/index.json", json.dumps({"name": "Folder Index"}))
            self.assertEqual(
                resolve_definition_source_display_info(same_depth_zip).display_name,
                "Folder Index",
            )


if __name__ == "__main__":
    unittest.main()
