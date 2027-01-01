# nulz Feature Reference

This document provides a complete reference of every subsystem shipped in `nulz` v1.0.0.

---

## 1. Live Telemetry & Multi-Format Replay

### Live Acquisition & Custom Memory Watches

- **Multi-transport connection**: Connect to native Scanmatik 2 / 2 Pro (`nulz-sm2`), native `gs_usb` / candleLight (`nulz-gsusb` with adaptive Bulk IN frame batching and automatic hardware ISO-TP), PEAK PCAN-USB, Windows J2534 PassThru adapters (64-bit native + bundled 32-bit bridge), SocketCAN, SLCAN, Serial K-Line, or external USB/serial/CAN/UDP sensors (Innovate MTS, AEM UEGO Serial, AEM X-Series CAN wideband O2 controllers, NMEA-0183 GPS receivers, and generic UDP JSON/KV feeds).
- **Multi-protocol decoding & memory watches**: Decode standard OBD-II (SAE J1979), UDS (ISO 14229-1) SID `0x22`, K-Line framing (ISO 14230-2 / ISO 9141-2 / raw), RomRaider `logger.xml` definitions, custom CAN `.dbc` databases, declarative telemetry schemas, custom live memory watches, and plugin-provided protocols (such as opt-in `subaru` SSM2 or external ECU packs).
- **Passive CAN (listen-only) protection**: Launch with `--listen-only` or toggle **Passive CAN Mode (Listen-Only)** when monitoring live vehicle buses without transmitting ACKs or diagnostic requests.
- **Demo mode**: Launch `nulz --demo` (or `--demo-source <auto|universal|plugin_id>`) to explore widgets, virtuals, events, timers, road dyno, and MCP tools without hardware.

### Recording & Crash Recovery

- **Native MLVLG v2 (`.mlg`) recording**: Streams live telemetry into binary MLVLG v2 files with embedded channel metadata, units, and manual marker blocks (`type 1`).
- **CSV & paired raw CAN recording**: Record telemetry directly to `.csv` (`Record CSV Log...`) and optionally pair a synchronized raw CAN `.trc` trace (`Pair Raw CAN Trace (TRC)`) alongside live sessions.
- **Crash recovery CLI**: Recover valid prefixes from interrupted MLVLG captures without launching the GUI:
  ```bash
  nulz --recover-recording broken.mlg --recovery-output recovered.mlg
  ```
- **Raw bus logging**: Capture and inspect raw CAN frames alongside decoded channels (`nulz/raw_bus.py`, `nulz/raw_log.py`).

### Multi-Format Log Replay

`nulz` replays logs natively with unified timeline scrubbing, variable playback speed (`0.25x` to `8x` in the toolbar, or custom rates via CLI/MCP), A/B loop regions, and excerpt export:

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
| **Number Card** (`instrument`) | High-contrast digital readout with live value, unit conversion, configurable warning/critical threshold and range alerts, and optional sparkline. |
| **Linear Scale / Gauge** (`scale`) | 16-segment linear bar-scale gauge with configurable range and alert threshold markers. |
| **Combined Bars** (`bars`) | Compact horizontal or vertical bar group for comparing related channels (such as per-bank trims, AFRs, or phasers) side by side. |
| **Time Plot** (`plot`) | Multi-series time-domain oscilloscope with auto/manual Y scaling, shared crosshair cursor, gap rendering (`GAP_THRESHOLD_SECONDS`), event marker overlays, A/B loop shading, and bucketed min/max decimation. |
| **Channel Table** (`table`) | Dense tabular monitor displaying live value (or paired bank values), window min/max/mean statistics, optional trend sparkline, and unit across selected channels. |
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
  - Arithmetic, comparisons, boolean logic, conditionals (`if(cond, a, b)`), and safe math functions (`abs`, `min`, `max`, `avg`, `clamp`, `sqrt`, `pow`, `round`).
  - Stateless evaluation for user-defined `fx:*` formulas with missing-value propagation; untouched virtual definitions are preserved when switching to a source that lacks their base channels.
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

- Built-in and custom speed intervals: default `0-100 km/h` and `100-200 km/h` splits, editor presets (`0-60`, `0-100`, `60-120`, `100-200`, `0-200 km/h`), and arbitrary user-defined `from-to` speed bands.
- Uses sub-sample linear interpolation between adjacent speed samples with automatic `IDLE`/`ARMED`/`RUNNING` state tracking and per-interval `Last`/`Best` split recording.

