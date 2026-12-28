# Changelog

All notable changes to `nulz-studio-sdk` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-12-27

### Added
- Plugin API v1.1 contracts: Service Actions (`ServiceActionSpec`, `ServiceActionProvider`, `ServiceActionRegistry`, `ServiceActionRunner`), `DiagnosticTargetSpec` target DTC descriptors, and `[pack.assets]` data-pack manifest/asset contracts.
- Multi-address `BitwiseSwitch` control metadata, table/control descriptions, and advisory-tag compare matching support in ROM contracts.

## [1.0.0] - 2026-12-26

### Added
- Standalone toolkit-free `nulz-studio-sdk` package (`PLUGIN_API_VERSION = "1.0"`) with plugin contracts, registries, `PluginHost`, ISO-TP / UDS helpers, flashing/ROM/MCP/workspace specs, `nulz-telemetry` re-exports, and `verify_plugin_contract`.

### Fixed
- Hardened contract import auditing for thread safety, clean scope teardown, strict PEP 440 version parity, and fail-closed oversized zip archive handling.

[1.1.0]: https://github.com/nulz-org/studio/compare/sdk-v1.0.0...HEAD
[1.0.0]: https://github.com/nulz-org/studio/releases/tag/sdk-v1.0.0
