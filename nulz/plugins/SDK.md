# nulz Plugin SDK (Plugin API v1)

This document defines **Plugin API v1** (`PLUGIN_API_VERSION`, `major.minor`
backwards-compatible across v1.x releases) for extending the `nulz` universal
ECU workbench without modifying core modules. See
`packages/nulz-studio-sdk/CHANGELOG.md` for minor-version additions.

Plugin authors should install **`nulz-studio-sdk`** (`uv add --dev nulz-studio-sdk`)
and import all public contracts, specs, and verification helpers from the
standalone toolkit-free package **`nulz_studio_sdk`**.

## 1. Compatibility & Versioning

- Every plugin declares `api_version` in `PluginManifest` and `plugin.toml`
  using strict `major.minor` format; the host exposes its current version as
  `PLUGIN_API_VERSION` and remains backwards-compatible with lower minor
  versions of the same major line.
- Minor-version feature history (live `ProtocolSession` polling,
  `StudioDynamicWatchProvider`, scoped `UiPluginContext` GUI-thread bus/audio
  hooks, and `release_api_versions`) is tracked in
  `packages/nulz-studio-sdk/CHANGELOG.md`.
- Plugins whose ROM definitions rely on Plugin API v1.1 multi-address
  `BitwiseSwitch` controls (per-bit `address` and `description`, plus
  `TableDefProtocol.is_multi_address_bitwise` / `bitwise_regions` /
  `bitwise_address_masks`) must declare `api_version = "1.1"` so older API v1.0
  hosts reject installation fail-closed.
- Compatibility rule (`is_api_compatible(required, host)`):
  - `required.major == host.major`
  - `required.minor <= host.minor`
- Plugins carry their own independent SemVer (`version`) unrelated to the
  `nulz` workbench version.
- Opt-in plugins set `default_enabled = false` in `PluginManifest` / `plugin.toml`:
  `PluginHost.load_core()` leaves them in `state = "disabled"` unless explicitly
  listed in `enabled_ids` (and not in `disabled_ids`).
- The core plugin (`core.workbench`) is always enabled and cannot be disabled.
- Incompatible or broken plugins are isolated by `PluginHost` into
  `state = "incompatible"` or `state = "failed"` and never crash startup.

## 2. Package Layout & `plugin.toml` Schema

External plugins may be distributed as either a **directory**, a **`.zip`
archive**, or an installed Python package declaring an entry point in the
`nulz.plugins` entry-point group. Directory and `.zip` packs use a top-level
`plugin.toml` manifest:

```toml
[plugin]
id = "acme.my_ecu"                  # required; lowercase [a-z0-9][a-z0-9._-]{0,63}
name = "Acme ECU Support"           # required; human-readable display name
version = "1.0.0"                   # required; plugin SemVer
api_version = "1.0"                 # recommended; defaults to "1.0" (major.minor)
entrypoint = "plugin:create_plugin" # required; module[:callable_or_attr]
description = "Short summary"       # optional
author = "Your Name"                # optional
homepage = "https://github.com/..." # optional
default_enabled = true              # optional; set false for opt-in plugins
requires_restart_on_toggle = false  # optional; hint for UI plugin manager
tags = ["obd", "denso"]             # optional; search/filter tags
capabilities = [                    # optional; declared extension kinds
    "protocol",
    "checksum",
    "event_rule",
    "preset",
]
```

Package safety rules enforced by `PluginHost`, `inspect_plugin_package()`, and `install_plugin_package()`:

- `plugin.toml` must sit at package root and be <= 256 KiB, with valid `entrypoint` syntax.
- Symlink entries (in both `.zip` archives and directories), absolute paths, NUL bytes,
  and `..` path traversal segments are rejected before any code is imported.
- `PluginHost` and `verify_plugin_contract()` verify on load that `[plugin].id` matches
  `PluginManifest.plugin_id` returned by `entrypoint`.

## 3. Lifecycle Hooks

Every plugin implements `WorkbenchPlugin`:

```python
from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    PluginContext,
    PluginManifest,
    StatusPillSpec,
    UiPluginContext,
)


class MyPlugin:
    manifest = PluginManifest(
        plugin_id="acme.my_ecu",
        name="Acme ECU Support",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("protocol", "status_pill"),
    )

    def register_core(self, ctx: PluginContext) -> None:
        # Strictly toolkit-free: NEVER import PySide6 at module top level or here.
        ctx.register_protocol(MyProtocolProvider())

    def register_ui(self, ctx: UiPluginContext) -> None:
        # Optional; invoked only in desktop Qt sessions.
        ctx.register_status_pill(StatusPillSpec(...))
        ctx.add_cleanup(self._teardown_ui)
```

### Rollback & Unload Guarantees

- Every registration made through `PluginContext` or `UiPluginContext` is
  tracked by `PluginHost` and rolled back atomically if `register_core()`,
  `register_ui()`, or `unload_plugin(plugin_id)` runs.
