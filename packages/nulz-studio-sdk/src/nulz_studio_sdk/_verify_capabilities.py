"""Single-source Plugin API v1 capability ownership map and minimum API version table."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING

from nulz_studio_sdk.api import parse_api_version

if TYPE_CHECKING:
    from collections.abc import Mapping

_CAPABILITY_OWNED_KEYS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "transport": ("transport",),
        "protocol": ("protocol",),
        "rom_format": ("rom_format",),
        "rom_definition_source": ("rom_definition_source",),
        "rom_image_resolver": ("rom_image_resolver",),
        "rom_overlay_provider": ("rom_overlay_provider",),
        "rom_builder": ("rom_builder",),
        "checksum": ("checksum",),
        "log_format": ("log_format",),
        "diagnostics": ("diagnostics",),
        "service_action": ("service_action",),
        "preset": ("preset", "dyno_preset"),
        "dyno_preset": ("dyno_preset",),
        "can_decoder": ("can_decoder",),
        "demo_source": ("demo_source",),
        "dynamic_watch": ("dynamic_watch",),
        "logparam_alias": ("logparam_alias",),
        "event_rule": ("event_rule",),
        "axis_binding": ("axis_binding",),
        "mcp_extension": ("mcp_extension",),
        "flash": ("flash", "flasher"),
        "flasher": ("flash", "flasher"),
        "live_tuning": ("live_tuning",),
        "widget": ("widget",),
        "dock": ("dock",),
        "menu": ("menu",),
        "toolbar": ("toolbar",),
        "toolbar_item": ("toolbar_item",),
        "status_pill": ("status_pill",),
        "status_bar_contributor": ("status_bar_contributor",),
        "protocol_info_contributor": ("protocol_info_contributor",),
        "settings_section": ("settings_section",),
    }
)

# Minimum Plugin API v1 minor version introducing each recognized SDK capability.
CAPABILITY_MIN_API_VERSIONS: Mapping[str, str] = MappingProxyType(
    {
        "transport": "1.0",
        "protocol": "1.0",
        "rom_format": "1.0",
        "rom_definition_source": "1.0",
        "rom_image_resolver": "1.5",
        "rom_overlay_provider": "1.5",
        "rom_builder": "1.6",
        "checksum": "1.0",
        "log_format": "1.0",
        "diagnostics": "1.0",
        "service_action": "1.1",
        "preset": "1.0",
        "dyno_preset": "1.0",
        "can_decoder": "1.0",
        "demo_source": "1.0",
        "dynamic_watch": "1.0",
        "logparam_alias": "1.0",
        "event_rule": "1.0",
        "axis_binding": "1.0",
        "mcp_extension": "1.0",
        "flash": "1.0",
        "flasher": "1.0",
        "live_tuning": "1.0",
        "widget": "1.0",
        "dock": "1.0",
        "menu": "1.0",
        "toolbar": "1.0",
        "toolbar_item": "1.0",
        "status_pill": "1.0",
        "status_bar_contributor": "1.0",
        "protocol_info_contributor": "1.0",
        "settings_section": "1.0",
    }
)

_UI_CAPABILITIES: frozenset[str] = frozenset(
    {
        "widget",
        "dock",
        "menu",
        "toolbar",
        "toolbar_item",
        "status_pill",
        "status_bar_contributor",
        "protocol_info_contributor",
        "settings_section",
    }
)


def _build_owned_key_min_api() -> Mapping[str, str]:
    by_key: dict[str, str] = {}
    for cap, owned_keys in _CAPABILITY_OWNED_KEYS.items():
        min_api = CAPABILITY_MIN_API_VERSIONS[cap]
        min_tuple = parse_api_version(min_api)
        for key in owned_keys:
            existing = by_key.get(key)
            if existing is None or min_tuple < parse_api_version(existing):
                by_key[key] = min_api
    return MappingProxyType(by_key)


_OWNED_KEY_MIN_API_VERSIONS: Mapping[str, str] = _build_owned_key_min_api()


def find_capability_api_mismatches(
    api_version: str,
    declared_capabilities: tuple[str, ...],
    owned_capabilities: Mapping[str, tuple[str, ...]],
) -> list[str]:
    """Return error messages for capabilities requiring a newer Plugin API than ``api_version``."""
    try:
        declared_api_tuple = parse_api_version(api_version)
    except ValueError:
        return []
    messages: list[str] = []
    reported: set[str] = set()
    for cap in declared_capabilities:
        norm_cap = cap.strip().lower()
        min_api = CAPABILITY_MIN_API_VERSIONS.get(norm_cap)
        if min_api is not None and declared_api_tuple < parse_api_version(min_api):
            reported.add(norm_cap)
            messages.append(
                f"Declared capability {cap!r} requires Plugin API >= {min_api}, "
                f"but plugin declares api_version {api_version!r}"
            )
    for owned_key, registered in owned_capabilities.items():
        if not registered or owned_key in reported:
            continue
        min_api = _OWNED_KEY_MIN_API_VERSIONS.get(owned_key)
        if min_api is not None and declared_api_tuple < parse_api_version(min_api):
            reported.add(owned_key)
            messages.append(
                f"Registered capability {owned_key!r} requires Plugin API >= {min_api}, "
                f"but plugin declares api_version {api_version!r}"
            )
    return messages


__all__ = [
    "CAPABILITY_MIN_API_VERSIONS",
    "_CAPABILITY_OWNED_KEYS",
    "_UI_CAPABILITIES",
    "find_capability_api_mismatches",
]
