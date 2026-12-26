# nulz Feature Reference

This document provides a complete reference of every subsystem shipped in `nulz` v1.0.0.

---

## 1. Live Telemetry & Multi-Format Replay

### Live Acquisition & Custom Memory Watches

- **Multi-transport connection**: Connect to native Scanmatik 2 / 2 Pro (`nulz-sm2`), native `gs_usb` / candleLight (`nulz-gsusb` with adaptive Bulk IN frame batching and automatic hardware ISO-TP), PEAK PCAN-USB, Windows J2534 PassThru adapters (64-bit native + bundled 32-bit bridge), SocketCAN, SLCAN, Serial K-Line, or external USB/serial/CAN/UDP sensors (Innovate MTS, AEM UEGO Serial, AEM X-Series CAN wideband O2 controllers, NMEA-0183 GPS receivers, and generic UDP JSON/KV feeds).
- **Multi-protocol decoding & memory watches**: Decode standard OBD-II (SAE J1979), UDS (ISO 14229-1) SID `0x22` ReadDataByIdentifier, RomRaider `logger.xml` definitions, custom CAN `.dbc` databases (via built-in `dbc_can` plugin), declarative `TelemetryDef v1` schemas, custom live memory watches (`DynamicWatchProvider`), and plugin-provided protocols (such as opt-in `subaru` SSM2 or external ECU packs).
- **Passive CAN (listen-only) protection**: Launch with `--listen-only` or toggle **Passive CAN Mode (Listen-Only)** when monitoring live vehicle buses without transmitting ACKs or diagnostic requests.
- **Demo mode**: Launch `nulz --demo` (or `--demo-source <universal|plugin_id>`) to explore all widgets, virtuals, events, timers, road dyno, and MCP tools with a deterministic synthetic multi-channel signal generator or plugin `DemoSourceProvider` and zero hardware.

### Recording & Crash Recovery

- **Native MLVLG v2 (`.mlg`) recording**: Streams live telemetry into binary MLVLG v2 files with embedded channel metadata, units, and manual marker blocks (`type 1`).
- **CSV & paired raw CAN recording**: Record telemetry directly to `.csv` (`Record CSV Log...`) and optionally pair a synchronized raw CAN `.trc` trace (`Pair Raw CAN Trace (TRC)`) alongside live sessions.
- **Crash recovery CLI**: Recover valid prefixes from interrupted MLVLG captures without launching the GUI:
  ```bash
  nulz --recover-recording broken.mlg --recovery-output recovered.mlg
  ```
- **Raw bus logging**: Capture and inspect raw CAN frames alongside decoded channels (`nulz/raw_bus.py`, `nulz/raw_log.py`).

### Multi-Format Log Replay

`nulz` replays logs natively with unified timeline scrubbing, variable playback speed (`0.1x` to `10x`), single-step frame advance, A/B loop regions, and excerpt export:

- **MLVLG v2 (`.mlg`)** – Full binary reader/writer with embedded manual markers.
- **PEAK TRC (`.trc` v1.1 / v2.0)** – Replays recorded CAN bus captures through active DBC or plugin CAN frame decoders.
- **SocketCAN `candump` (`.log`)** – Replays standard Linux `candump` captures through active CAN decoders.
- **CSV / TSV (`.csv`, `.tsv`)** – Flexible delimited log reader and exporter supporting standard timestamps, multi-unit headers, and RomRaider/MegaLogViewer style exports.
- **Loop excerpt export**: Export any selected `[A, B]` time window to a standalone `.mlg` or `.csv` slice (`Export Loop Dialog`).

---

## 2. Telemetry & Calibration Widgets

The central workspace uses a **responsive grid canvas** (`nulz/qt_ui/grid.py`, 28..112 columns with push-down/swap layout solving) supporting multiple named tabs, drag-and-drop placement, edge/corner resizing, saved and importable/exportable workspace sessions, IDE-style pinnable / auto-hide side docks (Channel Catalog, ROM Calibration Tree, AI Chat, and plugin docks), Dark / Daylight themes, UI scaling, Metric / Imperial display unit switching, per-widget color/alert rules (threshold `<`/`<=`/`>`/`>=`, range `between`/`outside`, equality `==`/`!=`, and `ANY`/`ALL` match mode), and customizable OS or synthesized audio cues (`nulz/audio.py`).

### 8 Built-in Telemetry Widgets

