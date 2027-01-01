# nulz Integrations, Hardware & Operations Guide

This guide covers hardware interfaces and drivers, diagnostic/logging protocols, external MCP client setup, embedded AI CLI configuration, packaging verification, and SemVer release operations.

---

## 1. Hardware Adapters & Drivers

`nulz` abstracts physical vehicle interfaces behind `TransportProvider` implementations in `nulz/transport/`:

| Adapter / Interface | Platforms | Notes & Driver Requirements |
| --- | --- | --- |
| **Scanmatik 2 / 2 Pro (Native USB)** (`provider_id="sm2"`, `nulz-sm2` / `nulz/transport/sm2.py`) | Windows, macOS, Linux | First-class native user-space USB `TransportProvider` (`Sm2Transport` / `Sm2Connection`) over `libusb` via `nulz-sm2` (no Windows J2534 driver required on macOS/Linux). Supports raw CAN / CAN-FD, hardware ISO-TP Flow Control offload, K-Line (`ISO9141` / `ISO14230` with 5-baud and fast init), OBD-II CAN/K-Line pin multiplexer selection, internal 120-ohm CAN termination on pins 6/14, and non-intrusive OBD pin-16 `VBATT` readout. |
| **PEAK PCAN-USB** (`python-can` `pcan`) | Windows, macOS, Linux | **Windows**: Install official PEAK PCAN-Basic driver (`PCANBasic.dll`). **macOS**: Install MacCAN `PCBUSB` library (`libPCBUSB.dylib` in `/usr/local/lib`). **Linux**: Native kernel `peak_usb` SocketCAN or PCAN driver. Verify installation via `nulz --pcan-driver-check`. |
| **J2534 PassThru** (`nulz/transport/j2534.py`) | Windows (64-bit native + bundled 32-bit `nulz-j2534-x86.exe` bridge, dual registry discovery) | Supports Tactrix OpenPort 2.0, Scanmatik SM2 / SM2 Pro, DrewTech Mongoose, and other 32-bit and 64-bit SAE J2534-1 PassThru interfaces for CAN, ISO 15765 (ISO-TP), and ISO 9141 / KWP2000 K-Line. |
| **`gs_usb` / candleLight** (`provider_id="gs_usb"`, native `pyusb` via `nulz-gsusb` / `nulz/transport/gs_usb.py`) | Windows, macOS, Linux | First-class native USB `TransportProvider` (`GsUsbTransport` / `GsUsbConnection`) for Geschwister Schneider / candleLight / CANable / Korlan USB-CAN adapters directly over `pyusb` via [`nulz-org/gs-usb`](https://github.com/nulz-org/gs-usb) (no `python-can` required), with opt-in adaptive Bulk IN frame batching (`GS_CAN_FEATURE_BATCH_RX`) and automatic hardware ISO-TP (`GS_USB_BREQ_ISOTP_INFO`) with transparent software ISO-TP fallback on stock firmware. Both Windows and macOS packaged builds bundle `libusb-1.0` (`libusb_package`) out of the box. On Windows, bind the device to WinUSB via Zadig if required by your firmware. |
| **SocketCAN** (`python-can` `socketcan`) | Linux | Native Linux kernel CAN interfaces (`can0`, `vcan0`, `slcan0`) configured via `ip link set can0 type can bitrate 500000`. |
| **SLCAN** (`python-can` `slcan`) | Windows, macOS, Linux | Serial-line CAN adapters (Lawicel protocol over USB CDC/UART). |
| **Serial K-Line / FTDI** (`nulz/transport/serial_kline.py`) | Windows, macOS, Linux | Direct UART / FTDI VAG-KKL interfaces for legacy ISO 9141, KWP2000, and plugin K-Line protocols (such as opt-in SSM2). |
| **External Sensors** (`nulz/transport/external_sensors.py`) | Windows, macOS, Linux | Concurrent side-channel ingestion for wideband O2 controllers (Innovate MTS serial LC-1/LC-2/LM-2, AEM UEGO serial, AEM X-Series CAN), NMEA-0183 GPS receivers, and custom UDP JSON/KV telemetry streams synchronized onto the master telemetry timeline. |

---

## 2. Diagnostic & Logging Protocols

| Protocol | Location | Capabilities |
| --- | --- | --- |
| **OBD-II (SAE J1979)** | `nulz/protocols/obd2.py` | Standard Modes `01` (live PIDs), `02` (Freeze Frame), `03`/`07`/`0A` (stored/pending/permanent DTCs), `04` (clear DTCs), and `09` (VIN / calibration IDs) over ISO-TP CAN. |
| **UDS (ISO 14229)** | `nulz/protocols/uds.py`, `nulz/plugins/flashers/uds_flash.py` | DiagnosticSessionControl (`0x10`), ECUReset (`0x11`), ClearDiagnosticInformation (`0x14`), ReadDTCInformation (`0x19`), ReadDataByIdentifier (`0x22`), ReadMemoryByAddress (`0x23`), DynamicallyDefineDataIdentifier (`0x2C`), RoutineControl (`0x31`), TesterPresent (`0x3E`), plus programming services SecurityAccess (`0x27`), RequestDownload (`0x34`), TransferData (`0x36`), and RequestTransferExit (`0x37`) in `uds_flash.py`. |
| **K-Line Framing (ISO 14230-2 / ISO 9141-2 / Raw)** | `nulz/protocols/kline.py` | Vendor-agnostic K-Line packet framing, checksum validation, fast/5-baud initialization helpers, and raw bus request/monitor support across Serial K-Line, SM2, and J2534 transports. |
| **DBC CAN Decoding** | `nulz/plugins/dbc_can/` | Standard Vector `.dbc` parser supporting Intel/Motorola byte order, signed/unsigned signals, scale/offset, multiplexed signals, and value tables in both live capture and `.trc`/`candump` replay. |
| **RomRaider `logger.xml`** | `nulz/protocols/logger_xml.py` | Parses standard RomRaider logger parameter definitions, target ECU address overrides, conversion expressions, and switch bitmasks (loadable via **Tools -> Load RomRaider logger.xml...** or auto-loaded via **Settings -> Telemetry**). |
| **Declarative Telemetry & Watches** | `nulz/telemetry/` (`nulz-telemetry`) | Schema-driven `TelemetryDef v1` channel definitions and `DynamicWatchProvider` support for plugin-backed custom live ECU memory watches. |
| **SSM2 (Opt-in Plugin)** | `nulz/plugins/subaru/` | Subaru Select Monitor 2 over CAN or K-Line (`default_enabled = false`; enable in **Tools -> Plugins...**). |
| **External ECU Plugins** | Plugin Catalog / `.zip` | Vehicle-specific diagnostic, broadcast CAN, checksum, and flashing protocols installed cleanly via Plugin API v1. |

---

## 3. External MCP Client Setup

When the local MCP server is enabled in **Tools -> AI Agent -> Agent & MCP Settings...** (or toggled via **Tools -> AI Agent -> MCP Server Running**), `nulz` starts a localhost Streamable HTTP server (`http://127.0.0.1:47821/mcp`) with a per-session bearer token and offers copy-ready setup snippets in **Tools -> AI Agent -> External Agent (MCP)...** (`nulz/mcp/connect_snippets.py`).

### Supported External Clients

- **Claude Desktop** (requires stdio proxy via `--mcp-stdio` in `claude_desktop_config.json`):
  ```json
  {
    "mcpServers": {
      "nulz": {
        "command": "nulz",
        "args": ["--mcp-stdio"],
        "env": {
          "NULZ_MCP_URL": "http://127.0.0.1:47821",
          "NULZ_MCP_TOKEN": "<session-token>"
        }
      }
    }
  }
  ```
- **Claude Code CLI** (Streamable HTTP or stdio):
  ```bash
  claude mcp add --transport http nulz http://127.0.0.1:47821/mcp \
    --header "Authorization: Bearer <session-token>"
  ```
- **Codex CLI / Desktop** (`~/.codex/config.toml` or CLI `-c` overrides):
  ```toml
  [mcp_servers.nulz]
  url = "http://127.0.0.1:47821/mcp"
  http_headers = { Authorization = "Bearer <session-token>" }
  ```
- **Cursor** (`.cursor/mcp.json` or `~/.cursor/mcp.json`), **Antigravity** (`~/.gemini/antigravity-cli/mcp_config.json`), **OpenCode** (`opencode.json`), and **Kimi** (`~/.kimi/mcp.json`): supported over both Streamable HTTP and `--mcp-stdio`.

### MCP Security Notes

- The server binds exclusively to `127.0.0.1` and rejects requests lacking the active session bearer token.
- Any CAN or K-Line bus transmit request (including active K-Line initialization) issued via MCP pauses for explicit operator approval in the `nulz` GUI.
- ROM edits issued via MCP apply in memory only (never auto-written to disk or ECU flash) and respect the configured ROM edit policy (`direct_in_memory` or `confirm`).

---

## 4. Embedded AI Agent CLI Discovery

The embedded AI Chat dock (`nulz/agent/`) delegates model inference to local CLI tools already authenticated on the operator's workstation:

| Engine | Discovery Strategy | Transport Protocol |
| --- | --- | --- |
| **Codex** | Standalone `codex` or a CLI bundled with the desktop app on Windows or macOS | JSON-RPC app-server (`codex_engine.py`) |
| **Claude Code** | `claude` binary in PATH or `~/.local/bin` / npm global | Stream-JSON CLI (`claude_engine.py`) |
| **Antigravity** | `antigravity` / `agy` CLI binary | ACP JSON-RPC (`acp_engine.py`) |
| **Cursor** | `cursor-agent` / `agent` CLI binary | ACP JSON-RPC (`acp_engine.py`, `cursor_context.py`) |
| **OpenCode** | `opencode` CLI binary | ACP JSON-RPC (`acp_engine.py`, `opencode_context.py`) |
| **Kimi** | `kimi` CLI binary | ACP JSON-RPC (`acp_engine.py`) |

Leave the binary path blank for automatic detection. An explicit path takes precedence over the engine environment variable (for example, `CODEX_BIN`) and PATH. Clear an outdated manual path to resume discovery.

On Windows, Studio checks standard installation directories and asks Windows for the current user's registered Codex package to locate `app/resources/codex.exe`. Studio also checks the versioned Claude Code directory in the Claude MSIX profile and the Cursor Agent launchers in `%LOCALAPPDATA%\cursor-agent`. Installing a GUI alone does not guarantee that a CLI is available.

On macOS, Studio checks `/Applications` and `~/Applications`, including one level of subfolders for known app names. For example, `Codex.app/Contents/Resources/codex` works without a separate CLI installation. The application must include a compatible CLI helper.

Custom binary paths, default engine/model selection, reasoning effort parameters, MCP scope (`inherit_harness` vs `dashboard_only`), and CLI tool permissions (`allow_all`, `read_only`, `ask`, `mcp_only`) are configurable in **Tools -> AI Agent -> Agent & MCP Settings...** and inspectable via `nulz/agent/selfcheck.py`.

---

## 5. Packaging, Lockfiles & Release Verification

### Reproducible Hash-Locked Packaging

Desktop builds never resolve unpinned dependencies at build time. Four platform lockfiles are maintained by `nulz/package_locks.py`:

| Target | Requirements | Lockfile | Platform |
| --- | --- | --- | --- |
| `windows` | `nulz/requirements-windows.txt` | `nulz/requirements-windows.lock` | `x86_64-pc-windows-msvc` |
| `macos` | `nulz/requirements-macos.txt` | `nulz/requirements-macos.lock` | `aarch64-apple-darwin` |
| `macos-build` | `nulz/requirements-macos-build.txt` | `nulz/requirements-macos-build.lock` | `aarch64-apple-darwin` |
| `qt-test-linux` | `nulz/requirements-qt.txt` | `nulz/requirements-qt-test-linux.lock` | `x86_64-manylinux_2_34` |

The local workspace SDK package (`packages/nulz-studio-sdk`) is installed separately with `--no-deps` (verified via `uv pip check`) rather than listed in `nulz/requirements-*.lock`.

Commands:
```bash
make locks-check       # Verify all lockfiles match requirements and forbid heavy Qt/plot packages
make locks-write       # Re-resolve all 4 lockfiles with SHA-256 hashes via uv pip compile
make package-macos     # Build, codesign, verify Mach-O closure & smoke-test macOS arm64 .zip
make package-windows   # Build, validate Qt allowlist, smoke-test & compile Windows x64 Inno Setup .exe
make release-complete-macos TAG=vX.Y.Z  # Complete & publish a local-draft release from macOS arm64
```

### CI & Release Automation

- **`.github/workflows/verify.yml`**: Runs on every push and pull request across parallel jobs:
  1. `checks`: `scripts/check_hygiene.py` (version parity, brand ownership, lock checks, zero vendor tails, toolkit-free and SDK AST boundaries), full static analysis, and standalone `nulz-studio-sdk` wheel/sdist tests outside the repository root.
  2. `tests-unit`: Toolkit-free unit and SDK suite (`pytest -n auto tests packages/nulz-studio-sdk/tests`) on Python 3.11.
  3. `tests-qt`: Isolated hash-locked Qt venv + local `nulz-studio-sdk` on `ubuntu-24.04`, running `ty check` across Qt UI/tests, `QT_QPA_PLATFORM=offscreen pytest -q qt_tests`, and `python -m nulz --smoke-test --expect-qpa offscreen`.
  4. `tests-j2534-bridge-windows`: Builds the 32-bit `nulz-j2534-x86.exe` helper on `windows-2025` and runs J2534 transport and Windows packaging tests.
- **`.github/workflows/release-sdk.yml`**: Triggered on `sdk-v*` tags (or manual `workflow_dispatch` dry-runs); builds `nulz-studio-sdk`, verifies the standalone wheel against Python 3.11–3.13 outside the repo root, and publishes to PyPI via OIDC Trusted Publishing (no GitHub Release in `nulz-org/studio`).
- **`.github/workflows/release.yml`**: Triggered on SemVer tags `v*.*.*` or manual `workflow_dispatch` (with `bump` auto-increment `rc`/`patch`/`minor`/`major`, explicit `tag` override, and `macos_runner` selection `macos-26` / `macos-15` / `local-draft`):
  1. `preflight`: Resolves and validates the release SemVer tag fail-fast via `scripts/release_version.py`, then runs hygiene, unit, and offscreen Qt gates.
  2. `package-windows` (`windows-2025`): Builds `nulz-v<ver>-windows-x64-setup.exe`, runs full E2E silent install -> native `windows` and `offscreen` smoke tests -> silent uninstall verification.
  3. `package-macos` (`macos-26` default, `macos-15` selectable, skipped for `local-draft`): Installs SHA-256 verified MacCAN `PCBUSB v0.13`, builds `nulz-v<ver>-macos-arm64.zip`, and verifies `arm64` architecture, Qt plugin allowlist, Mach-O `LC_RPATH` closure, ad-hoc codesign, `--pcan-driver-check`, and `offscreen` smoke test.
  4. `publish-release`: In full CI mode, generates structured Markdown release notes and `SHA256SUMS.txt` via `scripts/release_notes.py` and publishes the GitHub Release idempotently. In `local-draft` mode, stages the Windows x64 installer into a draft GitHub Release (without partial `SHA256SUMS.txt`), to be completed and published atomically from a local macOS arm64 machine via `make release-complete-macos TAG=vX.Y.Z` (`scripts/release_complete_macos.py`).

---

## 6. SemVer v1 Release Policy

`nulz` begins at **`1.0.0`** under strict Semantic Versioning 2.0.0:

- **MAJOR (`2.0.0`)**: Breaking changes to `PLUGIN_API_VERSION`, workspace/settings formats, CLI flags, or MCP protocol/tool contracts.
- **MINOR (`1.x.0`)**: New workbench features, widgets, core protocol support, or backward-compatible Plugin API additions.
- **PATCH (`1.0.x`)**: Bug fixes, performance improvements, and packaging/security updates.
- **Pre-releases (`1.x.y-rc.1`)**: Published as GitHub Pre-releases. Prerelease builds default to the `prerelease` update channel unless explicitly switched to `stable`; stable builds receive pre-releases only when opted into `prerelease` in **Settings -> Updates**.
- **Platform plugins**: Versioned independently in their own repositories; ECU protocol or flasher updates never force a core `nulz` MAJOR bump.
