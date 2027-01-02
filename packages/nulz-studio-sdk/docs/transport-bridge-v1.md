# Transport Bridge Wire Protocol v1 (`stdio` JSON-Lines)

This document specifies **Transport Bridge Wire Protocol v1** (`bridge_version = 1`),
the process-boundary RPC and event framing protocol implemented by
`TransportBridgeServer` in `nulz-studio-sdk`.

External flashing and diagnostic tools run in an isolated OS process and communicate
with a transport host exclusively over `argv`, `stdin`, `stdout`, `stderr`, files,
and process exit codes without importing host modules.

---

## 1. Stream Separation and Framing

- **Encoding**: UTF-8 JSON Lines (NDJSON) – exactly one compact JSON object per
  `\n`-terminated line (`\r\n` is tolerated on input; `\n` is emitted on output).
- **Strict JSON**: RFC 8259 JSON only (`NaN`, `Infinity`, and `-Infinity` are forbidden).
- **Line size bound**: Host implementations enforce a bounded line limit
  (default `1_048_576` bytes / 1 MiB) and fail closed on oversized lines.
- **Binary payloads**: Standard RFC 4648 base64 ASCII strings with padding
  (`payload_b64` / `data_b64` / `request_b64`), decoded strictly.

| Stream | Direction | Content |
| --- | --- | --- |
| `stdin` | Host -> Child | `hello`, `reply`, `cancel` JSON-lines |
| `stdout` | Child -> Host | `rpc`, `event` JSON-lines |
| `stderr` | Child -> Host | Structured JSON-lines logs and/or plain-text diagnostic lines |

No arbitrary human-readable output is permitted on `stdout`. All logging and
plain-text CLI diagnostics (such as `argparse` errors or runtime warnings) go to
`stderr`.

---

## 2. Startup Handshake (`hello`)

Immediately upon starting the child process, the host writes one `hello` line to
child `stdin` and flushes:

```json
{
  "type": "hello",
  "bridge_version": 1,
  "capabilities": {
    "bus_mode": "raw_can",
    "can_frames": true,
    "isotp_native": false,
    "kline_bytes": false,
    "vbatt": true,
    "prog_voltage": false,
    "pad_byte": 0
  }
}
```

### `hello.capabilities` Fields

| Field | Type | Semantics |
| --- | --- | --- |
| `bus_mode` | `"raw_can" \| "hw_isotp" \| "kline"` | Active mutually exclusive bus mode for this session |
| `can_frames` | `bool` | `true` iff `bus_mode == "raw_can"` (`can_send` / `can_recv` enabled) |
| `isotp_native` | `bool` | `true` iff `bus_mode == "hw_isotp"` (adapter hardware ISO-TP active) |
| `kline_bytes` | `bool` | `true` iff `bus_mode == "kline"` (`kline_*` operations enabled) |
| `vbatt` | `bool` | Whether `read_vbatt` is supported by the active adapter |
| `prog_voltage` | `bool` | Whether `set_prog_voltage` / `disable_prog_voltage` are supported |
| `pad_byte` | `int \| null` | Session-level ISO-TP frame pad byte (`0..255`), or `null` if padding is disabled / N/A |

Clients must ignore unrecognized keys in `hello.capabilities` for forward compatibility
within v1.

### Adapter Mode Isolation

The three bus modes are strictly mutually exclusive for the lifetime of a session:

| `bus_mode` | `can_frames` | `isotp_native` | `kline_bytes` | Permitted Bus RPCs |
| --- | --- | --- | --- | --- |
| `raw_can` | `true` | `false` | `false` | `can_send`, `can_recv`, `isotp_*` (software ISO-TP via `IsoTpRequestClient`), `flush` |
| `hw_isotp` | `false` | `true` | `false` | `isotp_*` (hardware ISO-TP via `IsoTpRequestClient`), `flush` |
| `kline` | `false` | `false` | `true` | `kline_*`, `flush` |

Calling an operation outside the active `bus_mode` fails immediately with
`error_code = "unsupported_mode"` without touching the underlying adapter. The host
never mixes raw CAN frames and hardware ISO-TP on adapters where those modes are
mutually exclusive (such as SM2, J2534, or candleLight hardware ISO-TP).

---

## 3. RPC Envelopes (`rpc` and `reply`)