| Widget | Purpose |
| --- | --- |
| **Number Card** (`instrument`) | High-contrast digital readout with live value, unit conversion, configurable warning/critical threshold and range alerts, min/max badges, and optional sparkline. |
| **Linear Scale / Gauge** (`scale`) | Linear bar-scale gauge with configurable range, warning zones, and peak-hold indicator. |
| **Combined Bars** (`bars`) | Compact horizontal or vertical bar group for comparing related channels (such as per-bank trims, AFRs, or phasers) side by side. |
| **Time Plot** (`plot`) | Multi-series time-domain oscilloscope with auto/manual Y scaling, shared crosshair cursor, gap rendering (`GAP_THRESHOLD_SECONDS`), event marker overlays, A/B loop shading, and bucketed min/max decimation. |
| **Channel Table** (`table`) | Dense tabular monitor displaying live value, window min/mean/max statistics, unit, and source metadata across selected channels. |
| **Acceleration Timers** (`timers`) | Live and replay split-time tracker with automatic run arming, start/finish trigger gates, and run history comparison. |
| **Road Dyno** (`road_dyno`) | Real-time and replay wheel/crank power and torque curve estimation from vehicle speed, RPM, gear ratios, and aerodynamic/rolling resistance parameters, with baseline pull overlays. |
| **Note Card** (`note`) | Markdown/plain-text note card for documenting calibration notes, test conditions, or checklists directly inside a workspace tab. |

### 3 Built-in ROM Calibration Widgets

| Widget | Purpose |
| --- | --- |
| **2D Curve Card** (`rom2d`) | Interactive 2D table editor with synchronized numeric grid and draggable curve plot, live operating-point cursor, and compare/diff overlay. |
| **3D Surface / Heatmap Card** (`rom3d`) | Interactive 3D surface viewer and color-mapped heatmap table supporting multi-cell rectangular selection, keyboard arithmetic (`+`, `-`, `*`, `=`, linear/bilinear interpolation, smoothing), mirror parity badges, live RAM sync badges, and live telemetry cell tracking (crosshairs, snake trail, hits, and log averages). |
| **Parameters / Switches Card** (`romparams`) | Grouped scalar parameters, single- and multi-segment switches, bitwise flag switches, and 1D calibration constants with engineering units and inline help popovers. |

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
- **Navigation**: The Events dialog and Time Plot header markers allow instant one-click jumping across every detected event or manual note in long logs.

---

## 5. Acceleration Timers & Road Dyno

### Acceleration Timers (`nulz/acceleration.py`)

- Built-in and custom speed/distance splits: `0-60 mph`, `0-100 km/h`, `100-200 km/h`, `60-130 mph`, `1/8 mi`, `1/4 mi`, and user-defined speed bands.
- Uses sub-sample linear interpolation between adjacent speed samples for repeatable split resolution, with optional rollout subtraction and run-to-run overlay comparison.

### Road Dyno (`nulz/road_dyno.py`)

- Computes wheel horsepower/kilowatts and torque curves across full-throttle pulls using vehicle mass, drag coefficient (`Cd`), frontal area, rolling resistance (`Crr`), gear ratio, final drive, tire diameter, and optional atmospheric correction (**SAE J1349** or **DIN 70020**).
- Supports configurable smoothing windows, pull auto-segmentation, multi-run baseline overlays (before/after calibration comparisons), Metric/Imperial units (`kW`/`Nm` or `HP`/`lb-ft`), and plugin-contributed vehicle profiles (`DynoPresetRegistry`).

---

## 6. Universal Multi-ROM Calibration Editor

`nulz/rom/` provides a complete multi-ROM calibration environment:

- **Definition Formats & Definition Manager**:
  - **Native `nulz` JSON & `sharded-v1` packs** (`providers.py`, `def_sharded.py`): Schema-validated single-file JSON or sharded directory/`.zip` definition packs with categories, descriptions, mirror groups, supersession maps, and checksum metadata.
  - **RomRaider XML** (`romraider_xml.py`): Full inheritance tree resolution (`base` -> child definitions), scaling expressions, storage types (`uint8`/`int8`/`uint16`/`int16`/`uint32`/`int32`/`float`), endianness, and static/dynamic axes.
  - **Plugin Auto-Discovery & Custom Formats**: Plugins register bundled definition packs automatically and can contribute additional formats via `RomFormatProvider`; loaded packs and origins are inspectable in **ROM -> Definition Manager...**.
