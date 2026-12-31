# nulz Architecture

This document describes the internal architecture, concurrency guarantees, extension isolation model, and fail-closed safety boundaries of `nulz`.

---

## 1. Layered Module Architecture

`nulz` strictly separates its headless core engine from its desktop presentation layer. Every module outside `nulz/qt_ui/` is toolkit-free and uses only the Python standard library plus optional hardware I/O drivers (`python-can`, `pyserial`, `pyusb`, `libusb-package`).

```
+-----------------------------------------------------------------------+
|  nulz/qt_ui/   (PySide6-Essentials + PySide6-QtAds, Pure QPainter)    |
|  - Shell, Grid Canvas, 8 Telemetry Cards, 3 ROM Cards, Docks          |
|  - Dialogs (Flash, DTC, ECU Tools, Plugins, Settings, Updater, Chat)  |
+-----------------------------------+-----------------------------------+
                                    |  Generation-scoped Inbox + Signals
                                    v
+-----------------------------------------------------------------------+
|  nulz/ Core Engine (Strictly Toolkit-Free)                            |
|  - Controller, Sources, Replay, Recording (MLVLG v2), Raw Bus         |
|  - Channels, Virtuals (AST), Events, Timers, Road Dyno, Units         |
|  - Workspace, Presets, Settings, Presentation, Audio, CLI             |
+------------------+--------------------+---------------+---------------+
                   |                    |               |
                   v                    v               v
+----------------------+  +--------------------+  +---------------------+
| nulz/transport/      |  | nulz/rom/          |  | nulz/mcp/           |
| python-can, J2534,   |  | Engine, Defs, XML, |  | HTTP + stdio proxy, |
| ISO-TP, K-Line, Ext  |  | Checksums, Tracker |  | Grants, 40+ tools   |
+----------------------+  +--------------------+  +---------------------+
| nulz/protocols/      |  | nulz/flashing/     |  | nulz/agent/         |
| OBD-II, UDS, DBC,    |  | FlashStateMachine, |  | Chat orchestrator,  |
| logger.xml, (SSM2)   |  | Simulator, Policy  |  | 6 local CLI engines |
+----------------------+  +--------------------+  +---------------------+
                   \                    |               /
                    v                   v              v
+-----------------------------------------------------------------------+
|  nulz/plugins/   (PluginHost, Plugin API v1, SDK, Catalog Updater)    |
|  - Built-in Core, Opt-in Built-ins (subaru), External Catalog / ZIPs  |
+-----------------------------------------------------------------------+
```

### Enforced Toolkit-Free Boundary

- `scripts/check_hygiene.py` parses the AST of every `.py` file under `nulz/` outside `nulz/qt_ui/` and fails CI if `PySide6`, `PySide6QtAds`, or `shiboken6` is imported at module top level.
- The unit test suite (`tests/`) runs without Qt installed, while UI and widget behavior are verified separately in an isolated headless environment (`qt_tests/` with `QT_QPA_PLATFORM=offscreen`).

---

## 2. Pure QPainter Desktop UI & Docking

- **Runtime stack**: The desktop UI runs on `PySide6-Essentials`, `PySide6-QtAds`, and `shiboken6`, excluding unused Qt modules (`QtWebEngine`, `QtQml`, `QtQuick`, etc.) from PyInstaller bundles.
- **Pure QPainter rendering**: All real-time charts, gauges, bar meters, XY scatter plots, ROM 2D curves, and ROM 3D surface/heatmap grids render directly with `QPainter` using bucketed min/max decimation (`events.py`) to preserve sharp peaks and missing-data gaps without GPU shader or OpenGL driver fragility.
- **Docking & Multi-Tab Canvas**: Top-level side docks (Channel Browser, ROM Tree, Events/Markers, AI Chat, and plugin docks) are hosted via `PySide6-QtAds`. The central area hosts multi-tab responsive grid canvases (`qt_ui/grid.py`, 28..112 columns) with snap-to-grid resize, push-down/swap layout solver, drag reordering, and persisted layout state.
- **Explicit Qt Plugin Allowlist**: Packaged macOS and Windows bundles strip unused Qt plugins and translations, shipping only the exact allowlisted platform (`cocoa`/`windows`, `offscreen`) and SVG plugins. Packaging scripts enforce Mach-O `LC_RPATH` closure on macOS and bundle layout validation on Windows.

