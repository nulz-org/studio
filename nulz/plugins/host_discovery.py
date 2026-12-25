"""External plugin discovery helpers (re-exported from nulz_studio_sdk)."""

from __future__ import annotations

from nulz_studio_sdk.host_discovery import (
    collect_bundled_rom_definition_paths,
    collect_bundled_rom_definition_sources,
    discover_plugin_bundled_rom_defs,
    extract_raw_plugin_id,
    load_dir_manifest_plugin,
    load_dir_plugin,
    load_entry_point_plugins,
    load_plugin_dir_item,
    load_ui_plugins,
    load_zip_plugin,
    read_dir_manifest,
    read_zip_manifest,
    safe_plugin_rel_path,
)

__all__ = [
    "collect_bundled_rom_definition_paths",
    "collect_bundled_rom_definition_sources",
    "discover_plugin_bundled_rom_defs",
    "extract_raw_plugin_id",
    "load_dir_manifest_plugin",
    "load_dir_plugin",
    "load_entry_point_plugins",
    "load_plugin_dir_item",
    "load_ui_plugins",
    "load_zip_plugin",
    "read_dir_manifest",
    "read_zip_manifest",
    "safe_plugin_rel_path",
]