- **Multi-ROM Workflows**:
  - Open multiple ROM binaries simultaneously; designate any open or external ROM as the **Compare / Reference ROM**.
  - **Compare Views, Diff Summary & Copy**: Switch tables between `Current`, `Compare`, `Delta`, and `% Diff` views, inspect full table/byte diffs in **ROM Diff Summary**, and selectively copy regions or full tables between open ROMs.
  - **Mirror-Group Parity & Multi-Segment Switches**: Linked mirror tables stay synchronized automatically across edits and undo/redo; `Switch` tables support multi-segment byte patches alongside `BitwiseSwitch` bitflag editors.
  - **Undo / Redo & Dirty Tracking**: Full transaction stack with exact byte-diff inspection and one-click revert to stock before saving.
- **Checksums (`nulz/rom/checksums.py`)**:
  - Automatic verification on open and recalculation on save through `ChecksumRegistry` (populated by core and enabled ECU plugins).

### Live Telemetry Cell Tracker

`nulz/rom/tracker.py` bridges live or replayed telemetry directly onto open 2D and 3D calibration tables:

- Maps telemetry channels onto table X/Y axes (including plugin-contributed `AxisBindingRule` scale expressions and `LogParamAliasRegistry` channel aliases).
- Renders real-time operating-point crosshairs, recent path snake trails, cell dwell hit counts, and per-cell logged channel averages/min/max (such as AFR error or knock retard).

---

## 7. Live Tuning (Real-Time RAM Editing)

`nulz/rom/live_tuning.py` and `nulz/qt_ui/rom/plugin_live.py` provide a vendor-neutral real-time calibration workflow backed by platform plugins implementing `LiveTuningProvider`:

- **Live Edit Arming & Status**: Enable or disable **Live Edit** directly from the ROM menu or top-bar status pill while connected to a running vehicle, with live RAM allocation/resource usage visibility.
- **Per-Card RAM Sync Badges**: 2D, 3D, and Parameters cards display real-time sync state comparing ECU RAM edits against the underlying flash calibration.
- **Verification & Recovery Controls**:
  - **Verify RAM Readback**: Confirms that ECU RAM contents match the workbench state.
  - **Revert RAM to Flash**: Restores ECU RAM back to flash calibration values.
  - **Reconnect Sync**: Reconciles active RAM allocations after a bus reconnect.
  - **Commit Changes to Flash...**: Transfers live-tuned edits straight into the ROM session and hands off to the ECU Flasher for permanent flashing.

---

## 8. Fail-Closed ECU Flasher & Diagnostics

### ECU Flasher

`nulz/flashing/` and `nulz/qt_ui/dialogs/flash_dialog.py` provide a compact, fail-closed ECU programming workflow:

- **Operations**: `read` (dump ECU flash with structured readback filenames), `verify` (check ECU memory against a local ROM), `compare` (byte-level and erase-block diff report), `write` (block-differential or full write ignoring protected prefix bytes), `recovery` (bootloader recovery where supported), ECU reboot, and optional Serial EEPROM read/write where declared by the provider.
- **Preflight & Safety Gates**: Live ECU identity probe, live battery voltage (`VBAT`) badge, instant local ROM audit (image size, checksums, ROM ID, and one-click checksum recalculation), advisory cross-flash / supersession confirmation (requiring `full` write mode on ROM ID mismatch), typed confirmation token, automatic pre-write backup, post-write verification, transfer rate/ETA telemetry, and active live-bus conflict detection.
- **Generic UDS Flasher**: Built-in ISO 14229-1 UDS flasher (`nulz/plugins/flashers/uds_flash.py`) supporting session control, security access hooks, RequestDownload, TransferData, RequestTransferExit, and RoutineControl verification.
- **Built-in Flash Simulator**: Deterministic in-memory `FlashSimulator` (`nulz/flashing/simulator.py`) enables safe testing of the entire preflight/backup/erase/write/verify flow without physical hardware.

### Multi-Module Diagnostics & ECU Tools

- **Autonomous DTC Manager (`dtc_manager_dialog.py`)**: Scan a single module or all compatible vehicle modules via built-in OBD-II and plugin `DiagnosticTargetSpec` targets (across CAN, ISO-TP, or K-Line); read stored, pending, and permanent DTCs; inspect Freeze Frame snapshots; resolve descriptions from core SAE J2012, plugin catalogs, RomRaider `logger.xml`, and loaded ROM definitions; clear DTCs with explicit confirmation.
- **ECU Tools (`ecu_tools_dialog.py`)**: Read ECU identification strings (VIN, Calibration ID / CVN, ECU ID, Part Number), inspect Learning Table Values (LTV) grids and fuel trim snapshots, and execute operator-confirmed ECU Reset / Learned Value Reset.

---

## 9. Local MCP Server

`nulz/mcp/` embeds an **MCP (Model Context Protocol)** server directly inside the workbench so external AI assistants and automation scripts can inspect live/replayed telemetry, correlate logs with ROM tables, edit in-memory ROM calibrations, run diagnostics, and request confirmed CAN transmits:

