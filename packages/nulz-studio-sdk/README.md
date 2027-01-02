# nulz-studio-sdk

Standalone, toolkit-free Plugin API v1 SDK for building, type-checking, and verifying external **nulz studio** plugins without installing `nulz studio` or PySide6 (backwards-compatible across Plugin API v1.x releases; see `PLUGIN_API_VERSION` and `CHANGELOG.md` for minor additions).

## Installation

Add `nulz-studio-sdk` as a development dependency in your plugin repository:

```bash
uv add --dev nulz-studio-sdk
```

Or with pip:

```bash
pip install nulz-studio-sdk
```

## Quick Start

```python
from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    PluginContext,
    PluginManifest,
    verify_plugin_contract,
)


class MyPlugin:
    manifest = PluginManifest(
        plugin_id="acme.my_ecu",
        name="Acme ECU Support",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
    )

    def register_core(self, ctx: PluginContext) -> None: ...


report = verify_plugin_contract(MyPlugin())
assert report.passed, report.issues
```

## What Is Included

- **Plugin API v1 contracts & registries**: `PluginManifest`, `PluginContext`, `UiPluginContext`, `PluginHost`, `WorkbenchPlugin`, and all core/UI extension registries (including `ServiceActionProvider`, `ServiceActionRunner`, target-scoped `DiagnosticsExtensionProvider.dtc_descriptions_for_target()`, `[pack.assets]` via `DataPackManifest` / `ctx.data_pack()`, live `ProtocolSession` polling hooks, `StudioDynamicWatchProvider`, and scoped `UiPluginContext` GUI-thread CAN RX / bus lifecycle / audio cue hooks).
- **Transport, ISO-TP, UDS, and Transport Bridge v1**: `TransportProvider`, `TransportConnection`, `IsoTpChannel`, `IsoTpRequestClient`, `IsoTpError`, `IsoTpTimeoutError`, `UdsSession`, `UdsProtocol`, `UdsDidSpec`, `TransportBridgeServer`, wire protocol v1 spec (`docs/transport-bridge-v1.md`), shared JSON contract test vectors (`load_transport_bridge_v1_vectors()`), and standalone `nulz-transport-bridge` CLI runner.
- **Flashing, ROM & Live Tuning contracts**: `FlashProvider`, `FlashCapabilities`, `FlashWriteConstraints`, `ProtectedWriteWindow`, `FlashResult`, `ChecksumProvider`, `ChecksumReport`, `RomSupersession`, `RomImageResolver`, `RomDefinitionOverlayProvider`, `RomBuilderProvider`, `RomBuilderRegistry`, `LiveTuningManagerProtocol`, `LiveTuningStatus`, `Transaction`, `RomSession`, `TableDef`.
- **Workspace & MCP extension contracts**: `Workspace`, `TabSpec`, `WidgetSpec`, `SessionPreset`, `McpExtensionProvider`, `McpProtocolHandler`, `ToolRegistry`, `ToolSpec`, `McpToolError`, `ValidationError`.
- **Declarative telemetry re-exports**: all public contracts from `nulz-telemetry`.
- **Contract verification**: `verify_plugin_contract()`, `inspect_plugin_package()`, `install_plugin_package()`, `uninstall_plugin_package()`.

## Requirements

- Python >= 3.11
- `nulz-telemetry>=0.1.2,<1`
- Zero GUI toolkit dependencies (strictly PySide6-free).