---

## 3. Generation-Scoped `Inbox` Concurrency Model

Live CAN/protocol/sensor acquisition, replay decoding, flashing, MCP requests, and background update checks all run on worker threads so the Qt event loop stays responsive at up to 60 Hz.

To eliminate stale-frame races across source switches (for example, switching from live CAN to replay or reconnecting an adapter), `nulz/inbox.py` implements a **generation-scoped `Inbox`**:

1. Every active data source owns a monotonically increasing `generation` integer.
2. Worker threads push telemetry frames, status updates, and errors tagged with their source generation into bounded lock-free/lock-minimal queues.
3. Whenever the controller stops or switches sources, it increments the active generation. Any queued packets carrying an older generation are discarded deterministically before reaching the UI or channel store.
4. Recording writers (`controller_recording.py`) drain frames sequentially and flush MLVLG v2 blocks cleanly, paired with crash-recovery support (`nulz --recover-recording`) that extracts the longest valid prefix from an interrupted capture.

---

## 4. PluginHost & Atomic Rollback Architecture

`nulz/plugins/host.py` manages the complete lifecycle of built-in and external plugins under **Plugin API v1** (`PLUGIN_API_VERSION`, `major.minor` backwards-compatible within v1.x):

- **Split Core / UI Loading**:
  1. `load_core()` discovers built-in plugins, entry-point plugins (`nulz.plugins`), and directory/ZIP plugins from configured plugin directories. It validates manifests, checks `is_api_compatible(required, host)`, resolves effective enable/disable state (honoring `default_enabled = false` for opt-in plugins), and invokes `register_core(PluginContext)`.
  2. `load_ui(window)` runs only in desktop Qt sessions and invokes optional `register_ui(UiPluginContext)`.
- **`_ScopedOwnership` Atomic Rollback**:
  - Every registration made through `PluginContext` or `UiPluginContext` (transports, protocols, CAN decoders, demo sources, dynamic watch providers, service actions, ROM formats, ROM image resolvers, ROM overlay providers, ROM builders, checksums, log formats, diagnostics, presets, dyno presets, logparam aliases, event rules, axis bindings, MCP extensions, flashers, live tuning, widgets, docks, menus, toolbars, status pills, status bar contributors, protocol info contributors, settings sections, scoped CAN RX and bus lifecycle listeners, and custom cleanup hooks) records an inverse undo callback inside a per-plugin `_ScopedOwnership` ledger.
  - If `register_core()` or `register_ui()` raises an exception midway through, or when `unload_plugin(plugin_id)` is called, `_ScopedOwnership.rollback()` replays every undo callback in reverse LIFO order.
  - Faulty or API-incompatible plugins are isolated into `state = "failed"` or `state = "incompatible"` without leaving dangling registrations or crashing workbench startup.
- **Package Import Hygiene**:
  - Before any external plugin code is imported, `inspect_plugin_package()` rejects symlinks (both in `.zip` archives and directories), absolute paths, NUL bytes, `..` path traversal segments, oversized manifests (> 256 KiB), and zip bombs (> 4096 members or > 32 MiB uncompressed).
  - Unloading purges plugin module prefixes from `sys.modules` and clears `zipimport._zip_directory_cache` so plugins can be cleanly upgraded or reinstalled in place.

---

## 5. Fail-Closed Safety Architecture

Automotive bus interaction and ECU reprogramming carry physical risk. `nulz` enforces fail-closed invariants across four critical boundaries:

### 5.1 Persisted Adapter Preferences & Forbidden Keys

Structured user adapter preferences (`provider_id`, `interface`, `channel`, `channel_label`, `bitrate`, `listen_only`, and non-Vprog adapter `options` such as pin pairs or 120-ohm termination) are persisted under the nested `connection` object in `settings.json`.