- **Transports**:
  - **Streamable HTTP**: `http://127.0.0.1:<port>/mcp` (default port `47821`) secured by a per-session random bearer token.
  - **Stdio Proxy**: `nulz --mcp-stdio` forwards JSON-RPC over stdin/stdout to the running local HTTP MCP server for clients that require stdio (such as Claude Desktop).
- **Tool Families (41 workbench tools + 4 chat tools)**:
  - **Read tools (`tools_read.py`)**: Workbench status, active channels, protocol info, live snapshot, time-series queries and statistics, acceleration runs, replay recordings/events, raw CAN bus monitor, virtual channel definitions, open ROM info, table listings/values, ROM diffs, and live tracker state.
  - **Write tools (`tools_write.py`)**: Workspace/tab/widget/preset mutations, UI settings, workbench screenshot capture (`capture_workbench_image`), virtual channel validation/management, replay/recording/marker/excerpt controls, and policy-gated in-memory ROM session and table cell edits (honoring `direct_in_memory` vs `confirm` policy).
  - **Correlation tools (`tools_correlate.py`)**: Map replay/live telemetry operating regions onto ROM 2D/3D table cells (`correlate_replay_with_rom_table`) to compute per-cell statistics and identify high-error or knock-active calibration zones.
  - **CAN tools (`tools_can.py`)**: Adapter discovery, connection control, and **operator-confirmed** CAN transmit requests (`send_can_frames`).
  - **Diagnostics tools (`tools_diagnostics.py`)**: List diagnostic module targets (`list_diagnostic_targets`), read DTCs (`read_dtcs`), inspect Freeze Frame data (`read_freeze_frame`), and operator-confirmed DTC clear (`clear_dtcs`).
  - **Chat tools (`tools_chat.py`)**: Session agreements management, structured user clarification prompts, attachment inspection, and session title updates for embedded agent turns.
- **Plugin MCP Extensions**: Plugins may register read-only companion MCP servers and domain-specific prompt fragments via `McpExtensionProvider`.

---

## 10. Embedded AI Chat Agent

`nulz/agent/` and `nulz/qt_ui/agent/` integrate a native side-dock AI assistant powered by the operator's own locally installed CLI coding agents (no vendor cloud lock-in or hardcoded API keys):

- **6 Supported Local CLI Engines**:
  - **Codex** (`codex_engine.py`)
  - **Claude Code** (`claude_engine.py`)
  - **Antigravity** (`acp_engine.py`)
  - **Cursor** (`acp_engine.py` + `cursor_context.py`)
  - **OpenCode** (`acp_engine.py` + `opencode_context.py`)
  - **Kimi** (`acp_engine.py`)
- **Automatic CLI & Model Discovery (`cli_discovery.py`)**: Detects standalone binaries and bundled desktop CLI helpers across Windows and macOS, discovers available models and reasoning effort parameters, and tracks live context-window token usage.
- **Visual UI Element Picker**: Click any channel, widget, ROM table, ROM cell selection, replay time range, event marker, screenshot, or file inside `nulz` to attach structured context directly into a chat turn.
- **Session Persistence & Agreements**: Conversations persist locally in SQLite (`session_store.py`) with revocable session agreements controlling tool policy (`allow_all`, `read_only`, `ask`, `mcp_only`), MCP scope (`inherit_harness`, `dashboard_only`), and ROM edit policy (`direct_in_memory`, `confirm`).

---

## 11. Unified Software Updates & Plugin Manager

`nulz/updater.py`, `nulz/plugins/catalog.py`, and `nulz/qt_ui/dialogs/update_dialog.py` coordinate updates for both the core workbench and installed external plugins from one master-detail **Software Updates** dialog:

- **App & Plugin Updates Together**: Check for updates across `stable` and `prerelease` channels, view release notes per item, open GitHub Release pages, skip specific releases (including rolling plugin builds), or apply all pending updates with **Update All**.
- **Plugin Manager (`Tools -> Plugins...`)**: Enable or disable built-in opt-in and external plugins, browse and install packs from the remote-refreshed Plugin Catalog, or install locally from a `.zip` archive or directory.
- **Fail-Closed Supply-Chain Safety**: Enforces HTTPS-only allowlisted GitHub hosts, mandatory `SHA256SUMS.txt` and TOCTOU re-verification, active-session blocking (`InstallSafetyState`) during flashing/recording/live sessions, and two-phase transactional plugin swap with automatic rollback and interrupted-swap recovery on startup.
