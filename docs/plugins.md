# nulz Plugin Ecosystem & Developer Guide

`nulz` is built around a versioned **Plugin API v1** (see `packages/nulz-studio-sdk/CHANGELOG.md` for minor additions). Core workbench capabilities remain completely vendor-neutral while ECU protocols, CAN frame decoders, checksums, flashers, DTC catalogs, dyno presets, and custom UI views ship as isolated plugins.

---

## 1. Plugin Tiers in nulz

| Tier | Description | Default State |
| --- | --- | --- |
| **Core Workbench (`core.workbench`)** | Generic transports (native `sm2`, native `gs_usb`, `python-can`, J2534, Serial K-Line, External Sensors), open protocols (OBD-II, UDS, DBC), log formats (MLVLG v2, PEAK TRC, Candump, CSV), ROM loaders (RomRaider XML, `nulz` JSON), and generic UDS flasher. | Always enabled |
| **Built-in Opt-in Plugins** | Platform modules bundled inside `nulz` with `default_enabled = false` (for example, `subaru`, providing SSM2 CAN/K-Line protocol, 16-bit/32-bit Denso checksums, Subaru DTC descriptions, and WRX road dyno preset). | Disabled until enabled by operator |
| **External Catalog & Community Plugins** | Independent plugins distributed as `.zip` packages, local directories, or Python entry points (`nulz.plugins`). Official and community ECU platform packs hosted on GitHub Releases can be discovered, installed, verified, and updated in one click from the built-in **Plugin Catalog**. | Installed on demand |

Manage installed, built-in, and catalog plugins via **Tools -> Plugins...** or CLI flags (`--plugin-dir <path>`, `--enable-plugin <id>`, `--disable-plugin <id>`).

---

## 2. Plugin API v1 Compatibility & `nulz-studio-sdk`

### API Compatibility Rules

- Every plugin declares `api_version` in `PluginManifest` and `plugin.toml` using strict `major.minor` format; the host exposes its current version as `PLUGIN_API_VERSION` and remains backwards-compatible with all lower minor versions of the same major line.
- In `plugin-catalog.json` (under `schema_version = "1.0"`), each catalog entry may declare optional `release_api_versions: [{"min_version": "<semver>", "api_version": "<major.minor>"}]` rules so hosts supporting per-release rules (`resolve_plugin_releases()` and `refresh_catalog_from_github_releases()`, Plugin API `>= 1.3`) select the newest host-compatible release per host API version. Raising an entry's top-level `api_version` above a frozen host's `PLUGIN_API_VERSION` (for example `"1.3"` against `v1.0.0-rc.22` API `1.1` or `v1.0.0-rc.23` API `1.2`) causes older hosts to mark that entry `incompatible` fail-closed instead of downloading an incompatible archive.
- Compatibility rule (`is_api_compatible(required, host)`):
  - `required.major == host.major`
  - `required.minor <= host.minor`
- Plugins carry their own independent SemVer `version` unrelated to the `nulz` core version.
- Incompatible or faulty plugins are isolated by `PluginHost` into `state = "incompatible"` or `state = "failed"` and never crash workbench startup.

### Standalone SDK Package (`nulz-studio-sdk` / `nulz_studio_sdk`)

External plugins install the standalone MIT-licensed SDK package as a dev/test dependency:

```bash
uv add --dev nulz-studio-sdk
```

Import all public contracts, registries, specs, ISO-TP / UDS base classes, MCP tool contracts, workspace specs, ROM protocols, and contract verification helpers from `nulz_studio_sdk` (and declarative telemetry codecs from `nulz_telemetry`). External plugins must never import `nulz` core internals directly; `verify_plugin_contract()` rejects any `nulz.*` core import as a contract error.

Key guarantees of `PluginHost`:
- **Toolkit-free core registration**: `register_core(ctx)` runs in both headless CLI/test and desktop GUI sessions; plugins must never import `PySide6` at module top level or inside `register_core()`.
- **Optional UI registration**: `register_ui(ctx)` runs only when a Qt desktop window is active; UI imports belong inside `register_ui()` or lazy UI helper modules.
- **Atomic rollback**: Every core and UI registration is tracked in `_ScopedOwnership`. If `register_core()` or `register_ui()` fails partway through, or when a plugin is unloaded/upgraded, all partial registrations and `ctx.add_cleanup()` callbacks are undone automatically in reverse order.

