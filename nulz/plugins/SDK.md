# Workbench Plugin SDK (Plugin API v1.0)

This document defines the frozen **Plugin API v1.0** (`PLUGIN_API_VERSION = "1.0"`)
for extending the CAN Telemetry & ROM Calibration workbench without modifying
core modules.

## 1. Compatibility & Versioning

- Every plugin declares `api_version` in `PluginManifest` and `plugin.toml`
  using strict `major.minor` format (current host: `"1.0"`).
- Compatibility rule (`is_api_compatible(required, host)`):
  - `required.major == host.major`
  - `required.minor <= host.minor`
- Plugins carry their own independent SemVer (`version`) unrelated to the
  workbench core version.
- Incompatible or broken plugins are isolated by `PluginHost` into
  `state = "incompatible"` or `state = "failed"` and never crash startup.

## 2. Package Layout & `plugin.toml` Schema

External plugins may be distributed as either a **directory** or a **`.zip`
archive** with a top-level `plugin.toml` manifest:

```toml
[plugin]
id = "acme.my_ecu"             # required; lowercase [a-z0-9][a-z0-9._-]{0,63}
name = "Acme ECU Support"      # required; human-readable display name
version = "1.0.0"              # required; plugin SemVer
api_version = "1.0"            # recommended; defaults to "1.0" if omitted (major.minor)
entrypoint = "plugin:create_plugin"  # required; module[:callable_or_attr]
description = "Short summary"  # optional
author = "Your Name"           # optional
capabilities = [               # optional; declared extension kinds
    "protocol",
    "checksum",
    "event_rule",
    "preset",
]
```

Package safety rules enforced by `PluginHost`, `inspect_plugin_package()`, and `install_plugin_package()`:

- `plugin.toml` must sit at package root and be <= 256 KiB, with a valid `entrypoint` syntax.
- Symlink entries (in both `.zip` archives and directories), absolute paths, NUL bytes,
  and `..` path traversal segments are rejected before any code is imported.
- `PluginHost` and `verify_plugin_contract()` verify on load that `[plugin].id` matches
  `PluginManifest.plugin_id` returned by `entrypoint`.

## 3. Lifecycle Hooks

Every plugin implements `WorkbenchPlugin`:

```python
class MyPlugin:
    manifest = PluginManifest(
        plugin_id="acme.my_ecu",
        name="Acme ECU Support",
        version="1.0.0",
        api_version="1.0",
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
  tracked by `PluginHost` and rolled back automatically if `register_core()`,
  `register_ui()`, or `unload_plugin(plugin_id)` runs.
- Register custom window listeners or resources with `ctx.add_cleanup(fn)`
  *before* attaching them so partial failures clean up atomically.

## 4. Public Extension Registries

### Core (`PluginContext`, toolkit-free)

| Method | Capability name | Purpose |
| --- | --- | --- |
| `register_transport(provider)` | `transport` | CAN / J2534 / K-Line / external sensor backend |
| `register_protocol(provider)` | `protocol` | Live polling, DTC, ECU ID, or DBC decoding protocol |
| `register_rom_format(provider)` | `rom_format` | ROM definition loader (JSON, XML, custom) |
| `register_checksum(provider)` | `checksum` | ECU checksum verification and recalculation |
| `register_log_format(provider)` | `log_format` | Replay/export log reader/writer |
| `register_diagnostics(provider)` | `diagnostics` | DTC catalog and diagnostic routines |
| `register_preset(provider)` | `preset` | Starter workspaces, virtuals, descriptions, aliases |
| `register_event_rule(provider)` | `event_rule` | Automatic timeline event detectors |
| `register_axis_binding(rule)` | `axis_binding` | Declarative ROM live-tracker axis scale rule |
| `register_mcp_extension(provider)` | `mcp_extension` | Read-only MCP servers and agent prompt fragment |
| `register_flash(provider)` | `flash` / `flasher` | ECU flashing backend (fail-closed) |
| `register_live_tuning(provider)` | `live_tuning` | Live RAM calibration editing backend |
| `register_widget(spec)` | `widget` | Declarative widget metadata (toolkit-free; bind Qt factory in `register_ui`) |
| `register_dock(spec)` | `dock` | Declarative dock metadata (toolkit-free; bind Qt factory in `register_ui`) |
| `register_menu(contribution)` | `menu` | Declarative menu structure (prefer `register_ui` for Qt action handlers) |

### UI (`UiPluginContext`, optional)

| Method | Capability name | Purpose |
| --- | --- | --- |
| `register_widget(spec)` | `widget` | Custom telemetry dashboard card |
| `register_dock(spec)` | `dock` | Custom side dock panel |
| `register_menu(contribution)` | `menu` | Top-level menu, submenu, or inline core menu items |
| `register_toolbar_item(spec)` | `toolbar_item` | Top-bar or tab-bar action widget |
| `register_status_pill(spec)` | `status_pill` | Compact top-bar live status indicator |
| `register_settings_section(spec)` | `settings_section` | Custom section in `Settings` dialog (`validate` + `on_apply`) |
| `add_cleanup(callback)` | *(internal)* | Idempotent teardown callback run on unload/rollback |

## 5. Starter Template & Contract Verification

A working minimal plugin template lives in
[`starter_template/`](starter_template/README.md). Validate any plugin
directory, `.zip`, or Python instance against Plugin API v1.0 with:

```python
from tools.can_dashboard.plugins.sdk import verify_plugin_contract

report = verify_plugin_contract("tools/can_dashboard/plugins/starter_template")
assert report.passed, report.issues
```

In the desktop workbench, open **Tools -> Plugins...** to inspect loaded
built-in and external plugins, enable/disable plugins persistently, verify
contracts, and install `.zip` or directory plugin packages.
