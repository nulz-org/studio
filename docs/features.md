# nulz Feature Reference

This document provides a complete reference of every subsystem shipped in `nulz` v1.0.0.

---

## 1. Live Telemetry & Multi-Format Replay

### Live Acquisition

- **Multi-transport connection**: Connect to PEAK PCAN-USB, J2534 PassThru adapters, `gs_usb`/candleLight adapters, SocketCAN, SLCAN, Serial K-Line, or external USB/serial/UDP sensors (wideband O2 controllers, NMEA GPS receivers).
- **Multi-protocol decoding**: Decode standard OBD-II (SAE J1979), UDS (ISO 14229) SID `0x22` ReadDataByIdentifier, RomRaider `logger.xml` definitions, custom CAN `.dbc` databases (via built-in `dbc_can` plugin), and plugin-provided protocols (such as opt-in SSM2 or external ECU packs).
- **Listen-only protection**: Launch with `--listen-only` or select passive capture modes when monitoring live vehicle buses without transmitting ACKs or diagnostic requests.
- **Demo mode**: Launch `nulz --demo` to explore all widgets, virtuals, events, timers, road dyno, and MCP tools with a deterministic synthetic multi-channel signal generator and zero hardware.

### Recording & Crash Recovery

- **Native MLVLG v2 (`.mlg`) recording**: Streams live telemetry into binary MLVLG v2 files with embedded channel metadata, units, and manual marker blocks (`type 1`).
- **Crash recovery CLI**: Recover valid prefixes from interrupted captures without launching the GUI:
  ```bash
  nulz --recover-recording broken.mlg --recovery-output recovered.mlg
  ```
- **Raw bus logging**: Capture and inspect raw CAN frames alongside decoded channels (`nulz/raw_bus.py`, `nulz/raw_log.py`).

### Multi-Format Log Replay

`nulz` replays logs natively with unified timeline scrubbing, variable playback speed (`0.1x` to `10x`), single-step frame advance, A/B loop regions, and excerpt export:

- **MLVLG v2 (`.mlg`)** – Full binary reader/writer with embedded manual markers.
- **PEAK TRC (`.trc` v1.1 / v2.0)** – Replays recorded CAN bus captures through active DBC or plugin CAN frame decoders.
- **SocketCAN `candump` (`.log`)** – Replays standard Linux `candump` captures through active CAN decoders.
- **CSV (`.csv`)** – Flexible delimited log reader and exporter supporting standard timestamps, multi-unit headers, and RomRaider/MegaLogViewer style exports.
- **Loop excerpt export**: Export any selected `[A, B]` time window to a standalone `.mlg` or `.csv` slice (`Export Loop Dialog`).

---

## 2. Telemetry & Calibration Widgets

The central workspace uses a **responsive grid canvas** (`nulz/qt_ui/grid.py`, 28..112 columns with push-down/swap layout solving) supporting multiple named tabs, drag-and-drop placement, edge/corner resizing, per-widget color/alert thresholds, and preset save/restore.

### 8 Built-in Telemetry Widgets

| Widget | Purpose |
| --- | --- |
| **Number Card** (`instrument`) | High-contrast digital readout with live value, unit conversion, configurable warning/critical threshold highlights, min/max badges, and optional sparkline. |
| **Linear Scale / Gauge** (`scale`) | Linear bar-scale gauge with configurable range, warning zones, and peak-hold indicator. |
| **Combined Bars** (`bars`) | Compact horizontal or vertical bar group for comparing related channels (such as per-bank trims, AFRs, or phasers) side by side. |
| **Time Plot** (`plot`) | Multi-series time-domain oscilloscope with auto/manual Y scaling, shared crosshair cursor, gap rendering (`GAP_THRESHOLD_SECONDS`), event marker overlays, A/B loop shading, and bucketed min/max decimation. |
| **Channel Table** (`table`) | Dense tabular monitor displaying live value, window min/mean/max statistics, unit, and source metadata across selected channels. |
| **Acceleration Timers** (`timers`) | Live and replay split-time tracker with automatic run arming, start/finish trigger gates, and run history comparison. |
| **Road Dyno** (`road_dyno`) | Real-time and replay wheel/crank power and torque curve estimation from vehicle speed, RPM, gear ratios, and aerodynamic/rolling resistance parameters. |
| **Note Card** (`note`) | Markdown/plain-text note card for documenting calibration notes, test conditions, or checklists directly inside a workspace tab. |

### 3 Built-in ROM Calibration Widgets

| Widget | Purpose |
| --- | --- |
| **2D Curve Card** (`rom2d`) | Interactive 2D table editor with synchronized numeric grid and draggable curve plot, live operating-point cursor, and diff overlay. |
| **3D Surface / Heatmap Card** (`rom3d`) | Color-mapped 3D table editor supporting multi-cell rectangular selection, keyboard arithmetic (`+`, `-`, `*`, `=`, linear/bilinear interpolation, smoothing), mirror parity indicators, and live telemetry cell hit tracking. |
| **Parameters / Switches Card** (`romparams`) | Grouped scalar parameters, bitflag switches, and 1D calibration constants with engineering units and inline help popovers. |

