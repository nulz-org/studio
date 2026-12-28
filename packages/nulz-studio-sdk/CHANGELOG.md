# Changelog

All notable changes to `nulz-studio-sdk` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

Target release: `1.1.0` (`PLUGIN_API_VERSION = "1.1"`).

### Added
- Plugin API v1.1 contracts: Service Actions (`ServiceActionSpec`, `ServiceActionProvider`, `ServiceActionRegistry`, `ServiceActionRunner`, preconditions, confirmations, and safety/conflict errors), `DiagnosticTargetSpec` target DTC descriptors, and `[pack.assets]` data-pack manifest/asset contracts (`DataPackManifest`, `DataPackAsset`, `load_data_pack_manifest`, `validate_plugin_data_pack`).
- Multi-address `BitwiseSwitch` control metadata, table/control descriptions, and advisory-tag compare matching support in ROM contracts.

## [1.0.0] - 2026-12-26

### Added
- Standalone toolkit-free `nulz-studio-sdk` package (`PLUGIN_API_VERSION = "1.0"`) extracted from `nulz studio` core with zero dependency on `nulz` internals or Qt toolkits.
- Public plugin contracts, registries, `PluginHost`, ISO-TP / UDS protocol helpers, flashing state machine contracts, ROM/checksum/live-tuning protocols, MCP extension contracts, workspace specs, `nulz-telemetry` re-exports, and `verify_plugin_contract` package auditor.

### Fixed
- Hardened contract import auditing for thread safety, clean temporary scope teardown, strict PEP 440 version parity, and fail-closed oversized zip archive handling.

[Unreleased]: https://github.com/nulz-org/studio/compare/sdk-v1.0.0...HEAD
[1.0.0]: https://github.com/nulz-org/studio/releases/tag/sdk-v1.0.0