- Register custom window listeners or resources with `ctx.add_cleanup(fn)`
  *before* attaching them so partial failures clean up atomically.

## 4. Public Extension Registries

### Core (`PluginContext`, toolkit-free)

| Method | Capability name | Purpose |
| --- | --- | --- |
| `register_transport(provider)` | `transport` | CAN / J2534 / K-Line / external sensor backend |
| `register_protocol(provider)` | `protocol` | Live polling, DTC, ECU ID, or DBC decoding protocol |
| `register_can_decoder(provider)` | `can_decoder` | Live/replay CAN frame decoder and stream control |
| `register_demo_source(provider)` | `demo_source` | RX-only synthetic CAN frame or snapshot demo telemetry generator |
| `register_rom_format(provider)` | `rom_format` | ROM definition loader (JSON, XML, custom) |
| `register_rom_definition_source(path)` | `rom_definition_source` | Bundled ROM definition pack (`.json`, `.xml`, `.zip`, or split folder) |
| `register_rom_image_resolver(resolver)` | `rom_image_resolver` | Dynamic ROM image identification (fingerprint/layout matching and overlays) |
| `register_rom_overlay_provider(provider)` | `rom_overlay_provider` | Image-detected feature overlays (display renames, patch tables, Live Tuning metadata) |
| `register_rom_builder(provider)` | `rom_builder` | Toolkit-free, thread-safe custom ROM inspection, planning, and modular building |
| `register_checksum(provider)` | `checksum` | ECU checksum verification and recalculation |
| `register_log_format(provider)` | `log_format` | Replay/export log reader/writer |
| `register_logparam_aliases(mapping)` | `logparam_alias` | External logger parameter ID -> canonical channel key map |
| `register_diagnostics(provider)` | `diagnostics` | Target-scoped DTC catalogs (`dtc_descriptions_for_target`), diagnostic targets, and `create_provider(session)` hooks |
| `register_service_action(provider)` | `service_action` | Active Tests, Work Support, and Routine Control procedures with host-managed keepalive, confirmation gates, and cleanup (`ServiceActionRunner`) |
| `register_dynamic_watch(provider)` | `dynamic_watch` | Live CAN or protocol-backed dynamic RAM watch catalog, planner, and decoder |
| `data_pack()` | - | Validated plugin `data/pack.toml` manifest with `[pack.assets]` support across directory and `.zip` packages |
| `register_preset(provider)` | `preset` | Starter workspaces, virtuals, descriptions, aliases |
| `register_dyno_preset(id, profile)` | `dyno_preset` / `preset` | Vehicle Road Dyno profile (`VehicleDynoProfile`) |
| `register_event_rule(provider)` | `event_rule` | Automatic timeline event detectors |
| `register_axis_binding(rule)` | `axis_binding` | Declarative ROM live-tracker axis scale rule |
| `register_mcp_extension(provider)` | `mcp_extension` | Read-only MCP servers and agent prompt fragment |
| `register_flash(provider)` | `flash` / `flasher` | ECU flashing backend (fail-closed) |
| `register_live_tuning(provider)` | `live_tuning` | Live RAM calibration editing backend |
| `register_widget(spec)` | `widget` | Declarative widget metadata (bind Qt factory in `register_ui`) |
| `register_dock(spec)` | `dock` | Declarative dock metadata (bind Qt factory in `register_ui`) |
| `register_menu(contribution)` | `menu` | Declarative menu structure |
| `get_plugin_settings()` / `set_plugin_settings(data)` | *(store)* | Persistent per-plugin configuration dictionary |

### UI (`UiPluginContext`, optional)

| Method | Capability name | Purpose |
| --- | --- | --- |
| `register_widget(spec)` | `widget` | Custom telemetry dashboard card |
| `register_dock(spec)` | `dock` | Custom side dock panel |
| `register_menu(contribution)` | `menu` | Top-level menu, submenu, or inline core menu items |
| `register_toolbar(id, title, factory)` | `toolbar` | Movable plugin-owned top toolbar (auto-removed on unload) |
| `register_toolbar_item(spec)` | `toolbar_item` | Top-bar or tab-bar action widget |
| `register_status_pill(spec)` | `status_pill` | Compact top-bar live status indicator |
| `register_status_bar_contributor(id, fn)` | `status_bar_contributor` | Status-bar segment contributor |
| `register_protocol_info_contributor(id, fn)` | `protocol_info_contributor` | Protocol Info dialog contributor |
| `register_chrome_sync_listener(fn)` | *(listener)* | Window chrome refresh listener |
| `register_theme_listener(fn)` | *(listener)* | Theme-change listener |
| `register_menu_state_listener(fn)` | *(listener)* | Menu enable/check state listener |
| `register_shutdown_listener(fn)` | *(listener)* | Window-shutdown listener invoked before teardown |
| `register_can_rx_listener(arb_id, fn, *, live_only=True)` | *(listener)* | Scoped GUI-thread CAN RX frame listener auto-unsubscribed on unload and detached before window shutdown (`live_only=True` skips Demo/Replay frames) |
| `register_bus_lifecycle_listener(fn)` | *(listener)* | Scoped GUI-thread bus lifecycle listener (`disconnected`, `ecu_reset`) marshaled onto the Qt main thread, auto-unsubscribed on unload, and detached before window shutdown |
| `play_audio_cue(cue_id)` | *(audio)* | Trigger a standard workbench audio cue (for example `stream_start` / `stream_stop`) |
| `register_settings_section(spec)` | `settings_section` | Custom section in `Settings` dialog (`validate` + `on_apply`) |
| `add_cleanup(callback)` | *(internal)* | Idempotent teardown callback run on unload/rollback |

