"""Official Nissan/Infiniti VQ HR workbench plugin package."""

from __future__ import annotations

from tools.can_dashboard.plugins.vq_hr.data_pack import (
    VQ_DATA_PACK_SCHEMA_VERSION,
    VqDataPack,
    discover_default_data_pack,
    load_data_pack,
)
from tools.can_dashboard.plugins.vq_hr.plugin import (
    KNOCK_RETARD_THRESHOLD_DEG,
    VQ_HR_PLUGIN_ID,
    VQ_HR_PLUGIN_VERSION,
    VQ_QH0_AXIS_RULES,
    VqEventRuleProvider,
    VqHrPlugin,
    VqMcpExtensionProvider,
    VqPresetProvider,
    create_live_feed_publisher,
    create_plugin,
)
from tools.can_dashboard.plugins.vq_hr.protocol import (
    VQ_CONTROL_OFFSET,
    VQ_DEFAULT_CAN_ID,
    VQ_DYNAMIC_WATCH_OFFSET,
    VQ_STOCK_CAN_IDS,
    VQ_TELEMETRY_V3_PROTOCOL_ID,
    VqTelemetryV3Protocol,
    VqTelemetryV3Session,
)

__all__ = [
    "KNOCK_RETARD_THRESHOLD_DEG",
    "VQ_CONTROL_OFFSET",
    "VQ_DATA_PACK_SCHEMA_VERSION",
    "VQ_DEFAULT_CAN_ID",
    "VQ_DYNAMIC_WATCH_OFFSET",
    "VQ_HR_PLUGIN_ID",
    "VQ_HR_PLUGIN_VERSION",
    "VQ_QH0_AXIS_RULES",
    "VQ_STOCK_CAN_IDS",
    "VQ_TELEMETRY_V3_PROTOCOL_ID",
    "VqDataPack",
    "VqEventRuleProvider",
    "VqHrPlugin",
    "VqMcpExtensionProvider",
    "VqPresetProvider",
    "VqTelemetryV3Protocol",
    "VqTelemetryV3Session",
    "create_live_feed_publisher",
    "create_plugin",
    "discover_default_data_pack",
    "load_data_pack",
]
