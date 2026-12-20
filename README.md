# nulz

**Universal multi-ECU telemetry, ROM calibration, fail-closed flashing, log analysis, and AI/MCP desktop workbench.**

`nulz` is a cross-platform desktop workbench built for automotive engineers, calibrators, and diagnostic researchers. Its core engine is completely vendor-neutral and toolkit-free, pairing a deterministic Python runtime with a native, GPU-free `PySide6-Essentials` UI and a frozen **Plugin API v1.0** for platform-specific ECU support.

---

## Feature Highlights

| Subsystem | Capabilities |
| --- | --- |
| **Live Telemetry & Replay** | Multi-adapter CAN / ISO-TP / J2534 / K-Line / external sensor acquisition; frame-accurate replay of `.mlg` (MLVLG v2), `.trc` (PEAK TRC v1.1/v2.0), SocketCAN `candump`, and `.csv` logs with gap-aware timeline scrubbing, A/B loop markers, and excerpt export. |
| **Customizable Workbench UI** | Responsive drag-and-drop grid canvas (28..112 columns) with 8 telemetry widgets (`Number`, `Scale`, `Time Plot`, `Channel Table`, `Combined Bars`, `Accel Timers`, `Road Dyno`, `Note`), 3 ROM calibration widgets (`2D`, `3D`, `Params`), multi-tab layouts, Dark/Day themes, and dockable side panels via `PySide6-QtAds`. |
| **Analytics & Virtuals** | Sandboxed AST-evaluated virtual channels (`fx:*` expressions with stateful filters, derivatives, integrals, and moving windows), deterministic event detection and manual markers, GPS/speed acceleration timers (`0-100`, `100-200`, `1/4 mi`, custom splits), and SAE J1349 / DIN 70020 road dyno estimation. |
| **Universal Multi-ROM Editor** | Open and edit multiple ROM binaries side by side using RomRaider XML or native `nulz` JSON definitions; mirror-group parity, cross-ROM diff & cell copy, undo/redo stack, plugin checksum verification/recalculation, and live telemetry cell tracker overlay. |
| **Fail-Closed Flashing & Diagnostics** | Unified `FlashStateMachine` with mandatory preflight checks (battery voltage, ROM size, checksums, typed confirmation token, backup-before-write, and post-write verification), generic UDS (ISO 14229) flasher, DTC Manager, and ECU Tools / LTV reader. |
| **Plugin Ecosystem & Catalog** | Frozen Plugin API v1.0 (`nulz.sdk`) with atomic rollback on unload/failure, opt-in built-in plugins (`subaru` ships disabled by default), and a 1-click **Plugin Catalog & Auto-Update** manager that installs external GitHub-hosted ECU platform packs with fail-closed SHA-256 verification. |
| **Local MCP Server & Embedded AI** | Localhost Streamable HTTP + `--mcp-stdio` MCP server exposing 40+ read/write/correlate/CAN tools behind per-session bearer authentication and human-confirmed CAN TX gates, plus an embedded chat dock supporting 6 local CLI coding agents with a visual UI Element Picker. |

---

## Architecture & Safety Principles

- **Zero vendor lock-in in core**: Core modules implement open automotive standards (OBD-II, UDS, DBC, ISO-TP, RomRaider XML/logger XML, MLVLG v2, PEAK TRC, Candump, CSV). Platform-specific ECU protocols, checksums, flashers, presets, and DTC catalogs live in plugins.
- **Toolkit-free core engine**: Every module under `nulz/` outside `nulz/qt_ui/` runs without `PySide6`, enabling fast headless unit testing, CLI recovery tools, and MCP/stdio execution.
- **Fail-closed safety boundaries**:
  - Bus connection and transmit settings (`channel`, `bitrate`, `can_id`, `listen_only`, `transport`, `j2534_dll`, `serial_port`, etc.) are never persisted to `settings.json`.
  - Any MCP-initiated CAN transmit requires explicit operator confirmation in the desktop UI.
  - ECU flashing enforces preflight validation, automatic pre-write backup, and readback verification before declaring completion.
  - Both application self-updates and catalog plugin updates require HTTPS from allowlisted GitHub hosts and strict `SHA256SUMS.txt` verification (including TOCTOU re-verification before launch or unpack), and are blocked while flashing, recording, or a live bus session is active.