---

## 3. AST Virtual Channels (`fx:*`)

`nulz/virtuals.py` provides a sandboxed Python-AST math engine for defining derived telemetry channels without `eval()` or unsafe code execution:

- **Namespace**: Virtual channels are referenced as `fx:<channel_id>` across all widgets, plots, event rules, timers, and MCP tools.
- **Expression capabilities**:
  - Arithmetic, comparisons, boolean logic, ternary conditionals (`a if cond else b`), and safe math functions (`abs`, `min`, `max`, `clamp`, `sqrt`, `pow`, `log`, `log10`, `exp`, `sin`, `cos`, `tan`, `atan2`, `round`, `floor`, `ceil`).
  - Stateful signal operators: `ema(x, alpha)`, `sma(x, n)`, `deriv(x)`, `integ(x)`, `prev(x)`, `delta(x)`, `min_so_far(x)`, `max_so_far(x)`, `hold(x, cond)`.
  - Built-in unit conversion helpers and missing-value (`None` / `NaN`) propagation.
- **Dependency graph**: Detects cyclic dependencies at validation time and evaluates virtuals in strict topological order on every incoming telemetry tick or replay seek.

---

## 4. Event Detection & Manual Markers

`nulz/events.py` tracks both automatic threshold/transition events and operator annotations:

- **Manual Markers**: Press the marker shortcut during live capture (embedded directly into `.mlg` as MLVLG v2 type-1 blocks) or during replay (persisted lazily to a `<stem>.events.json` sidecar so original log files stay byte-identical and immutable).
- **Deterministic Event Rules**: Core and plugins register `EventRule` detectors (such as knock activity, boost/load spikes, mode transitions, or custom channel conditions) with debounce/hysteresis and severity classification.
- **Navigation**: The Events dock and Time Plot header markers allow instant one-click jumping across every detected event or manual note in long logs.

---

## 5. Acceleration Timers & Road Dyno

### Acceleration Timers (`nulz/acceleration.py`)

- Built-in and custom speed/distance splits: `0-60 mph`, `0-100 km/h`, `100-200 km/h`, `60-130 mph`, `1/8 mi`, `1/4 mi`, and user-defined speed bands.
- Uses sub-sample linear interpolation between adjacent speed samples for repeatable split resolution, with optional rollout subtraction and run-to-run overlay comparison.

### Road Dyno (`nulz/road_dyno.py`)

- Computes wheel horsepower/kilowatts and torque curves across full-throttle pulls using vehicle mass, drag coefficient (`Cd`), frontal area, rolling resistance (`Crr`), gear ratio, final drive, tire diameter, and optional atmospheric correction (**SAE J1349** or **DIN 70020**).
- Supports configurable smoothing windows, pull auto-segmentation, multi-run overlays (before/after calibration comparisons), and plugin-contributed vehicle profiles (`DynoPresetRegistry`).

---

## 6. Universal Multi-ROM Calibration Editor

`nulz/rom/` provides a complete multi-ROM calibration environment:

- **Definition Formats**:
  - **RomRaider XML** (`romraider_xml.py`): Full inheritance tree resolution (`base` -> child definitions), scaling expressions, storage types (`uint8`/`int8`/`uint16`/`int16`/`uint32`/`int32`/`float`), endianness, and static/dynamic axes.
  - **Native `nulz` JSON** (`providers.py`): Fast schema-validated JSON definitions with categories, descriptions, mirror groups, and checksum metadata.
  - **Custom Plugin Formats**: Additional formats register cleanly via `RomFormatProvider`.
- **Multi-ROM Workflows**:
  - Open multiple ROM binaries simultaneously; designate any open ROM as the **Compare / Reference ROM**.
  - **Cross-ROM Diff & Copy**: Inspect absolute or percentage deltas per cell in 2D/3D tables and selectively copy regions or full tables between open ROMs.
  - **Mirror-Group Parity**: Linked mirror tables stay synchronized automatically during edits and undo/redo operations.
  - **Undo / Redo & Dirty Tracking**: Full transaction stack with exact byte-diff inspection before saving.
- **Live Telemetry Cell Tracker (`nulz/rom/tracker.py`)**:
  - Maps live or replayed telemetry channels onto 2D/3D table X/Y axes (including plugin-contributed `AxisBindingRule` scale expressions and `LogParamAliasRegistry` channel aliases).
  - Highlights active cells in real time with dwell heatmaps and per-cell sample statistics (mean/min/max/count of a tracked metric such as AFR error or knock retard).
