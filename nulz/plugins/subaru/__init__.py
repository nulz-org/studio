"""Built-in opt-in Subaru plugin (SSM2 protocol, Denso checksums, DTCs, dyno presets)."""

from __future__ import annotations

from nulz.plugins.subaru.plugin import (
    SUBARU_DTC_DESCRIPTIONS,
    SUBARU_PLUGIN_ID,
    SUBARU_PLUGIN_VERSION,
    SUBARU_WRX_5MT_DYNO_PRESET,
    SubaruDiagnosticsProvider,
    SubaruPlugin,
    create_plugin,
)

__all__ = [
    "SUBARU_DTC_DESCRIPTIONS",
    "SUBARU_PLUGIN_ID",
    "SUBARU_PLUGIN_VERSION",
    "SUBARU_WRX_5MT_DYNO_PRESET",
    "SubaruDiagnosticsProvider",
    "SubaruPlugin",
    "create_plugin",
]