### Road Dyno (`nulz/road_dyno.py`)

- Computes wheel horsepower/kilowatts and torque curves across full-throttle pulls using vehicle mass, drag coefficient (`Cd`), frontal area, rolling resistance (`Crr`), gear ratio, final drive, tire diameter, and optional atmospheric correction (**SAE J1349** or **DIN 70020**).
- Supports configurable smoothing windows, pull auto-segmentation, multi-run baseline overlays (before/after calibration comparisons), Metric/Imperial units (`kW`/`Nm` or `HP`/`lb-ft`), and plugin-contributed vehicle profiles (`DynoPresetRegistry`).

---

## 6. Universal Multi-ROM Calibration Editor

`nulz/rom/` provides a complete multi-ROM calibration environment:

- **Definition Formats & Definition Manager**:
  - **Native `nulz` JSON & `sharded-v1` packs** (`providers.py`, `def_sharded.py`): Schema-validated single-file JSON or sharded directory/`.zip` definition packs with categories, descriptions, mirror groups, supersession maps, and checksum metadata.
  - **RomRaider XML** (`romraider_xml.py`): Full inheritance tree resolution (`base` -> child definitions), scaling expressions, storage types (`uint8`/`int8`/`uint16`/`int16`/`uint32`/`int32`/`float`), endianness, and static/dynamic axes.
  - **Plugin Auto-Discovery, Resolvers & Overlays**: Plugins register bundled definition packs automatically (with hot-reload when plugins change), contribute custom formats, classify ROM images dynamically, and apply image-detected feature overlays and patch tables.
- **Multi-ROM Workflows**:
  - Open multiple ROM binaries from disk or in-memory buffers (such as Custom ROM Builder outputs) simultaneously; designate any open or external ROM as the **Compare / Reference ROM**.
  - **Compare Views, Diff Summary & Copy**: Switch tables between `Current`, `Compare`, `Delta`, and `% Diff` views, inspect full table/byte diffs in **ROM Diff Summary**, and selectively copy regions or full tables between open ROMs.
  - **Mirror-Group Parity & Multi-Segment Switches**: Linked mirror tables stay synchronized automatically across edits and undo/redo; `Switch` tables support multi-segment byte patches alongside `BitwiseSwitch` bitflag editors.
  - **Undo / Redo & Dirty Tracking**: Full transaction stack with exact byte-diff inspection and one-click revert to stock before saving.
- **Checksums (`nulz/rom/checksums.py`)**:
  - Automatic verification on open and recalculation on save through registered core and plugin checksum providers.

### Custom ROM Builder

An ECU-agnostic 3-step wizard backed by plugin builders (Plugin API 1.6+):

- **Sources**: Start from a local `.bin` file, a clean saved open ROM session, or an ECU flash readback dump.
- **Workflow**: Inspect the base ROM and layout match, toggle modular features against live Flash and RAM budgets, and build a verified output image in the background with cancellation support.
- **Handoff**: Save as `.bin`, open directly in the ROM Editor, or load into the ECU Flasher.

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
- **Preflight & Safety Gates**: Live ECU identity probe, live battery voltage (`VBAT`) badge, image matching and Custom ROM Builder handoff, instant local ROM audit (image size, fail-closed checksum check, ROM ID, and one-click checksum recalculation), provider write-mode constraints, advisory cross-flash confirmation, automatic pre-write backup, post-write verification, transfer rate/ETA telemetry, and active live-bus conflict detection.
- **Generic UDS Flasher**: Built-in ISO 14229-1 UDS flasher (`nulz/plugins/flashers/uds_flash.py`) supporting session control, security access hooks, RequestDownload, TransferData, RequestTransferExit, and RoutineControl verification.
- **Built-in Flash Simulator**: Deterministic in-memory `FlashSimulator` (`nulz/flashing/simulator.py`) enables safe testing of the entire preflight/backup/erase/write/verify flow without physical hardware.

### Multi-Module Diagnostics & ECU Tools

- **Autonomous DTC Manager**: Opens as a non-modal singleton with exclusive bus access; scans a single module or all compatible vehicle modules over OBD-II, CAN/ISO-TP, or K-Line; reads stored, pending, and permanent DTCs; inspects Freeze Frame snapshots; resolves descriptions from SAE J2012, plugin catalogs, RomRaider `logger.xml`, and loaded ROM definitions; clears DTCs for a single target or all compatible modules with explicit confirmation and cancellation support.
- **ECU Tools**: Non-modal dialog to read ECU identification strings (VIN, Cal ID/CVN, ECU ID, Part Number), inspect Learning Table Values (LTV) and fuel trims, and execute operator-confirmed ECU Reset.