- **Checksums (`nulz/rom/checksums.py`)**:
  - Automatic verification on open and recalculation on save through `ChecksumRegistry` (populated by core and enabled ECU plugins).

---

## 7. Fail-Closed ECU Flasher & Diagnostics

### ECU Flasher (`nulz/flashing/`)

- **Operations**: `read` (dump ECU flash to file), `verify` (check ECU memory against a local ROM), `compare` (byte-level and erase-block diff report), `write` (block-differential or full write), and `recovery` (bootloader recovery where supported by the provider).
- **Generic UDS Flasher**: Built-in ISO 14229 UDS flasher (`nulz/plugins/flashers/uds_flash.py`) supporting session control, security access hooks, RequestDownload, TransferData, RequestTransferExit, and RoutineControl verification.
- **Declarative Provider Extensions**: Plugins extend `FlashCapabilities` with custom EEPROM read/write support, ECU reboot commands, protected memory regions, and custom erase block maps.
- **Built-in Flash Simulator**: Deterministic in-memory `FlashSimulator` (`nulz/flashing/simulator.py`) enables safe testing of the entire preflight/backup/erase/write/verify flow without physical hardware.

### Diagnostics & ECU Tools

- **DTC Manager (`dtc_manager_dialog.py`)**: Read stored, pending, and permanent Diagnostic Trouble Codes across OBD-II, UDS, or plugin protocols; resolve descriptions from core + plugin DTC catalogs; clear DTCs with explicit confirmation.
- **ECU Tools (`ecu_tools_dialog.py`)**: Inspect ECU identification strings, calibration IDs, readiness monitors, and Learning Table Values (LTV) / fuel trim snapshots where supported by the active protocol.

---

## 8. Local MCP Server

`nulz/mcp/` embeds an **MCP (Model Context Protocol)** server directly inside the workbench so external AI assistants and automation scripts can inspect live/replayed telemetry, correlate logs with ROM tables, edit in-memory ROM calibrations, and request confirmed CAN diagnostics:

- **Transports**:
  - **Streamable HTTP**: `http://127.0.0.1:<port>/mcp` (default port `47821`) secured by a per-session random bearer token.
  - **Stdio Proxy**: `nulz --mcp-stdio` forwards JSON-RPC over stdin/stdout to the running local HTTP MCP server for clients that require stdio (such as Claude Desktop).
- **Tool Families (40+ tools)**:
  - **Read tools (`tools_read.py`)**: Workbench status, active channels, live snapshot, time-series window statistics, replay state/seek metadata, events/markers, virtual channel definitions, open ROM list, table schemas/values, checksum status, DTC list, and plugin inventory.
  - **Write tools (`tools_write.py`)**: Workspace/tab/widget layout mutations, virtual channel creation, replay seek/loop control, manual marker creation, and policy-gated in-memory ROM table cell edits (honoring `direct_in_memory` vs `confirm` policy).
  - **Correlation tools (`tools_correlate.py`)**: Map replay/live telemetry operating regions onto ROM 2D/3D table cells, compute per-cell statistics, and identify high-error or knock-active calibration zones.
  - **CAN tools (`tools_can.py`)**: Read raw CAN bus summaries/filters and submit **operator-confirmed** single or diagnostic CAN transmit requests.
  - **Chat tools (`tools_chat.py`)**: Session context inspection, UI element references, and structured user clarification prompts.
- **Plugin MCP Extensions**: Plugins may register read-only companion MCP servers and domain-specific prompt fragments via `McpExtensionProvider`.

---

## 9. Embedded AI Chat Agent

`nulz/agent/` and `nulz/qt_ui/agent/` integrate a native side-dock AI assistant powered by the operator's own locally installed CLI coding agents (no vendor cloud lock-in or hardcoded API keys):

- **6 Supported Local CLI Engines**:
  - **Codex** (`codex_engine.py`)
  - **Claude Code** (`claude_engine.py`)
  - **Antigravity** (`acp_engine.py`)
  - **Cursor** (`acp_engine.py` + `cursor_context.py`)
  - **OpenCode** (`acp_engine.py` + `opencode_context.py`)
  - **Kimi** (`acp_engine.py`)
- **Automatic CLI & Model Discovery (`cli_discovery.py`)**: Detects installed binaries across PATH and standard installation directories, discovers available models and effort/thinking parameters, and tracks live context-window token usage.
- **Visual UI Element Picker**: Click any channel, widget, ROM table, ROM cell selection, replay time range, event marker, or screenshot inside `nulz` to attach structured context directly into a chat turn.
- **Session Persistence & Agreements**: Conversations persist locally in SQLite (`session_store.py`) with revocable session agreements controlling tool policy (`allow_all`, `read_only`, `ask`, `mcp_only`), MCP scope (`inherit_harness`, `dashboard_only`), and ROM edit policy (`direct_in_memory`, `confirm`).