### Child -> Host (`rpc`)

```json
{"type": "rpc", "id": 1, "op": "isotp_request", "params": {"tx_id": 2016, "rx_id": 2024, "extended_id": false, "payload_b64": "EAM=", "timeout_ms": 1000}}
```

- `id`: positive integer (`>= 1`, unique per request in a session; booleans rejected).
- `op`: operation name string.
- `params`: JSON object (`{}` for zero-argument operations; omitted `params` defaults to `{}`).

### Host -> Child (`reply`)

Success reply:

```json
{"type": "reply", "id": 1, "ok": true, "data_b64": "UAM="}
```

Error reply:

```json
{"type": "reply", "id": 1, "ok": false, "error_code": "timeout", "error": "ISO-TP response timeout after 1.000s on 0x7E8"}
```

### Single-Reply Invariant

For every unique `rpc.id` received while child `stdin` remains open, the host emits
**strictly one** `reply` with the matching `id`, even if `{"type": "cancel"}` is sent
concurrently while an RPC is in flight. If a child sends a duplicate `rpc.id` that has
already been replied to, the host records a protocol error and does not emit a second
reply.

---

## 4. RPC Operations (`op`)

### ISO-TP Operations (`raw_can` and `hw_isotp`)

All ISO-TP operations route through `IsoTpRequestClient` using the session-level
`pad_byte` and require explicit `(tx_id, rx_id, extended_id)` addressing.
When `extended_id` is `false`, `tx_id` and `rx_id` must be in `0..0x7FF` (11-bit).
When `extended_id` is `true`, `tx_id` and `rx_id` must be in `0..0x1FFFFFFF` (29-bit).

1. **`isotp_request`**
   - Params:
     - `tx_id: int` (required)
     - `rx_id: int` (required)
     - `extended_id: bool` (required)
     - `payload_b64: str` (required, non-empty bytes)
     - `timeout_ms: int | float` (required, finite `> 0`)
     - `handle_nrc78: bool` (optional, default `true`)
     - `pending_timeout_s: int | float` (optional, finite `> 0`, default `5.0`)
     - `max_pending: int` (optional, `>= 0`, default `10`)
   - Success reply: `{"type": "reply", "id": ..., "ok": true, "data_b64": "<base64>"}`
   - Semantics: When `handle_nrc78` is `true`, `7F <req_sid> 78` (ResponsePending)
     extends the wait timeout to `max(timeout_s, pending_timeout_s)` up to `max_pending`
     times; exceeding `max_pending` returns `error_code = "nrc78_limit"`. When
     `handle_nrc78` is `false`, `7F <req_sid> 78` is returned verbatim in `data_b64`.
     All other ECU negative responses (e.g. `7F 27 35`) are returned verbatim in
     `data_b64` with `ok = true`.

2. **`isotp_send`**
   - Params: `tx_id: int`, `rx_id: int`, `extended_id: bool`, `payload_b64: str` (non-empty), `timeout_ms: int | float` (`> 0`).
   - Success reply: `{"type": "reply", "id": ..., "ok": true}`.

3. **`isotp_recv`**
   - Params: `tx_id: int`, `rx_id: int`, `extended_id: bool`, `timeout_ms: int | float` (`> 0`).
   - Success reply: `{"type": "reply", "id": ..., "ok": true, "data_b64": "<base64>"}`.
   - Timeout reply: `ok = false, error_code = "timeout"`.

4. **`isotp_bulk_begin`**
   - Params: `{}`
   - Success reply: `{"type": "reply", "id": ..., "ok": true}`.
   - Semantics: Enters the adapter's `bulk_isotp_session()` scope (in `hw_isotp` mode)
     or a tracked bulk scope (in `raw_can` mode). Non-reentrant: calling while already
     active returns `error_code = "bulk_state_error"`. The host guarantees automatic
     rollback on child exit, crash, EOF, or broken pipe.

5. **`isotp_bulk_end`**
   - Params: `{}`
   - Success reply: `{"type": "reply", "id": ..., "ok": true}`.
   - Semantics: Exits the active bulk scope and invalidates cached HW RX cleanliness.
     Calling when no bulk scope is active returns `error_code = "bulk_state_error"`.

### Raw CAN Operations (`raw_can` only)