---

## 3. Package Layout & `plugin.toml` Schema

Distribute an external plugin as a **directory** or a **`.zip` archive** containing a top-level `plugin.toml`:

```
my-ecu-plugin/
  plugin.toml
  my_ecu_plugin/
    __init__.py
    protocol.py
    flasher.py
    ui.py
```

### `plugin.toml` Specification

```toml
[plugin]
id = "acme.my_ecu"                     # required; lowercase [a-z0-9][a-z0-9._-]{0,63}
name = "Acme ECU Support"              # required; human-readable display name
version = "1.0.0"                      # required; independent plugin SemVer
api_version = "1.0"                    # recommended; defaults to "1.0" (major.minor)
entrypoint = "my_ecu_plugin:create_plugin"  # required; module[:callable_or_attr]
description = "Protocol, checksums, and flasher for Acme ECUs."
author = "Acme Motorsport"
homepage = "https://github.com/acme/nulz-acme-ecu"
default_enabled = true                 # optional; set false for opt-in plugins
requires_restart_on_toggle = false     # optional; prompt restart if UI/deep state requires it
tags = ["acme", "can", "flasher"]
capabilities = [
    "protocol",
    "can_decoder",
    "checksum",
    "diagnostics",
    "flash",
    "preset",
    "status_pill",
]
```

### Package Security Rules

Before any code is imported, `inspect_plugin_package()` and `PluginHost` enforce:
- `plugin.toml` sits at package root and is <= 256 KiB with valid `[plugin]` syntax and entrypoint format.
- Zero symlinks in `.zip` archives or plugin directories.
- No absolute paths, NUL bytes, or `..` traversal segments.
- Zip limits: <= 4096 entries and <= 32 MiB total uncompressed size.
- `[plugin].id` must match `PluginManifest.plugin_id` returned by `entrypoint`.

### Python Entry Points

Installed Python packages can also expose plugins automatically via `pyproject.toml`:

```toml
[project.entry-points."nulz.plugins"]
"acme.my_ecu" = "my_ecu_plugin:create_plugin"
```

---

## 4. Extension Registries Reference

### 4.1 Core Registries (`PluginContext`, Toolkit-Free)

