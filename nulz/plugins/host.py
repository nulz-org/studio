"""Versioned PluginHost (re-exported from nulz_studio_sdk)."""

from __future__ import annotations

from nulz_studio_sdk.host import (
    CORE_PLUGIN_ID,
    DEFAULT_ENTRY_POINT_GROUP,
    PluginContext,
    PluginHost,
    PluginRecord,
    PluginState,
    UiPluginContext,
)
from nulz_studio_sdk.host_loader import (
    _MAX_MANIFEST_BYTES,
    _MAX_ZIP_MEMBERS,
    _MAX_ZIP_TOTAL_BYTES,
    _assert_no_symlinks_in_dir,
    _clear_module_prefix,
    _clear_zip_import_cache,
    _load_entrypoint_from_dir,
    _load_entrypoint_from_zip,
    _load_py_file,
    _parse_entrypoint,
    _read_zip_manifest_bytes,
    _restore_sys_modules,
    _snapshot_and_clear_module_prefix,
    _unique_mod_name,
    _validate_manifest_toml,
    _validate_zip_members,
)

__all__ = [
    "CORE_PLUGIN_ID",
    "DEFAULT_ENTRY_POINT_GROUP",
    "_MAX_MANIFEST_BYTES",
    "_MAX_ZIP_MEMBERS",
    "_MAX_ZIP_TOTAL_BYTES",
    "PluginContext",
    "PluginHost",
    "PluginRecord",
    "PluginState",
    "UiPluginContext",
    "_assert_no_symlinks_in_dir",
    "_clear_module_prefix",
    "_clear_zip_import_cache",
    "_load_entrypoint_from_dir",
    "_load_entrypoint_from_zip",
    "_load_py_file",
    "_parse_entrypoint",
    "_read_zip_manifest_bytes",
    "_restore_sys_modules",
    "_snapshot_and_clear_module_prefix",
    "_unique_mod_name",
    "_validate_manifest_toml",
    "_validate_zip_members",
]