6. **`can_send`**
   - Params:
     - `can_id: int` (required; `0..0x7FF` if `extended_id=false`, `0..0x1FFFFFFF` if `true`)
     - `data_b64: str` (required; `0..64` bytes)
     - `extended_id: bool` (optional, default `false`)
     - `remote_frame: bool` (optional, default `false`)
     - `timeout_ms: int | float` (optional, finite `> 0`, default `100`)
   - Success reply: `{"type": "reply", "id": ..., "ok": true}`.

7. **`can_recv`**
   - Params: `timeout_ms: int | float` (required, finite `>= 0`; `0` is non-blocking poll).
   - Success reply (frame received):
     ```json
     {"type": "reply", "id": 1, "ok": true, "frame": {"can_id": 2024, "data_b64": "AlADAAAAAAA=", "extended_id": false, "remote_frame": false, "timestamp": 12.345}}
     ```
   - Success reply (no frame before timeout):
     ```json
     {"type": "reply", "id": 1, "ok": true, "frame": null}
     ```

### Buffer Control (all bus modes)

8. **`flush`**
   - Params: `{}`
   - Success reply: `{"type": "reply", "id": ..., "ok": true}`.

### K-Line Operations (`kline` only)

9. **`kline_write`**
   - Params: `data_b64: str` (required), `strip_echo: bool` (optional, default `true`).
   - Success reply: `{"type": "reply", "id": ..., "ok": true, "written": <int>}`.

10. **`kline_read`**
    - Params: `size: int` (required, `0..65536`), `timeout_ms: int | float` (required, finite `> 0`).
    - Success reply: `{"type": "reply", "id": ..., "ok": true, "data_b64": "<base64>"}`
      (may decode to fewer than `size` bytes, including `""` on timeout).

11. **`kline_set_baudrate`**
    - Params: `baudrate: int` (required, `> 0`).
    - Success reply: `{"type": "reply", "id": ..., "ok": true}`.

12. **`kline_fast_init`**
    - Params: `request_b64: str | null` (optional, default `null`).
    - Success reply: `{"type": "reply", "id": ..., "ok": true, "data_b64": "<base64>" | null}`.

13. **`kline_five_baud_init`**
    - Params: `address: int` (required, `0..255`).
    - Success reply: `{"type": "reply", "id": ..., "ok": true, "data_b64": "<base64>"}`.

### Battery and Programming Voltage Operations (all bus modes, capability-gated)

14. **`read_vbatt`**
    - Requires `capabilities.vbatt == true` (otherwise `error_code = "unsupported_op"`).
    - Params: `{}`
    - Success reply: `{"type": "reply", "id": ..., "ok": true, "volts": 12.6}` (or `null` if unavailable).

15. **`set_prog_voltage`**
    - Requires `capabilities.prog_voltage == true` (otherwise `error_code = "unsupported_op"`).
    - Params: `pin: int` (required, `0..65535`), `voltage_mv: int` (required, `0..0xFFFFFFFF`, allowing mV values plus J2534 sentinel constants `0xFFFFFFFE` short-to-ground and `0xFFFFFFFF` off).
    - Success reply: `{"type": "reply", "id": ..., "ok": true}`.
    - Host rollback: Any active programming voltage is automatically disabled via
      `disable_programming_voltage(None)` on child exit or crash.

16. **`disable_prog_voltage`**
    - Requires `capabilities.prog_voltage == true` (otherwise `error_code = "unsupported_op"`).
    - Params: `pin: int | null` (optional, default `null` disabling all pins).
    - Success reply: `{"type": "reply", "id": ..., "ok": true}`.

---

## 5. Error Codes (`reply.error_code`)

| Code | Meaning |
| --- | --- |
| `invalid_request` | Malformed RPC envelope or invalid top-level field |
| `unknown_op` | Unrecognized RPC operation name |
| `invalid_params` | Missing, wrong-type, out-of-range, or invalid base64 parameter |
| `unsupported_mode` | Operation is incompatible with active `hello.capabilities.bus_mode` |
| `unsupported_op` | Operation is not supported by the attached hardware adapter |
| `timeout` | Bus, ISO-TP N_Bs/N_Cr, or response timeout |
| `nrc78_limit` | NRC `0x78` ResponsePending exceeded `max_pending` or could not be handled in atomic bulk mode |
| `isotp_error` | Non-timeout ISO-TP framing, sequence, overflow, or protocol error |
| `transport_error` | Underlying adapter I/O error or listen-only TX rejection |
| `cancelled` | Operation aborted due to cancellation |
| `bulk_state_error` | Invalid `isotp_bulk_begin` / `isotp_bulk_end` state transition |
| `internal_error` | Unexpected host-side failure |

