# Changelog

All notable changes to `nulz-studio-sdk` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.7.0] - 2027-01-02

### Added
- Structured vehicle/trim metadata and decoded factory configuration contracts in `nulz_studio_sdk.rom_builder` (`RomVehicleMetadata`, `RomFactoryConfigFlag`), defaulted optional `vehicle`, `factory_config`, `target_vehicle`, and `target_factory_config` fields on `RomBuilderInspection`, and helper methods (`RomVehicleMetadata.from_rom_id()`, `with_fallback()`, `RomBuilderInspection.resolved_vehicle()`, `resolved_target_vehicle()`, `factory_config_by_key()`, `target_factory_config_by_key()`) with safe fallback resolution from `resolution.base_definition.rom_id`.
- Added `RomIdMetadataProtocol` extending `RomIdDefProtocol` with structural vehicle/trim and factory-option metadata properties (`ecu_id`, `case_id`, `make`, `model`, `submodel`, `trim`, `family`, `market`, `year`, `engine`, `transmission`, `transmission_gears`, `drivetrain`, `cruise`, `memmodel`, `factory_options`) while preserving the original 5-property `RomIdDefProtocol` contract for full backward compatibility with API 1.0-1.6 plugins.
- Added optional `auto_label` / `supports_auto`, `display_format` (`"decimal"` or `"hex"`, `RomBuilderIntDisplayFormat`), and `advanced` flags on `RomBuilderFeatureOptionSpec` alongside defaulted frozen `effective_feature_options` / `effective_option_value()` on `RomBuilderPlan`, preserving full backward compatibility with API 1.6 plugins.
- Added host-side `stdio` JSON-lines Transport Bridge v1 (`TransportBridgeServer`, `BridgeCapabilities`, `BridgeRpcRequest`/`BridgeRpcReply`, `BridgeStageEvent`/`BridgeProgressEvent`/`BridgeResultEvent`, `BridgeLogRecord`/`BridgeRawStderrLine`, `BridgeSessionResult`, `load_transport_bridge_v1_vectors()`, wire specification in `docs/transport-bridge-v1.md`, packaged JSON contract test vectors, and standalone `nulz-transport-bridge` CLI runner) with strict adapter mode isolation (`raw_can` | `hw_isotp` | `kline`), `IsoTpRequestClient` routing (including `recv_only()`, optional `send_only(..., timeout_s=...)`, and per-request `max_pending`), guaranteed single-reply semantics under `cancel`, monotonic `point_of_no_return` latching, `result.ecu_modified: bool | null`, and automatic host rollback of `bulk_isotp_session()` and programming voltage on child exit or crash.

## [1.6.0] - 2026-12-31

### Added
- Toolkit-free, thread-safe Plugin API 1.6 custom ROM builder contracts in `nulz_studio_sdk.rom_builder` (`RomBuilderProvider`, `RomBuilderRegistry`, `RomBuilderCapabilities`, `RomBuilderFeatureSpec`, `RomBuilderFeatureOptionSpec`, `RomBuilderFeatureOptionChoice`, `ExcludedAddressRange`, `MemoryWindowSpec`, `MemoryAllocationSpan`, `ResourceBudgetSummary`, `RomBuilderDiagnostic`, `RomBuilderFeatureFitHint`, `RomBuilderInspection`, `RomBuilderRequest`, `RomBuilderPlan`, `RomBuilderProgress`, `RomBuilderResult`, and structured `RomBuilderError` / `RomBuilderErrorCode` hierarchy).
- Declarative flasher write-constraint contracts in `nulz_studio_sdk.flashing` (`ProtectedWriteWindow`, `FlashWriteConstraints`), defaulted `requires_full_write` / `full_write_reason` / `write_constraints` fields on `FlashPreflightReport`, opt-in `bind_supersession_in_token` on `FlashPolicy`, and documented optional duck-typed `FlashProvider.evaluate_write_constraints(...)` hook.
- `PluginHost.rom_builders`, `PluginContext.register_rom_builder()` with scoped `_ScopedOwnership` LIFO rollback, and `verify_plugin_contract()` coverage for the `"rom_builder"` capability, registry leak tracking, and single-source `CAPABILITY_MIN_API_VERSIONS` enforcement (`capability_api_version_mismatch`).

## [1.5.1] - 2026-12-31

### Changed
- Made `ToolRegistry` thread-safe using copy-on-write snapshots with `owner_id` tracking, `BUILTIN_TOOL_OWNER` protection (`protect_names()` / `protected_names()`), `owner_of()` / `list_owners()`, and atomic per-owner `unregister()` / `unregister_owner()` / `replace_owner_tools()` / `replace_owners_tools()`.
- Guarded `EventRuleRegistry` and `McpExtensionRegistry` with `threading.RLock()` for safe live plugin reload alongside background readers.
- Added optional `resolver_id` and `overlay_provider_id` provenance fields to `RomImageResolution` so host safety checks can track plugin ownership of open ROM resolutions.

## [1.5.0] - 2026-12-30

