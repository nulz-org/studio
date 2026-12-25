<div align="center">

<img src="docs/assets/logo.svg" width="96" alt="nulz studio logo" />

# nulz studio

**Fair-source universal ECU tuning software for ROM calibration, live telemetry, flashing, and log analysis.**
Edit multi-ROM calibrations side by side, stream and replay vehicle bus data, analyze pulls, and flash ECUs from one desktop workspace.

<br>

<img src="docs/assets/demo.gif" alt="nulz studio showing multi-ROM calibration with 3D surface viewer and live cell tracker, WOT log replay analysis, virtual road dyno, and embedded AI assistant" width="100%" />

</div>

> [!WARNING]
> This is a personal research project.
> Use it at your own risk. Bad calibrations, CAN transmits, or interrupted ECU
> flashes can brick a control unit, damage the engine, or make a vehicle unsafe
> to drive. Keep verified stock backups and validate changes on a bench before
> road use.

**Contents:** [At a glance](#at-a-glance) · [Features](#features) · [Architecture & safety](#architecture--safety) · [Quick start](#quick-start) · [Plugin ecosystem](#plugin-ecosystem) · [Documentation](#documentation) · [Versioning policy](#versioning-policy) · [License](#license)

## At a glance

```text
Problem  ECU tuning usually splits across separate loggers, ROM editors, flashers,
         and vendor-locked tools that do not share definitions, sessions, or workflows.

nulz     Brings multi-ROM calibration, live telemetry, log replay, performance analysis,
         and ECU flashing into one vendor-neutral desktop app with a plugin ecosystem
         for platform-specific ECUs and a local MCP server.

Setup    Download the installer for Windows or macOS from GitHub Releases and launch
         the built-in demo mode to explore the workspace without hardware.
```

## Features

| | |
| --- | --- |
| **Universal multi-ROM editor** | Open and edit multiple ROM binaries side by side using RomRaider XML or native `nulz` JSON definitions with mirror-group parity, cross-ROM diff & cell copy, undo/redo, plugin checksum recalculation, and live telemetry cell tracker overlay |
| **Live telemetry & replay** | Multi-adapter CAN / ISO-TP / J2534 / K-Line / external sensor acquisition plus frame-accurate replay of `.mlg` (MLVLG v2), `.trc` (PEAK TRC v1.1/v2.0), SocketCAN `candump`, and `.csv` logs with gap-aware scrubbing, A/B loops, and excerpt export |
| **Customizable workbench UI** | Responsive drag-and-drop grid canvas with 8 telemetry widgets (`Number`, `Scale`, `Time Plot`, `Channel Table`, `Combined Bars`, `Accel Timers`, `Road Dyno`, `Note`), 3 ROM widgets (`2D`, `3D`, `Params`), multi-tab layouts, and Dark/Day themes |
| **Analytics & virtuals** | Virtual channels (`fx:*` expressions with stateful filters, derivatives, integrals, and moving windows), deterministic event detection, manual markers, GPS/speed acceleration timers (`0-100`, `100-200`, `1/4 mi`), and SAE J1349 / DIN 70020 road dyno |
| **Fail-closed flashing & diagnostics** | Guided ECU flashing with mandatory preflight checks (battery voltage, ROM size, checksums, typed confirmation token, pre-write backup, post-write verification), generic UDS (ISO 14229) flasher, DTC Manager, and ECU Tools / LTV reader |
| **Plugin ecosystem & catalog** | Versioned Plugin API v1.0, opt-in built-in platform plugins, and a 1-click **Plugin Catalog & Auto-Update** manager for external GitHub-hosted ECU packs such as [`nulz-org/vq`](https://github.com/nulz-org/vq) |
| **Local MCP server & embedded AI** | Local MCP server exposing 40+ read/write/correlate/CAN tools with CAN TX confirmation gates, plus an embedded chat dock supporting 6 local CLI coding agents with a visual UI Element Picker |

## Architecture & safety

- **Zero vendor lock-in in core**: Core modules implement open automotive standards (OBD-II, UDS, DBC, ISO-TP, RomRaider XML/logger XML, MLVLG v2, PEAK TRC, Candump, CSV). Platform-specific ECU protocols, checksums, flashers, presets, and DTC catalogs live in plugins.
- **Fail-closed safety boundaries**:
  - Any MCP-initiated CAN transmit requires explicit operator confirmation in the desktop UI.
  - ECU flashing enforces preflight validation, automatic pre-write backup, and readback verification before declaring completion.

See [docs/architecture.md](docs/architecture.md) for the full design specification.

## Quick start

### 1. Prebuilt releases

Download the latest release from [GitHub Releases](https://github.com/nulz-org/studio/releases):

- **Windows**: `nulz-v<version>-windows-x64-setup.exe`
- **macOS**: `nulz-v<version>-macos-arm64.zip`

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
make locks-check  # Verify all nulz/requirements-*.lock files
```

## Plugin ecosystem

`nulz studio` separates universal tooling from vehicle- or ECU-specific knowledge:

1. **Core Workbench (`core.workbench`)**: Built-in transports (`python-can`, J2534, Serial K-Line, External Sensors), open protocols (OBD-II, UDS, DBC), log formats (MLVLG v2, PEAK TRC, Candump, CSV), ROM formats (RomRaider XML, `nulz` JSON), and generic UDS flashing.
2. **Built-in Opt-in Plugins**: Shipped alongside core with `default_enabled = false` so the default workspace remains uncluttered (for example, the `subaru` plugin providing SSM2, 16-bit/32-bit Denso checksums, DTC catalog, and road dyno preset). Enable or disable at any time in **Tools -> Plugins...**.
3. **External Plugin Catalog & Auto-Update**: Official and community ECU platform plugins hosted in independent GitHub repositories are listed in the built-in plugin catalog and can be installed, enabled, and updated in one click from the Plugins dialog, or loaded manually from a `.zip` archive, local directory, or Python entry point (`nulz.plugins`).

See [docs/plugins.md](docs/plugins.md) for the complete user and developer guide.

## Documentation

- [Architecture](docs/architecture.md) – Core/UI separation, concurrency model, PluginHost rollback, and fail-closed safety invariants.
- [Features](docs/features.md) – Reference for telemetry, replay, widgets, virtuals, timers, road dyno, ROM editor, flashing, diagnostics, MCP, and embedded AI agent.
- [Plugins](docs/plugins.md) – Plugin API v1.0, `nulz-studio-sdk` (`nulz_studio_sdk`), manifest schema, extension registries, catalog auto-updates, and publishing external ECU plugins.
- [Integrations](docs/integrations.md) – Hardware adapters and drivers, diagnostic protocols, external MCP clients, AI CLI discovery, packaging, and SemVer policy.

## Versioning policy

`nulz studio` follows strict **v1-series Semantic Versioning 2.0.0**:

- **MAJOR (`2.0.0`)**: Reserved for breaking changes to core workbench contracts (Plugin API, workspace/settings schema, CLI surface, or MCP server contract).
- **MINOR (`1.x.0`)**: Backward-compatible workbench features, new widgets, core protocol enhancements, or additive Plugin API extensions.
- **PATCH (`1.0.x`)**: Bug fixes, performance improvements, and packaging/dependency maintenance.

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