See [docs/architecture.md](docs/architecture.md) for the full design specification.

---

## Quick Start

### Prebuilt Releases

Download the latest verified build from [GitHub Releases](https://github.com/nulz-org/studio/releases):

- **Windows x64**: `nulz-v1.0.0-windows-x64-setup.exe` (Inno Setup per-user installer; bundles `libusb-1.0.dll` for `gs_usb`/candleLight adapters).
- **macOS Apple Silicon (`arm64`)**: `nulz-v1.0.0-macos-arm64.zip` (self-contained `nulz.app` bundle for macOS 14.0+; install MacCAN `PCBUSB` if using PEAK PCAN-USB hardware).
- Verify downloads against `SHA256SUMS.txt` published alongside every release.

### Running from Source

`nulz` targets **Python 3.11** and uses [`uv`](https://docs.astral.sh/uv/) for reproducible environments:

```bash
git clone https://github.com/nulz-org/studio.git
cd studio

# Install desktop dependencies (choose requirements-macos.txt or requirements-windows.txt,
# or requirements-qt.txt on Linux)
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -r nulz/requirements-macos.txt

# Launch interactive demo mode without hardware
.venv/bin/python -m nulz --demo
```

### Verification & Development Commands

```bash
make check        # Hygiene, version/brand parity, toolkit-free boundary, and lock checks
make test         # Fast toolkit-free unit test suite
make test-qt      # Isolated offscreen Qt UI tests + --smoke-test
make locks-check  # Verify all nulz/requirements-*.lock files
```

---

## Plugin Ecosystem

`nulz` separates universal tooling from vehicle- or ECU-specific knowledge:

1. **Core Workbench (`core.workbench`)**: Built-in transports (`python-can`, J2534, Serial K-Line, External Sensors), open protocols (OBD-II, UDS, DBC), log formats (MLVLG v2, PEAK TRC, Candump, CSV), ROM formats (RomRaider XML, `nulz` JSON), and generic UDS flashing.
2. **Built-in Opt-in Plugins**: Shipped alongside core with `default_enabled = false` so the default workspace remains uncluttered (for example, the `subaru` plugin providing SSM2, 16-bit/32-bit Denso checksums, DTC catalog, and road dyno preset). Enable or disable at any time in **Tools -> Plugins...**.
3. **External Plugin Catalog & Auto-Update**: Official and community ECU platform plugins hosted in independent GitHub repositories are listed in the built-in plugin catalog and can be installed, enabled, verified via `SHA256SUMS.txt`, and updated in one click from the Plugins dialog, or loaded manually from a `.zip` archive, local directory, or Python entry point (`nulz.plugins`).

See [docs/plugins.md](docs/plugins.md) for the complete user and developer guide.

---

## Documentation

- [Architecture](docs/architecture.md) – Core/UI separation, concurrency model, PluginHost rollback, and fail-closed safety invariants.
- [Features](docs/features.md) – Exhaustive reference for telemetry, replay, widgets, virtuals, timers, road dyno, ROM editor, flashing, diagnostics, MCP, and embedded AI agent.
- [Plugins](docs/plugins.md) – Plugin API v1.0, `nulz.sdk`, manifest schema, extension registries, catalog auto-updates, and publishing external ECU plugins.
- [Integrations](docs/integrations.md) – Hardware adapters and drivers, diagnostic protocols, external MCP clients (Claude Desktop, Cursor, Codex, Antigravity, OpenCode, Kimi), AI CLI discovery, packaging, and SemVer policy.

---

## Versioning Policy

`nulz` starts at **`1.0.0`** and follows strict **v1-series Semantic Versioning**:

- **MAJOR (`2.0.0`)**: Reserved strictly for breaking changes to core workbench contracts (Plugin API, workspace/settings schema, CLI surface, or MCP server contract).
- **MINOR (`1.x.0`)**: Backward-compatible workbench features, new widgets, core protocol enhancements, or additive Plugin API extensions.
- **PATCH (`1.0.x`)**: Bug fixes, performance improvements, and packaging/dependency maintenance.
- ECU-specific protocol, definition, or flasher changes bump their own independent plugin versions without requiring a core MAJOR bump.

---

## License

`nulz` is licensed under the **PolyForm Noncommercial License 1.0.0**. See [LICENSE](LICENSE) for full terms.
