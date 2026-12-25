"""Safe plugin loading helpers (re-exported from nulz_studio_sdk)."""

from __future__ import annotations

from nulz_studio_sdk.host_loader import (
    _MAX_MANIFEST_BYTES,
    _MAX_ZIP_MEMBERS,
    _MAX_ZIP_TOTAL_BYTES,
    _assert_no_symlinks_in_dir,
    _clear_module_prefix,
    _clear_zip_import_cache,
    _load_entrypoint_from_dir,
    _load_entrypoint_from_zip,
    _load_pkg_init_module,
    _load_py_file,
    _materialize_plugin,
    _parse_entrypoint,
    _purge_plugin_import_caches,
    _read_zip_manifest_bytes,
    _restore_sys_modules,
    _snapshot_and_clear_module_prefix,
    _unique_mod_name,
    _validate_manifest_toml,
    _validate_zip_members,
)

__all__ = [
    "_MAX_MANIFEST_BYTES",
    "_MAX_ZIP_MEMBERS",
    "_MAX_ZIP_TOTAL_BYTES",
    "_assert_no_symlinks_in_dir",
    "_clear_module_prefix",
    "_clear_zip_import_cache",
    "_load_entrypoint_from_dir",
    "_load_entrypoint_from_zip",
    "_load_pkg_init_module",
    "_load_py_file",
    "_materialize_plugin",
    "_parse_entrypoint",
    "_purge_plugin_import_caches",
    "_read_zip_manifest_bytes",
    "_restore_sys_modules",
    "_snapshot_and_clear_module_prefix",
    "_unique_mod_name",
    "_validate_manifest_toml",
    "_validate_zip_members",
]