## 5. Plugin Catalog & Unified Auto-Update Contract

`nulz.plugins.catalog` shares the toolkit-free GitHub Releases transport with
the application updater (`nulz._github_releases`, `nulz._github_downloads`),
driven by `nulz/plugins/plugin-catalog.json` (bundled and refreshed from
channel-appropriate `nulz-org/studio` GitHub Releases via `api.github.com`
with `If-None-Match` / HTTP `304` and a source-version-gated disk cache):

- **HTTPS-only allowlisted hosts**: `api.github.com` for API queries;
  `github.com`, `objects.githubusercontent.com`,
  `release-assets.githubusercontent.com`, and
  `github-releases.githubusercontent.com` for downloads (no `raw.githubusercontent.com`).
- **ETag caching & composite release identity**: release queries support
  per-window `ReleaseETagCache` (`If-None-Match` / HTTP `304`), GitHub
  `asset.digest` rolling-build detection, and provenance pinning to the
  installed `.install-meta.json` `github_repo`.
- **Mandatory SHA-256 verification**: every GitHub Release must publish a
  `SHA256SUMS.txt` (or `SHA256SUMS`) asset containing the SHA-256 hex digest of
  the plugin `.zip` asset (`<64-hex>  <filename>`), cross-checked against
  `asset.digest` when present and re-verified before unpacking.
- **Two-phase transactional apply & rollback**: Phase A
  (`download_and_verify_plugin()`) runs in a cancellable background worker and
  performs static package inspection only; Phase B (`apply_verified_plugin()`)
  swaps the verified archive on the GUI thread and returns a
  `PluginApplyTransaction` that commits only after `PluginHost` reaches
  `state == "loaded"` with no `ui_error`, rolling back cleanly otherwise.
  Startup also recovers orphaned `.plugin_backup_*` directories.
- **Per-release API compatibility (`release_api_versions`)**: under existing
  `schema_version = "1.0"`, a catalog entry may declare optional
  `release_api_versions: [{"min_version": "<semver>", "api_version": "<major.minor>"}]`
  rules so hosts on Plugin API `>= 1.3` (`resolve_plugin_releases()` and
  `refresh_catalog_from_github_releases()`) select the newest release
  compatible with the running Studio host API version without overlaying
  incompatible remote entries onto compatible bundled entries. Note that
  raising a catalog entry's top-level `api_version` to `"1.3"` under
  `schema_version = "1.0"` causes frozen API `1.1` (`v1.0.0-rc.22`) and API
  `1.2` (`v1.0.0-rc.23`) hosts to mark that entry `incompatible` fail-closed
  upon refresh instead of downloading an incompatible archive.
- **Safety gate**: blocks live plugin swaps while a live CAN/ECU connection,
  recording, flash, armed live tuning session, active Service Functions
  procedure, active Custom ROM Builder session, or Settings dialog with active
  plugin sections is open.

## 6. Starter Template & Contract Verification

A working minimal plugin template lives in
[`starter_template/`](starter_template/README.md). Validate any plugin
directory, `.zip`, or Python instance (including opt-in `default_enabled=False`
plugins) against Plugin API v1 in tests or CI with:

```python
from nulz_studio_sdk import verify_plugin_contract

report = verify_plugin_contract("nulz/plugins/starter_template")
assert report.passed, report.issues
```

`verify_plugin_contract()` also enforces minimum declared `api_version`
thresholds per capability (`CAPABILITY_MIN_API_VERSIONS`: `service_action >= 1.1`,
`rom_image_resolver` / `rom_overlay_provider >= 1.5`, and `rom_builder >= 1.6`;
`data_pack()` / `[pack.assets]` was added in API `1.1` without a separate
capability threshold). It is reserved for SDK and CI validation and is not
invoked from desktop install workers or UI buttons. In the desktop workbench,
open **Tools -> Plugins...** to manage installed and catalog plugins, or
**Check for Updates...** (`Software Updates`) to inspect and apply application
and external plugin updates together.
