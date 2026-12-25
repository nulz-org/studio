"""Plugin status records and core/UI contexts (re-exported from nulz_studio_sdk)."""

from __future__ import annotations

from nulz_studio_sdk.host_context import (
    CORE_PLUGIN_ID,
    CoreLoadSpec,
    PluginContext,
    PluginRecord,
    PluginState,
    UiPluginContext,
    _ScopedOwnership,
    build_duplicate_record,
    copy_settings_mapping,
    is_plugin_disabled,
    record_key,
)

__all__ = [
    "CORE_PLUGIN_ID",
    "CoreLoadSpec",
    "PluginContext",
    "PluginRecord",
    "PluginState",
    "UiPluginContext",
    "_ScopedOwnership",
    "build_duplicate_record",
    "copy_settings_mapping",
    "is_plugin_disabled",
    "record_key",
]