### Added
- Dynamic ROM image resolution and additive definition overlay contracts (`RomFeatureInfo`, `OverlayTableSpec`, `RomDefinitionOverlay`, `RomImageResolution`, `RomMatchKind`, `VALID_ROM_MATCH_KINDS`, `RomLiveTuningMeta`, `RomImageResolver`, `RomImageResolverRegistry`, `RomDefinitionOverlayProvider`, `RomDefinitionOverlayRegistry`).
- `PluginContext.register_rom_image_resolver()` and `PluginContext.register_rom_overlay_provider()` with scoped ownership rollback, `PluginHost.rom_image_resolvers` / `PluginHost.rom_overlay_providers`, and contract verification coverage for `rom_image_resolver` and `rom_overlay_provider` capabilities.
- `TableDefProtocol.feature_id` / `compare_base_table_id` and `RomDefinitionProtocol.detected_features` / `match_kind` / `code_layout_id` / `checksum_layout_id` structural properties.

### Changed
- Raised `_MAX_ZIP_MEMBERS` in `host_loader.py` from `512` to `4096` so sharded plugin data packs can distribute per-layout definition and overlay shards without monolithic bundling.
- Gated `LiveTuningRegistry.for_rom()` strictly on `rom_def.live_tuning is not None`.

## [1.4.0] - 2026-12-29

### Added
- `is_tx: bool = False` direction flag on `FrameRecord` to distinguish host-transmitted CAN frames from received frames in `.trc` recordings and replay timelines.

## [1.3.1] - 2026-12-29

### Changed
- Cached priority-sorted provider ordering in `CanFrameDecoderRegistry` on `register()` / `unregister()` to avoid per-frame sorting in `decode_frame()`.

### Fixed
- Made `CanFrameDecoderRegistry.register()` and `unregister()` atomic so an invalid `priority` does not leave partial or poisoned entries in the registry.

## [1.3.0] - 2026-12-29

### Added
- Scoped `UiPluginContext` GUI-thread bus and audio hooks (`controller`, `register_can_rx_listener(..., live_only=True)`, `register_bus_lifecycle_listener()`, `play_audio_cue()`) with automatic `_ScopedOwnership` rollback on unload.

## [1.2.0] - 2026-12-28

### Added
- Plugin API v1.2 live protocol polling contracts on `ProtocolSession` and `ProtocolProvider`: `default_poll_keys()`, `request_stop()` / `clear_stop()`, `probe_capabilities()`, `supported_reset_modes()` / `perform_ecu_reset()`, `read_learning_table_values()`, `set_dynamic_watch_provider()`, `ProtocolSample.values: dict[str, Any]`, and `DiagnosticTargetSpec.supports_live_polling`.
- Dynamic Watch integration contracts (`StudioDynamicWatchProvider`, `CanWatchConnection`, `DynamicWatchProfileOption`, `DynamicWatchTransportMode`, `canonical_watch_key`, and `PluginContext.register_dynamic_watch()`).

## [1.1.0] - 2026-12-27

### Added
- Plugin API v1.1 contracts: Service Actions (`ServiceActionSpec`, `ServiceActionProvider`, `ServiceActionRegistry`, `ServiceActionRunner`), `DiagnosticTargetSpec` target DTC descriptors, and `[pack.assets]` data-pack manifest/asset contracts.
- Multi-address `BitwiseSwitch` control metadata, table/control descriptions, and advisory-tag compare matching support in ROM contracts.

## [1.0.0] - 2026-12-26

### Added
- Standalone toolkit-free `nulz-studio-sdk` package (`PLUGIN_API_VERSION = "1.0"`) with plugin contracts, registries, `PluginHost`, ISO-TP / UDS helpers, flashing/ROM/MCP/workspace specs, `nulz-telemetry` re-exports, and `verify_plugin_contract`.

### Fixed
- Hardened contract import auditing for thread safety, clean scope teardown, strict PEP 440 version parity, and fail-closed oversized zip archive handling.

[1.7.0]: https://github.com/nulz-org/studio/compare/sdk-v1.6.0...sdk-v1.7.0
[1.6.0]: https://github.com/nulz-org/studio/compare/sdk-v1.5.1...sdk-v1.6.0
[1.5.1]: https://github.com/nulz-org/studio/compare/sdk-v1.5.0...sdk-v1.5.1
[1.5.0]: https://github.com/nulz-org/studio/compare/sdk-v1.4.0...sdk-v1.5.0
[1.4.0]: https://github.com/nulz-org/studio/compare/sdk-v1.3.1...sdk-v1.4.0
[1.3.1]: https://github.com/nulz-org/studio/compare/sdk-v1.3.0...sdk-v1.3.1
[1.3.0]: https://github.com/nulz-org/studio/compare/sdk-v1.2.0...sdk-v1.3.0
[1.2.0]: https://github.com/nulz-org/studio/compare/sdk-v1.1.0...sdk-v1.2.0
[1.1.0]: https://github.com/nulz-org/studio/compare/sdk-v1.0.0...sdk-v1.1.0
[1.0.0]: https://github.com/nulz-org/studio/releases/tag/sdk-v1.0.0