| Method | Capability | Purpose |
| --- | --- | --- |
| `ctx.register_transport(provider)` | `transport` | Register a CAN, J2534, K-Line, or external sensor `TransportProvider`. |
| `ctx.register_protocol(provider)` | `protocol` | Register a live polling, DTC, ECU ID, or diagnostic `ProtocolProvider`. |
| `ctx.register_can_decoder(provider)` | `can_decoder` | Register a `CanFrameDecoderProvider` to decode custom broadcast CAN frames in live and `.trc`/`candump` replay sessions. |
| `ctx.register_demo_source(provider)` | `demo_source` | Register a `DemoSourceProvider` for RX-only synthetic CAN frame or snapshot demo telemetry. |
| `ctx.register_rom_format(provider)` | `rom_format` | Register a `RomFormatProvider` for custom ROM definition formats. |
| `ctx.register_rom_definition_source(path)` | `rom_definition_source` | Register a bundled ROM definition pack (`.json`, `.xml`, `.zip`, or split directory). |
| `ctx.register_rom_image_resolver(resolver)` | `rom_image_resolver` | Register a `RomImageResolver` for fingerprint/layout ROM image classification and overlays. |
| `ctx.register_rom_overlay_provider(provider)` | `rom_overlay_provider` | Register a `RomDefinitionOverlayProvider` contributing image-detected feature overlays and patch tables. |
| `ctx.register_rom_builder(provider)` | `rom_builder` | Register a toolkit-free, thread-safe `RomBuilderProvider` for in-app custom ROM inspection, planning, and building. |
| `ctx.register_checksum(provider)` | `checksum` | Register a `ChecksumProvider` for ROM checksum verification and recalculation. |
| `ctx.register_log_format(provider)` | `log_format` | Register a `LogFormatProvider` for custom log readers/writers. |
| `ctx.register_diagnostics(provider)` | `diagnostics` | Register a `DiagnosticsExtensionProvider` contributing DTC tables and routines. |
| `ctx.register_service_action(provider)` | `service_action` | Register a `ServiceActionProvider` for exclusive Active Tests, Work Support, and Routine Control procedures. |
| `ctx.register_dynamic_watch(provider)` | `dynamic_watch` | Register a `StudioDynamicWatchProvider` for live CAN or protocol-backed RAM watch channels. |
| `ctx.data_pack()` | *(data pack)* | Load the validated plugin `data/pack.toml` manifest with `[pack.assets]` support across directory and `.zip` packages (Plugin API >= 1.1). |
| `ctx.register_preset(provider)` | `preset` | Register a `PresetProvider` contributing starter workspaces, virtuals, channel descriptions, and aliases. |
| `ctx.register_dyno_preset(preset_id, profile)` | `dyno_preset` | Register a `VehicleDynoProfile` for Road Dyno calculations. |
| `ctx.register_logparam_aliases(mapping)` | `logparam_alias` | Map external logger parameter IDs (for example, RomRaider logparams) to canonical channel keys. |
| `ctx.register_event_rule(provider)` | `event_rule` | Register an `EventRuleProvider` for automatic timeline event detection. |
| `ctx.register_axis_binding(rule)` | `axis_binding` | Register a declarative `AxisBindingRule` (with safe arithmetic scale expression) for the ROM live telemetry cell tracker. |
| `ctx.register_mcp_extension(provider)` | `mcp_extension` | Register a read-only companion MCP server descriptor and domain prompt fragment. |
| `ctx.register_flash(provider)` | `flash` / `flasher` | Register a fail-closed `FlashProvider` plugged into `FlashStateMachine`. |
| `ctx.register_live_tuning(provider)` | `live_tuning` | Register a `LiveTuningProvider` for live RAM calibration adjustments. |
| `ctx.register_widget(spec)` | `widget` | Register declarative widget metadata (bind Qt widget factory in `register_ui`). |
| `ctx.register_dock(spec)` | `dock` | Register declarative dock metadata (bind Qt dock factory in `register_ui`). |
| `ctx.register_menu(contribution)` | `menu` | Register declarative menu structure. |
| `ctx.get_plugin_settings()` / `ctx.set_plugin_settings(data)` | *(settings)* | Read and persist JSON-serializable per-plugin preferences scoped by `plugin_id` (forbidden bus/TX keys are never stored here). |

### 4.2 UI Registries (`UiPluginContext`, Optional Desktop Qt)

| Method | Capability | Purpose |
| --- | --- | --- |
| `ctx.register_widget(spec)` | `widget` | Custom telemetry or calibration canvas widget card. |
| `ctx.register_dock(spec)` | `dock` | Custom dockable side panel (`left`, `right`, or `bottom`). |
| `ctx.register_menu(contribution)` | `menu` | Top-level menu, submenu, or inline core menu items (including `help`) with Qt action handlers. |
| `ctx.register_toolbar_item(spec)` | `toolbar_item` | Compact action widget on the top bar or tab bar. |
| `ctx.register_toolbar(toolbar_id, title, factory)` | `toolbar` | Dedicated movable plugin toolbar managed by the workbench shell (auto-removed on unload). |
| `ctx.register_status_pill(spec)` | `status_pill` | Compact live status indicator pill (auto-mounted inside matching plugin toolbar when `pill_id` starts with `<toolbar_id>.`). |
| `ctx.register_status_bar_contributor(id, fn)` | `status_bar_contributor` | Dynamic status bar segment contributor. |
| `ctx.register_protocol_info_contributor(id, fn)` | `protocol_info_contributor` | Custom metadata rows in the Protocol Info dialog. |
| `ctx.register_settings_section(spec)` | `settings_section` | Custom tab/section inside the Settings dialog (`validate` + `on_apply`). |
| `ctx.register_chrome_sync_listener(fn)` | *(listener)* | Scoped window chrome refresh listener. |
| `ctx.register_theme_listener(fn)` | *(listener)* | Scoped theme-change listener. |
| `ctx.register_menu_state_listener(fn)` | *(listener)* | Scoped menu enable/check state listener. |
| `ctx.register_shutdown_listener(fn)` | *(listener)* | Scoped window-shutdown listener invoked before teardown. |
| `ctx.register_can_rx_listener(arb_id, fn, *, live_only=True)` | *(listener)* | Scoped GUI-thread CAN RX frame listener auto-unsubscribed on unload and detached before window shutdown (`live_only=True` excludes synthetic Demo and Replay frames). |
| `ctx.register_bus_lifecycle_listener(fn)` | *(listener)* | Scoped GUI-thread bus lifecycle listener (`disconnected`, `ecu_reset`, etc.) marshaled onto the Qt main thread, auto-unsubscribed on unload, and detached before window shutdown. |
| `ctx.play_audio_cue(cue_id)` | *(audio)* | Play a standard workbench audio cue (for example `stream_start` / `stream_stop`). |
| `ctx.add_cleanup(callback)` | *(internal)* | Idempotent teardown callback run on unload or partial-failure rollback. |

