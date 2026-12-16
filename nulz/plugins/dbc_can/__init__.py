"""Optional DBC CAN signal decoding plugin package."""

from __future__ import annotations

from tools.can_dashboard.plugins.dbc_can.parser import (
    DBC_EXTENDED_ID_FLAG,
    ByteOrder,
    DbcDatabase,
    DbcMessage,
    DbcSignal,
    extract_dbc_signal_raw,
    load_dbc_file,
    parse_dbc_text,
)
from tools.can_dashboard.plugins.dbc_can.plugin import (
    DBC_CAN_PLUGIN_ID,
    DBC_CAN_PLUGIN_VERSION,
    DbcCanPlugin,
    create_plugin,
)
from tools.can_dashboard.plugins.dbc_can.protocol import (
    DBC_CAN_PROTOCOL_ID,
    DbcCanProtocol,
    DbcCanSession,
)

__all__ = [
    "DBC_CAN_PLUGIN_ID",
    "DBC_CAN_PLUGIN_VERSION",
    "DBC_CAN_PROTOCOL_ID",
    "DBC_EXTENDED_ID_FLAG",
    "ByteOrder",
    "DbcCanPlugin",
    "DbcCanProtocol",
    "DbcCanSession",
    "DbcDatabase",
    "DbcMessage",
    "DbcSignal",
    "create_plugin",
    "extract_dbc_signal_raw",
    "load_dbc_file",
    "parse_dbc_text",
]