### Service Functions

- Interactive diagnostic procedures (**Active Tests**, **Work Support**, and **Routine Control**) contributed by platform plugins, with live precondition checks, confirmation gates for intrusive actions, protocol keepalive, and automatic safe teardown on cancel, close, or disconnect.

---

## 9. Local MCP Server

`nulz/mcp/` embeds an **MCP (Model Context Protocol)** server directly inside the workbench so external AI assistants and automation scripts can inspect live/replayed telemetry, correlate logs with ROM tables, edit in-memory ROM calibrations, run diagnostics, and request confirmed bus transmits:

- **Transports**:
  - **Streamable HTTP**: `http://127.0.0.1:<port>/mcp` (default port `47821`) secured by a per-session random bearer token.
  - **Stdio Proxy**: `nulz --mcp-stdio` forwards JSON-RPC over stdin/stdout to the running local HTTP MCP server for clients that require stdio (such as Claude Desktop).
- **Tool Families (45+ local MCP tools)**:
  - **Read tools**: Workbench status, active channels, protocol info, live snapshots, time-series queries and stats, acceleration runs, replay recordings/events, raw bus monitor, virtual channels, open ROM info, table values, ROM diffs, and live tracker state.
  - **Write tools**: Workspace/tab/widget/preset mutations, UI settings, workbench screenshots, virtual channels, replay/recording/marker/excerpt controls, and policy-gated in-memory ROM edits.
  - **Correlation tools**: Correlate replay/live telemetry operating regions onto ROM 2D/3D table cells to compute per-cell statistics.
  - **CAN & Raw Bus tools**: Adapter discovery, connection control, raw bus monitoring, and **operator-confirmed** transmit requests over CAN and K-Line.
  - **Diagnostics & Service Actions tools**: List diagnostic module targets and service actions, read DTCs and Freeze Frame data, and run operator-confirmed DTC clear.
  - **Chat tools**: Session agreements, structured user clarification prompts, attachments, and session titles for embedded agent turns.
- **Plugin MCP Extensions**: Plugins may register read-only companion MCP servers and domain-specific prompt fragments with hot-reload when plugins are toggled or updated.

---

## 10. Embedded AI Chat Agent

`nulz/agent/` and `nulz/qt_ui/agent/` integrate a native side-dock AI assistant powered by the operator's own locally installed CLI coding agents (no vendor cloud lock-in or hardcoded API keys):

- **6 Supported Local CLI Engines**: Codex, Claude Code, Antigravity, Cursor, OpenCode, and Kimi.
- **Automatic CLI & Model Discovery**: Detects standalone binaries and bundled desktop CLI helpers across Windows and macOS, discovers available models and reasoning effort parameters, and tracks live context-window token usage.
- **Visual UI Element Picker**: Click any channel, widget, ROM table, ROM cell selection, replay time range, event marker, screenshot, or file inside `nulz` to attach structured context directly into a chat turn.
- **Session Persistence, Parallel Sessions & Agreements**: Conversations persist locally in SQLite and support parallel isolated agent sessions with serialized bus tool access alongside revocable session agreements controlling tool policy (`allow_all`, `read_only`, `ask`, `mcp_only`), MCP scope (`inherit_harness`, `dashboard_only`), and ROM edit policy (`direct_in_memory`, `confirm`).

---

## 11. Unified Software Updates & Plugin Manager

Updates for both the core workbench and installed external plugins are coordinated through one **Software Updates** dialog (alongside the **Help** menu and **About** dialog):

- **App & Plugin Updates Together**: Check `stable` and `prerelease` channels (prerelease builds default to `prerelease` unless switched to `stable`), view release notes, skip specific releases, or apply all pending updates together.
- **Plugin Manager**: Enable or disable built-in opt-in and external plugins, browse and install packs from the remote-refreshed Plugin Catalog, or install locally from a `.zip` archive or directory.
- **Fail-Closed Supply-Chain Safety**: Enforces HTTPS-only allowlisted GitHub hosts, mandatory `SHA256SUMS.txt` and TOCTOU re-verification, active-session guards during flashing, recording, live sessions, live tuning, service functions, or ROM building, and two-phase transactional plugin swap with automatic rollback on failure.
