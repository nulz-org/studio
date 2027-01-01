<div align="center">

<img src="docs/assets/logo.svg" width="96" alt="nulz studio logo" />

# nulz studio

**Extensible desktop ECU workbench for macOS, Windows, and Linux.**
Edit ROMs, tune live, log and replay vehicle buses, run diagnostics, and flash ECUs – all in one app, with support for any ECU via external plugins.

<br>

<img src="docs/assets/demo.gif" alt="nulz studio showing multi-ROM calibration with live RAM tuning, bitwise feature switches, 3D surface viewer and live cell tracker, WOT log replay analysis, virtual road dyno, and embedded AI assistant" width="100%" />

</div>

> [!WARNING]
> This is a personal research project.
> Use it at your own risk. Bad calibrations, CAN transmits, or interrupted ECU
> flashes can brick a control unit, damage the engine, or make a vehicle unsafe
> to drive. Keep verified stock backups and validate changes on a bench before
> road use.

**Contents:** [Motivation](#motivation) · [Features](#features) · [Hardware, protocols & formats](#hardware-protocols--formats) · [Architecture & safety](#architecture--safety) · [Quick start](#quick-start) · [Plugin ecosystem](#plugin-ecosystem) · [Documentation](#documentation) · [Versioning policy](#versioning-policy) · [Donate](#donate) · [License](#license)

## Motivation

Most ECU tools are tied to one vendor or vehicle family, run only on Windows, and are hard to extend. If you work across different ECUs or reverse-engineer stock firmware, you usually end up switching between separate loggers, ROM editors, flashers, and one-off scripts.

`nulz studio` is a cross-platform desktop app for macOS, Windows, and Linux that handles the shared parts out of the box: adapters, live telemetry and replay, 2D/3D ROM editing, live tuning, diagnostics, flashing, and local AI/MCP. ECU-specific support goes into external plugins built with [`nulz-studio-sdk`](packages/nulz-studio-sdk), so you can plug in almost anything:

- **Your own reverse-engineered OEM ECU** – add your protocol, checksums, ROM definitions, memory watches, and flasher without writing a GUI.
- **Proprietary standalone ECUs** – write an adapter for Link, MoTeC, or similar controllers.
- **Open-source ECUs** – connect rusEFI, MegaSquirt, Speeduino, and similar projects in the same app.

## Features

Core workbench capabilities for multi-ECU calibration, telemetry, diagnostics, and flashing. Status: ✅ Implemented · ⏳ Planned. Plans may change; see [Hardware, protocols & formats](#hardware-protocols--formats) and the [feature reference](docs/features.md) for full details.

| Feature | Status | What you can do |
| --- | :---: | --- |
| [**Multi-ROM Calibration Editor**](docs/features.md#6-universal-multi-rom-calibration-editor) | ✅ | Open and edit multiple ROM binaries side by side using `nulz` JSON or RomRaider XML definitions, with 2D curves, 3D surfaces and heatmaps, parameters and switches, compare/diff views, selective cell copy, undo/redo, and checksum recalculation. |
| [**Live Tuning (Real-Time RAM Editing)**](docs/features.md#7-live-tuning-real-time-ram-editing) | ✅ | Edit calibration maps and parameters directly in ECU RAM while the engine is running through platform plugins, with live RAM sync indicators, readback verification, revert-to-flash, and direct handoff to flash. |
| [**Live Telemetry & Memory Watches**](docs/features.md#live-acquisition--custom-memory-watches) | ✅ | Stream real-time engine and bus data across CAN, ISO-TP, J2534, K-Line, Vector `.dbc` decoders, external wideband O2 / GPS / UDP sensors, and custom memory watches, with passive listen-only mode and hardware-free demo mode. |
| [**Live Telemetry Cell Tracker**](docs/features.md#live-telemetry-cell-tracker) | ✅ | Overlay live or replayed operating points onto 2D and 3D ROM tables with crosshairs, snake trails, cell hit counts, and per-cell log averages. |
| [**Recording, Replay & Recovery**](docs/features.md#recording--crash-recovery) | ✅ | Record live sessions to MLVLG v2 (`.mlg`), CSV, and paired raw CAN traces; replay `.mlg`, `.trc`, `candump`, and `.csv` logs with variable speed, A/B loops, excerpt export, and crash recovery. |
| [**Customizable Workbench & Widgets**](docs/features.md#2-telemetry--calibration-widgets) | ✅ | Build multi-tab drag-and-drop layouts with telemetry gauges, plots, tables, ROM editors, and notes, plus auto-hide side docks, saved sessions, Dark/Daylight themes, Metric/Imperial units, range alerts, and audio cues. |
| [**Virtuals, Events, Timers & Road Dyno**](docs/features.md#3-ast-virtual-channels-fx) | ✅ | Define sandboxed `fx:*` virtual channels, navigate detected events and manual markers, time acceleration splits (`0-100`, `100-200`, and custom speed intervals), and plot SAE J1349 / DIN 70020 road dyno curves with baseline overlays. |
| [**Fail-Closed ECU Flashing & EEPROM**](docs/features.md#ecu-flasher) | ✅ | Read, verify, compare, block-diff or full write, recover, and reboot ECUs plus read/write Serial EEPROM via generic UDS or platform flashers, with live VBAT readout, ROM and checksum audit, pre-write backup, readback verification, and a built-in Flash Simulator. |
| [**Multi-Module Diagnostics & ECU Tools**](docs/features.md#multi-module-diagnostics--ecu-tools) | ✅ | Scan single or all compatible modules in the DTC Manager (stored, pending, and permanent DTCs, Freeze Frame, confirmed clear) and inspect ECU ID, Learning Table Values (LTV), and ECU Reset in ECU Tools. |
| [**Local MCP Server & Embedded AI**](docs/features.md#9-local-mcp-server) | ✅ | Connect external AI assistants over local HTTP or stdio to 45+ workbench tools (telemetry, replay, ROM editing, diagnostics, and operator-confirmed bus TX), or use the built-in AI chat dock backed by 6 local CLI agents with a visual UI Element Picker. |
| [**Plugin Ecosystem & Unified Updates**](docs/features.md#11-unified-software-updates--plugin-manager) | ✅ | Extend the workbench via Plugin API v1 and `nulz-studio-sdk` on PyPI, toggle built-in opt-in packs (`subaru`), install GitHub-hosted ECU suites such as [`nulz-org/vq`](https://github.com/nulz-org/vq), and update the app and plugins together with SHA-256 verification and atomic rollback. |
| [**Service Functions (Active Tests, Work Support & Routine Control)**](docs/features.md#service-functions) | ✅ | Run interactive diagnostic service procedures with live precondition checks, confirmation gates, and safe teardown on cancel or disconnect. |
| [**Custom ROM Builder**](docs/features.md#custom-rom-builder) | ✅ | Build modular custom ROMs with live Flash/RAM budget visualization and direct handoff to save, open in the ROM Editor, or load in the ECU Flasher. |
| [**Calibration Project Version Control**](https://github.com/nulz-org/studio/issues/14) | ⏳ | Manage calibration work as versioned projects with commits, history, deterministic rollback, parallel branches (such as fuel or track tunes), and revision-to-revision table/byte diffs in the editor and flash dialog. |

## Hardware, protocols & formats

| Category | Built-in support | Via plugins |
| --- | --- | --- |
| **Adapters & Transports** | Native Scanmatik 2 / 2 Pro, native `gs_usb` / candleLight, PEAK PCAN-USB, Windows J2534 PassThru (32-bit and 64-bit), SocketCAN, SLCAN, Serial K-Line, External Sensors (Innovate MTS, AEM Wideband, NMEA-0183 GPS, UDP) | Custom transports |
| **Diagnostic & Bus Protocols** | OBD-II (SAE J1979), UDS (ISO 14229-1), K-Line framing, Vector `.dbc` CAN decoding, RomRaider `logger.xml` | Built-in opt-in `subaru` (SSM2) and external ECU packs such as [`nulz-org/vq`](https://github.com/nulz-org/vq) |
| **Log Formats** | MLVLG v2 (`.mlg`), PEAK TRC (`.trc`), SocketCAN `candump` (`.log`), CSV/TSV | Custom log formats and CAN frame decoders |
| **ROM Definitions & Flashing** | `nulz` JSON packs, RomRaider ECU XML, generic ISO 14229-1 UDS flasher, built-in Flash Simulator | Custom ROM formats, builders, checksums, flashers, and live tuning |

See [docs/integrations.md](docs/integrations.md) for adapter driver setup, protocol details, and external MCP client configuration.

## Architecture & safety

- **Zero vendor lock-in in core**: Core modules implement open automotive standards in a toolkit-free engine rendered with pure `QPainter` (zero GPU/OpenGL or WebEngine overhead). Platform-specific ECU protocols, checksums, flashers, presets, live tuning, and DTC catalogs live in plugins.
- **Fail-closed safety boundaries**:
  - Any MCP-initiated CAN or K-Line bus transmit requires explicit operator confirmation in the desktop UI.
  - ECU flashing enforces preflight validation (VBAT, size, checksums, cross-flash confirmation), automatic pre-write backup, and readback verification before declaring completion.
  - Application and plugin updates enforce allowlisted HTTPS hosts, mandatory `SHA256SUMS.txt` verification, active-session guards, and atomic plugin rollback.

See [docs/architecture.md](docs/architecture.md) for the full design specification.

## Quick start

### 1. Prebuilt releases

Download the latest release from [GitHub Releases](https://github.com/nulz-org/studio/releases):

- **Windows**: `nulz-v<version>-windows-x64-setup.exe`
- **macOS**: `nulz-v<version>-macos-arm64.zip`

Linux runs [from source](#2-running-from-source); prebuilt packages are coming soon.

### 2. Running from source

`nulz studio` targets **Python 3.11** and uses [`uv`](https://docs.astral.sh/uv/) for reproducible environments:

```sh
git clone https://github.com/nulz-org/studio.git
cd studio

# Install desktop dependencies (choose requirements-macos.txt or requirements-windows.txt,
# or requirements-qt.txt on Linux) and the local workspace SDK package
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -r nulz/requirements-macos.txt
uv pip install --python .venv/bin/python --no-deps -e ./packages/nulz-studio-sdk

# Launch interactive demo mode without hardware
.venv/bin/python -m nulz --demo
```

### 3. Verification & development commands

```sh
make check        # Hygiene, version/brand parity, toolkit-free boundary, and lock checks
make test         # Fast toolkit-free unit test suite
make test-qt      # Isolated offscreen Qt UI tests + --smoke-test
make demo-gif     # Deterministically rebuild docs/assets/demo.gif offscreen (requires ffmpeg)
make locks-check  # Verify all nulz/requirements-*.lock files
```

## Plugin ecosystem

`nulz studio` separates universal tooling from vehicle- or ECU-specific knowledge:

1. **Core Workbench (`core.workbench`)**: Built-in transports (native `sm2`, native `gs_usb`, `python-can`, J2534, Serial K-Line, External Sensors), open protocols (OBD-II, UDS, DBC), log formats (MLVLG v2, PEAK TRC, Candump, CSV), ROM formats (`nulz` JSON / `sharded-v1`, RomRaider XML), and generic UDS flashing.
2. **Built-in Opt-in Plugins**: Shipped alongside core with `default_enabled = false` so the default workspace remains uncluttered (for example, the `subaru` plugin providing SSM2, 16-bit/32-bit Denso checksums, DTC catalog, and road dyno preset). Enable or disable at any time in **Tools -> Plugins...**.
3. **External Plugin Catalog & Unified Updates**: Official and community ECU platform plugins hosted in independent GitHub repositories are listed in the built-in plugin catalog and can be installed, enabled, and updated alongside the app through **Software Updates** and **Tools -> Plugins...**, or loaded manually from a `.zip` archive, local directory, or Python entry point (`nulz.plugins`). Plugin authors can build and validate plugins standalone against `nulz-studio-sdk` from PyPI.

See [docs/plugins.md](docs/plugins.md) for the complete user and developer guide.

## Documentation

- [Features](docs/features.md) – Reference for telemetry, memory watches, replay, widgets, virtuals, timers, road dyno, ROM editor, live tuning, flashing, diagnostics, MCP, embedded AI agent, and unified updates.
- [Integrations](docs/integrations.md) – Hardware adapters and drivers (Scanmatik 2, `gs_usb`, PCAN, J2534, K-Line, external sensors), diagnostic protocols, external MCP clients, AI CLI discovery, packaging, and SemVer policy.
- [Architecture](docs/architecture.md) – Core/UI separation, concurrency model, PluginHost rollback, and fail-closed safety invariants.
- [Plugins](docs/plugins.md) – Plugin API v1, `nulz-studio-sdk` (`nulz_studio_sdk`), manifest schema, extension registries, catalog auto-updates, and publishing external ECU plugins.

## Versioning policy

`nulz studio` follows strict **v1-series Semantic Versioning 2.0.0**:

- **MAJOR (`2.0.0`)**: Reserved for breaking changes to core workbench contracts (Plugin API, workspace/settings schema, CLI surface, or MCP server contract).
- **MINOR (`1.x.0`)**: Backward-compatible workbench features, new widgets, core protocol enhancements, or additive Plugin API extensions.
- **PATCH (`1.0.x`)**: Bug fixes, performance improvements, and packaging/dependency maintenance.

## Donate

`nulz studio` is developed and maintained independently. If it saves you time on the bench or at the track, you can support ongoing development at [nulz.org/donate](https://nulz.org/donate/?from=studio).

## License

This project is licensed under the
[Functional Source License, Version 1.1, ALv2 Future License (FSL-1.1-ALv2)](LICENSE):

- **You can** use, study, modify, and redistribute the software for personal,
  research, educational, internal business, and commercial tuning/service
  purposes.
- **You can't** make the software (or modifications or derivatives of it)
  available to others in a competing commercial product or service.
- **You must** include a copy of [LICENSE](LICENSE) (or a link to it) and keep
  existing copyright notices when redistributing copies or derivatives.
- **Future Apache-2.0 conversion:** Each version automatically converts to the
  Apache License, Version 2.0 two years after its release date.

Third-party libraries and reference materials remain subject to their respective
terms.

Copyright 2026 Ivan Rudoy