---

## 5. Extending ECU Flashing (`FlashCapabilities`) & CAN Decoding

### Declarative `FlashCapabilities`

Plugins implement `FlashProvider` and declare exact hardware capabilities on `FlashCapabilities`:

- Standard controls: `supports_read`, `supports_verify`, `supports_write`, `supports_block_write`, `supports_recovery`, `write_hardware_qualified`, `read_only_default`, `supported_transports`, `expected_rom_sizes`, `block_size`, `erase_blocks`, `protected_prefix_bytes`, `self_verifying_write`.
- Extended capabilities: declarative EEPROM read/write support, ECU reset/reboot actions, and explicit protected memory address ranges enforced by `FlashStateMachine` before any erase or write command reaches the bus.
- Declarative write constraints (Plugin API 1.6+): plugins may implement the optional duck-typed `FlashProvider.evaluate_write_constraints(image, *, reference_image=None, resolution=None, rom_definition=None) -> FlashWriteConstraints | None` hook returning `FlashWriteConstraints` (`requires_full_write`, `full_write_reason`, `cal_only_blocked_windows: tuple[ProtectedWriteWindow, ...]`, `flash_command_hint`), surfaced on `FlashPreflightReport` and enforced fail-closed before erase/write.

### Custom CAN Frame Decoders (`CanFrameDecoderProvider`)

When an ECU or aftermarket controller broadcasts custom binary telemetry over CAN without a `.dbc` file, plugins implement `CanFrameDecoderProvider` and register it via `ctx.register_can_decoder(provider)`. Core live sources and `.trc` / `candump` replay sources automatically dispatch matching CAN IDs through registered decoders into canonical channels.

---

## 6. Validating a Plugin (`verify_plugin_contract`)

Every plugin can be validated programmatically or in CI against Plugin API v1 without installing `nulz studio` using `verify_plugin_contract()` from `nulz_studio_sdk`:

```python
from pathlib import Path
from nulz_studio_sdk import verify_plugin_contract

report = verify_plugin_contract(Path("dist/acme-my-ecu-1.0.0.zip"))
assert report.passed, [issue.message for issue in report.errors]
```

`verify_plugin_contract()` is an SDK and CI validation tool for plugin authors (it is not exposed as a manual desktop UI button and is not executed inside desktop install workers). It verifies:
1. Package security rules (`plugin.toml`, no symlinks, no path traversal, bounded size).
2. Import boundaries: zero forbidden `nulz.*` core imports across all `.py` files, and zero top-level or core-load Qt (`PySide6`, `PySide6QtAds`, `shiboken6`, `nulz.qt_ui`) imports.
3. Manifest validity and API compatibility against `PLUGIN_API_VERSION`.
4. Clean isolated `register_core()` load in a sandboxed `PluginHost`.
5. Declared capabilities match actual registered providers and meet minimum API versions (`CAPABILITY_MIN_API_VERSIONS`: `service_action >= 1.1`, `rom_image_resolver` / `rom_overlay_provider >= 1.5`, `rom_builder >= 1.6`).
6. Clean atomic unload and rollback leaving zero leaked registry entries or `sys.modules` leftovers.

A minimal working starter plugin is included in `nulz/plugins/starter_template/`.

---

## 7. Plugin Catalog & Unified Auto-Update Protocol