`nulz/settings.py` defines `FORBIDDEN_PERSISTED_KEYS` for top-level document hygiene and MCP safety:
`channel`, `can_id`, `bitrate`, `ack`, `listen_only`, `demo`, `auto`, `autostart`, `trc`, `replay`, `profile`, `tick_divisor`, `schema`, `configurations`, `transport`, `provider`, `provider_id`, `interface`, `j2534_dll`, `serial_port`, `baudrate`, `external_sensors`, `transport_options`, `can_pins`, `termination_120_ohm`, `kline_pins`, `vprog`.

These flat keys are stripped from top-level `settings.json` and rejected by presentation-only UI MCP tools (`update_ui_settings` cannot mutate live bus configuration outside `control_can_connection`). Hardware programming voltage (`vprog` / `programming_voltage`) and `demo` flags are never persisted anywhere in `settings.json`, including inside `connection.options`.

### 5.2 Confirmed CAN TX Gate (MCP & AI Agent)

- The local MCP server (`nulz/mcp/server.py`) binds exclusively to `127.0.0.1` on an ephemeral or configured local port and authenticates every request with a per-session random bearer token (`Authorization: Bearer <token>`).
- Any tool capable of transmitting frames onto a live CAN/diagnostic bus (`nulz/mcp/tools_can.py`) cannot execute autonomously: it suspends behind a human-in-the-loop approval request in the Qt shell displaying exact arbitration ID, payload bytes, interface, and target reason. Denying or timing out rejects the transmit fail-closed.

### 5.3 Fail-Closed ECU Flashing State Machine

`nulz/flashing/engine.py` and `nulz/flashing/types.py` implement a unified `FlashStateMachine`:

```
idle -> preflight -> backup -> erasing -> writing -> verifying -> complete
                 \                                             /
                  +--------> aborted / error <----------------+
```

Mandatory safety gates before any erase or write:
1. **Hardware qualification flag**: Providers default to `read_only_default = True`; writes require explicit capability support and operator opt-in.
2. **Preflight checks**: Validates ECU identity probe, battery voltage threshold, exact ROM image size against `expected_rom_sizes`, checksum integrity (via `ChecksumRegistry`), and non-empty protected regions.
3. **Typed confirmation token**: Destructive writes require the operator to enter an explicit session confirmation token derived from the probed ECU/ROM identity.
4. **Automatic backup-before-write**: Captures and persists a verified stock/current backup image before entering point-of-no-return states (`erasing`, `writing`, `recovering`).
5. **Post-write verification**: Compares written blocks/checksums against the target image before reporting `complete`.
6. **Cancellation boundaries**: Abort is permitted cleanly before point-of-no-return states and guarded once flash erasure has started to avoid bricking the controller.

### 5.4 Verified Application & Plugin Updaters

Both the core application updater (`nulz/updater.py`) and the plugin catalog updater (`nulz/plugins/catalog.py`) enforce identical supply-chain controls:

- **HTTPS-only with host allowlist**: Only TLS >= 1.2 connections to allowlisted GitHub API/release-asset hosts (`api.github.com`, `github.com`, `objects.githubusercontent.com`, `release-assets.githubusercontent.com`, `github-releases.githubusercontent.com`) are accepted; cross-host redirects strip credentials and re-validate every hop.
- **Mandatory `SHA256SUMS.txt` verification**: Downloads are rejected if the checksum manifest is missing, malformed, or disagrees with the downloaded artifact.
- **TOCTOU re-verification**: Before launching an installer or extracting a plugin archive, the file on disk is hashed a second time to defeat local tampering between download and execution.
- **Active-session safety gate**: Both updaters check `InstallSafetyState` and block installation whenever ECU flashing, telemetry recording/export, or a live bus session is active.
- **Atomic plugin rollback**: Plugin upgrades stage the new archive into a temporary directory, verify its manifest and contract, back up the prior installation, swap atomically, and restore the backup on any failure.