---

## 6. Events, Point of No Return, and Cancellation

### `stage` Event (Child -> Host on `stdout`)

```json
{"type": "event", "event": "stage", "stage": "kernel_upload", "point_of_no_return": false}
```

- `stage`: non-empty string identifying the active phase.
- `point_of_no_return`: required boolean. Once any `stage` event sets
  `point_of_no_return: true`, the host **latches** PONR monotonically for the rest of
  the session and refuses to emit `{"type": "cancel"}` even if a later stage sets
  `point_of_no_return: false`.

### `progress` Event (Child -> Host on `stdout`)

```json
{"type": "event", "event": "progress", "done": 65536, "total": 1048576, "unit": "bytes"}
```

- `done`: integer `>= 0`.
- `total`: integer `>= 0`.
- `unit`: non-empty string (default `"bytes"`).

### `result` Event (Child -> Host on `stdout`)

```json
{"type": "event", "event": "result", "ok": true, "ecu_modified": false, "summary": {"bytes": 1048576}}
```

- `ok`: required boolean.
- `ecu_modified`: required `bool | null` (`false` if ECU flash/EEPROM is guaranteed
  untouched, `true` if modified, `null` if unknown/indeterminate).
- `summary`: optional JSON object (default `{}`).
- `error_code` / `error`: optional strings when `ok` is `false`.

If a child terminates without emitting a `result` event, the host surfaces
`ecu_modified = None` (fail-closed indeterminate).

### `cancel` Message (Host -> Child on `stdin`)

```json
{"type": "cancel"}
```

- Sent at most once per session and only while `point_of_no_return` is `false`.
- May arrive on child `stdin` ahead of the `reply` for an in-flight `rpc.id`; the
  child must record cancellation, finish reading the pending `reply`, perform any
  safe cleanup before exiting with code `130`.

---

## 7. `stderr` Diagnostics and Exit-Code Classification

The host drains child `stderr` concurrently on a dedicated reader thread so pipe
buffers never stall the child.

- Lines that parse as a JSON object containing a non-empty string `level`, string
  `msg`, optional finite number `ts`, and optional JSON object `fields` are captured
  as structured `BridgeLogRecord` entries:
  ```json
  {"ts": 1735450000.123, "level": "info", "msg": "Entering programming session", "fields": {"session": "0x02"}}
  ```
- All other lines (plain-text `argparse` usage/errors, Python warnings, tracebacks)
  are preserved verbatim as `BridgeRawStderrLine` diagnostics and never fail the
  session by themselves.

Overall outcome classification combines exit code, `result` event, and `stdout`
protocol integrity:

| Condition | `outcome_kind` |
| --- | --- |
| Any `stdout` framing/protocol violation | `protocol_error` |
| Exit `0` and (`result` absent or `result.ok == true`) | `ok` |
| Exit `0` and `result.ok == false` | `failed` |
| Exit `2` | `invalid_args` |
| Exit `3` | `preflight_failed` |
| Exit `4` | `transport_error` |
| Exit `5` | `ecu_rejected` |
| Exit `6` | `verification_failed` |
| Exit `130` | `cancelled` |
| Negative exit code (signal) or other non-zero exit without `result` event | `crash` |
| Other non-zero exit with `result` event | `failed` |

---

## 8. Contract Test Vectors and Standalone CLI Runner

Canonical machine-readable contract test vectors live in
`packages/nulz-studio-sdk/src/nulz_studio_sdk/contracts/transport_bridge_v1_vectors.json`
and are loadable via `nulz_studio_sdk.load_transport_bridge_v1_vectors()`.

A minimal standalone CLI runner is provided as `nulz-transport-bridge` (or
`python -m nulz_studio_sdk.transport_bridge_cli` / `python -m nulz.transport.bridge_cli`):

```bash
nulz-transport-bridge --adapter pcan --channel PCAN_USBBUS1 -- python3 flasher.pyz read --out rom.bin
```