`nulz` ships with a declarative built-in plugin catalog (`nulz/plugins/plugin-catalog.json`) that is also published as a GitHub Release asset on `nulz-org/studio` releases and cached locally on disk for offline fallback. Both application updates and installed external plugin updates are coordinated through a single **Software Updates** workflow (`Help / App -> Check for Updates...`) and shared GitHub Releases transport.

### How Catalog Discovery & Updates Work

1. **Catalog Entry & Remote Refresh**: Each entry declares `plugin_id`, display `name`, `description`, `author`, `github_repo` (`owner/repo`), `asset_prefix` / `asset_suffix`, `api_version`, `tags`, and optional `homepage`, `capabilities`, and `release_api_versions`. Startup and dialog open stay fast and local-only (version-gated disk cache or bundled catalog), while background refresh resolves the channel-appropriate `nulz-org/studio` release via `api.github.com` (`If-None-Match` / HTTP `304`), records the source release version in the disk cache, and applies remote catalog entries only when the release version is `>=` the running application version.
2. **Release Resolution & Provenance Pinning**: Queries GitHub Releases over HTTPS (`api.github.com` only, TLS >= 1.2) using per-window ETag caching and selects the newest compatible release (detecting both SemVer bumps and rolling rebuilds via composite `(plugin_id, version, release_tag, sha256)` identity and GitHub API `asset.digest`). For already-installed plugins, provenance pins to the installed `.install-meta.json` `github_repo`.
3. **Fail-Closed Verification**:
   - Downloads both the plugin `.zip` asset and the release's `SHA256SUMS.txt` over allowlisted hosts (`github.com`, `objects.githubusercontent.com`, `release-assets.githubusercontent.com`, `github-releases.githubusercontent.com`) with bounded sizes, `Content-Length` checks, and cancellation support.
   - Verifies exact SHA-256 match (cross-checked against GitHub `asset.digest` when present) and re-verifies before unpacking to eliminate TOCTOU races.
   - Runs static `inspect_plugin_package()` on the archive before touching the user's plugin directory.
4. **Safety Gate & Two-Phase Transactional Swap**:
   - Blocks live plugin apply while ECU flashing, telemetry recording, live bus session, armed live tuning, an active Service Functions procedure, an active Custom ROM Builder session, or a Settings dialog with active plugin sections is open (`InstallSafetyState`).
   - Phase A downloads, verifies, and stages the archive into `<staging_root>/plugins/<plugin_id>/<safe_tag>/` on a background thread.
   - Phase B swaps the verified package on the GUI thread, writes `.install-meta.json` provenance, reloads core and UI, and commits only when `state == "loaded"` with no `ui_error`; otherwise it rolls back atomically to the previous version. Startup also recovers orphaned `.plugin_backup_*` directories after interrupted swaps.
   - Users can inspect combined changelogs, open release pages, skip specific plugin releases (including rolling builds), or apply updates from either **Software Updates** or **Tools -> Plugins...**.

### End-to-End Walkthrough: Publishing an External ECU Platform Plugin

1. **Scaffold the plugin**: Copy `nulz/plugins/starter_template/`, set your unique `plugin_id`, `version = "1.0.0"`, `api_version = "1.0"`, and implement `register_core(ctx)` (and optional `register_ui(ctx)`).
2. **Validate in CI**: Run `verify_plugin_contract()` on your built `.zip` archive in your plugin repository's test suite, plus unit tests covering protocol decoding, checksums, and simulator-backed flashing.
3. **Package & Generate `SHA256SUMS.txt`**:
   ```bash
   zip -r my-ecu-plugin-v1.0.0.zip plugin.toml my_ecu_plugin/
   shasum -a 256 my-ecu-plugin-v1.0.0.zip > SHA256SUMS.txt
   ```
4. **Publish a SemVer GitHub Release**: Tag `v1.0.0` in your plugin repository and upload both `my-ecu-plugin-v1.0.0.zip` and `SHA256SUMS.txt`.
5. **Install in `nulz`**: Users either install your `.zip` directly via **Plugins -> Install from File...** or, once listed in `nulz/plugins/plugin-catalog.json`, install and auto-update in one click directly from the Plugins Catalog tab.
