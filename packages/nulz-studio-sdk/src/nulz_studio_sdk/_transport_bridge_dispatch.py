"""Host-side RPC dispatcher and adapter mode-isolation guard for transport bridge v1."""

from __future__ import annotations

import contextlib
import math
import threading
import time
from typing import TYPE_CHECKING, Any, cast

from nulz_studio_sdk.isotp import DEFAULT_ISOTP_PAD_BYTE, IsoTpError, IsoTpTimeoutError
from nulz_studio_sdk.protocols import (
    NRC_RESPONSE_PENDING,
    IsoTpRequestClient,
    NegativeResponseError,
    ProtocolError,
)
from nulz_studio_sdk.transport import TransportConnection, TransportError
from nulz_studio_sdk.transport_bridge_protocol import (
    VALID_BUS_MODES,
    BridgeBusMode,
    BridgeCapabilities,
    BridgeErrorCode,
    BridgeProtocolError,
    BridgeRpcReply,
    BridgeRpcRequest,
    decode_b64,
    encode_b64,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_UNSET: Any = object()
_KLINE_MODE_TOKENS: frozenset[str] = frozenset({"kline", "iso9141", "iso14230", "kwp2000", "ssm"})
_MAX_CAN_PAYLOAD_BYTES = 64
_MAX_KLINE_READ_BYTES = 65_536
_MAX_PROG_PIN = 0xFFFF
_MAX_PROG_VOLTAGE_MV = 0xFFFFFFFF
_STANDARD_CAN_ID_MAX = 0x7FF
_EXTENDED_CAN_ID_MAX = 0x1FFFFFFF
_FLUSH_DRAIN_MAX_FRAMES = 4096
_FLUSH_DRAIN_MAX_TIME_S = 0.025


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _overrides_method(obj: object, base: type, method_name: str) -> bool:
    return getattr(type(obj), method_name, None) is not getattr(base, method_name, None)


def _req_int(
    params: Mapping[str, Any],
    key: str,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    if key not in params:
        raise BridgeProtocolError(
            f"missing required parameter {key!r}",
            error_code="invalid_params",
        )
    val = params[key]
    if not _is_strict_int(val):
        raise BridgeProtocolError(
            f"parameter {key!r} must be an integer, got {type(val).__name__}",
            error_code="invalid_params",
        )
    ival = int(val)
    if min_val is not None and ival < min_val:
        raise BridgeProtocolError(
            f"parameter {key!r} must be >= {min_val}, got {ival}",
            error_code="invalid_params",
        )
    if max_val is not None and ival > max_val:
        raise BridgeProtocolError(
            f"parameter {key!r} must be <= {max_val}, got {ival}",
            error_code="invalid_params",
        )
    return ival


def _opt_int(
    params: Mapping[str, Any],
    key: str,
    default: int,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    if key not in params or params[key] is None:
        return default
    return _req_int(params, key, min_val=min_val, max_val=max_val)


def _opt_nullable_int(
    params: Mapping[str, Any],
    key: str,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int | None:
    if key not in params or params[key] is None:
        return None
    return _req_int(params, key, min_val=min_val, max_val=max_val)


def _req_bool(params: Mapping[str, Any], key: str) -> bool:
    if key not in params:
        raise BridgeProtocolError(
            f"missing required parameter {key!r}",
            error_code="invalid_params",
        )
    val = params[key]
    if not isinstance(val, bool):
        raise BridgeProtocolError(
            f"parameter {key!r} must be a bool, got {type(val).__name__}",
            error_code="invalid_params",
        )
    return val


def _opt_bool(params: Mapping[str, Any], key: str, *, default: bool) -> bool:
    if key not in params or params[key] is None:
        return default
    return _req_bool(params, key)


def _req_timeout_s(
    params: Mapping[str, Any],
    key: str = "timeout_ms",
    *,
    allow_zero: bool = False,
) -> float:
    if key not in params:
        raise BridgeProtocolError(
            f"missing required parameter {key!r}",
            error_code="invalid_params",
        )
    val = params[key]
    if not _is_finite_number(val):
        raise BridgeProtocolError(
            f"parameter {key!r} must be a finite number, got {val!r}",
            error_code="invalid_params",
        )
    ms = float(val)
    if (allow_zero and ms < 0.0) or (not allow_zero and ms <= 0.0):
        cmp = ">= 0" if allow_zero else "> 0"
        raise BridgeProtocolError(
            f"parameter {key!r} must be {cmp}, got {ms}",
            error_code="invalid_params",
        )
    return ms / 1000.0


def _opt_timeout_s(params: Mapping[str, Any], key: str, default_ms: float) -> float:
    if key not in params or params[key] is None:
        return default_ms / 1000.0
    return _req_timeout_s(params, key, allow_zero=False)


def _opt_positive_seconds(params: Mapping[str, Any], key: str, default: float) -> float:
    if key not in params or params[key] is None:
        return default
    val = params[key]
    if not _is_finite_number(val) or float(val) <= 0.0:
        raise BridgeProtocolError(
            f"parameter {key!r} must be a finite number > 0, got {val!r}",
            error_code="invalid_params",
        )
    return float(val)


def _validate_can_id(
    params: Mapping[str, Any],
    key: str,
    *,
    extended_id: bool,
) -> int:
    max_id = _EXTENDED_CAN_ID_MAX if extended_id else _STANDARD_CAN_ID_MAX
    return _req_int(params, key, min_val=0, max_val=max_id)


def _connection_supported_modes(connection: TransportConnection) -> tuple[BridgeBusMode, ...]:
    """Return allowed mutually exclusive bus modes supported by ``connection``."""
    cfg = getattr(connection, "config", None)
    proto = str(getattr(cfg, "protocol", "") or "").strip().lower()
    iface = str(getattr(cfg, "interface", "") or "").strip().lower()

    if proto == "iso15765" or iface == "iso15765":
        return ("hw_isotp",)
    if proto in _KLINE_MODE_TOKENS or iface in _KLINE_MODE_TOKENS:
        return ("kline",)

    conn_type = type(connection)
    has_can = (
        conn_type.send_frame is not TransportConnection.send_frame
        and conn_type.recv_frame is not TransportConnection.recv_frame
    )
    has_kline = (
        conn_type.write_bytes is not TransportConnection.write_bytes
        and conn_type.read_bytes is not TransportConnection.read_bytes
    )
    has_isotp_methods = (
        conn_type.send_isotp is not TransportConnection.send_isotp
        and conn_type.recv_isotp is not TransportConnection.recv_isotp
    )
    hw_max = getattr(connection, "hardware_isotp_max_pdu_size", None)
    has_hw_isotp_pdu = _is_strict_int(hw_max) and int(cast("int", hw_max)) >= 8

    modes: list[BridgeBusMode] = []
    if has_hw_isotp_pdu:
        modes.append("hw_isotp")
    if has_can:
        modes.append("raw_can")
    if not has_can and has_isotp_methods and "hw_isotp" not in modes:
        modes.append("hw_isotp")
    if not has_can and has_kline:
        modes.append("kline")
    return tuple(modes)


def _config_pad_byte(connection: TransportConnection) -> int | None:
    resolved: int | None = DEFAULT_ISOTP_PAD_BYTE
    cfg = getattr(connection, "config", None)
    if cfg is not None and hasattr(cfg, "option"):
        if cfg.option("pad_frame", default=True) is False:
            resolved = None
        else:
            raw_opt = cfg.option("pad_byte", DEFAULT_ISOTP_PAD_BYTE)
            if raw_opt is None:
                resolved = None
            elif _is_strict_int(raw_opt) and 0 <= int(raw_opt) <= 0xFF:
                resolved = int(raw_opt)
            elif isinstance(raw_opt, str):
                with contextlib.suppress(ValueError):
                    parsed = int(raw_opt.strip(), 0)
                    if 0 <= parsed <= 0xFF:
                        resolved = parsed
    return resolved


def _validate_explicit_pad_byte(pad_byte: Any) -> int | None:  # noqa: ANN401
    if pad_byte is None:
        return None
    if not _is_strict_int(pad_byte) or not (0 <= int(pad_byte) <= 0xFF):
        raise ValueError(f"pad_byte must be None or int in 0..255, got {pad_byte!r}")
    return int(pad_byte)


def _resolve_pad_byte(
    connection: TransportConnection,
    mode: BridgeBusMode,
    pad_byte: Any,  # noqa: ANN401
) -> int | None:
    if mode == "kline":
        if pad_byte is not _UNSET and pad_byte is not None:
            raise ValueError("pad_byte must be None when bus_mode is 'kline'")
        return None
    if mode == "hw_isotp":
        hw_pad = (
            connection.hardware_isotp_pad_byte
            if _overrides_method(connection, TransportConnection, "hardware_isotp_pad_byte")
            else _config_pad_byte(connection)
        )
        if pad_byte is not _UNSET:
            explicit = _validate_explicit_pad_byte(pad_byte)
            if explicit != hw_pad:
                raise ValueError(
                    f"cannot override pad_byte to {explicit!r} in hw_isotp mode: "
                    f"active connection enforces hardware pad_byte={hw_pad!r}"
                )
        return hw_pad
    if pad_byte is not _UNSET:
        return _validate_explicit_pad_byte(pad_byte)
    return _config_pad_byte(connection)


def resolve_bridge_capabilities(
    connection: TransportConnection,
    *,
    bus_mode: BridgeBusMode | None = None,
    pad_byte: Any = _UNSET,  # noqa: ANN401
    vbatt: bool | None = None,
    prog_voltage: bool | None = None,
) -> BridgeCapabilities:
    """Resolve and validate ``BridgeCapabilities`` enforcing adapter mode isolation."""
    allowed = _connection_supported_modes(connection)
    if not allowed:
        raise ValueError(
            f"{type(connection).__name__} does not expose CAN, ISO-TP, or K-Line operations"
        )
    if bus_mode is not None:
        if bus_mode not in VALID_BUS_MODES:
            raise ValueError(f"bus_mode must be one of {VALID_BUS_MODES!r}, got {bus_mode!r}")
        if bus_mode not in allowed:
            raise ValueError(
                f"{type(connection).__name__} (protocol={connection.config.protocol!r}, "
                f"interface={connection.config.interface!r}) cannot operate in "
                f"bus_mode={bus_mode!r}; allowed modes: {allowed!r}"
            )
        resolved_mode: BridgeBusMode = bus_mode
    else:
        resolved_mode = allowed[0]

    conn_type = type(connection)
    resolved_vbatt = (
        bool(vbatt)
        if vbatt is not None
        else (
            bool(getattr(connection, "supports_non_intrusive_vbatt", False))
            or conn_type.read_battery_voltage is not TransportConnection.read_battery_voltage
        )
    )
    resolved_prog = (
        bool(prog_voltage)
        if prog_voltage is not None
        else (
            conn_type.set_programming_voltage is not TransportConnection.set_programming_voltage
            and conn_type.disable_programming_voltage
            is not TransportConnection.disable_programming_voltage
        )
    )
    resolved_pad = _resolve_pad_byte(connection, resolved_mode, pad_byte)

    return BridgeCapabilities(
        bus_mode=resolved_mode,
        can_frames=(resolved_mode == "raw_can"),
        isotp_native=(resolved_mode == "hw_isotp"),
        kline_bytes=(resolved_mode == "kline"),
        vbatt=resolved_vbatt,
        prog_voltage=resolved_prog,
        pad_byte=resolved_pad,
    )


def _walk_exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__
    return chain


def _classify_exception(exc: BaseException) -> tuple[BridgeErrorCode, str]:
    code: BridgeErrorCode = "internal_error"
    detail = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, BridgeProtocolError):
        code, detail = exc.error_code, str(exc)
    elif isinstance(exc, NegativeResponseError):
        code = "nrc78_limit" if exc.nrc == NRC_RESPONSE_PENDING else "isotp_error"
        detail = str(exc)
    elif isinstance(exc, NotImplementedError):
        code, detail = "unsupported_op", str(exc)
    else:
        chain = _walk_exception_chain(exc)
        if any(isinstance(item, (IsoTpTimeoutError, TimeoutError)) for item in chain):
            code, detail = "timeout", str(exc)
        elif any(isinstance(item, IsoTpError) for item in chain):
            code, detail = "isotp_error", str(exc)
        elif any(isinstance(item, (TransportError, ProtocolError, OSError)) for item in chain):
            code, detail = "transport_error", str(exc)
    return code, detail


class BridgeRpcDispatcher:
    """Thread-safe RPC dispatcher enforcing mode isolation and host rollback invariants."""

    def __init__(  # noqa: PLR0913
        self,
        connection: TransportConnection,
        *,
        bus_mode: BridgeBusMode | None = None,
        pad_byte: Any = _UNSET,  # noqa: ANN401
        vbatt: bool | None = None,
        prog_voltage: bool | None = None,
        io_lock: threading.RLock | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.connection = connection
        self.capabilities = resolve_bridge_capabilities(
            connection,
            bus_mode=bus_mode,
            pad_byte=pad_byte,
            vbatt=vbatt,
            prog_voltage=prog_voltage,
        )
        self._io_lock = io_lock if io_lock is not None else threading.RLock()
        self._clock = clock
        self._sleep = sleep
        self._isotp_clients: dict[tuple[int, int, bool], IsoTpRequestClient] = {}
        self._last_isotp_key: tuple[int, int, bool] | None = None
        self._bulk_stack: contextlib.ExitStack | None = None
        self._prog_voltage_active: bool = False

    @property
    def io_lock(self) -> threading.RLock:
        return self._io_lock

    @property
    def bulk_active(self) -> bool:
        with self._io_lock:
            return self._bulk_stack is not None

    @property
    def prog_voltage_active(self) -> bool:
        with self._io_lock:
            return self._prog_voltage_active

    def _require_mode(self, *allowed: BridgeBusMode, op: str) -> None:
        if self.capabilities.bus_mode not in allowed:
            raise BridgeProtocolError(
                f"operation {op!r} is not permitted in bus_mode={self.capabilities.bus_mode!r}",
                error_code="unsupported_mode",
            )

    def _isotp_client(self, tx_id: int, rx_id: int, extended_id: bool) -> IsoTpRequestClient:  # noqa: FBT001
        key = (tx_id, rx_id, extended_id)
        client = self._isotp_clients.get(key)
        if client is None:
            client = IsoTpRequestClient(
                self.connection,
                tx_id=tx_id,
                rx_id=rx_id,
                is_extended_id=extended_id,
                use_hardware_isotp=(self.capabilities.bus_mode == "hw_isotp"),
                pad_byte=self.capabilities.pad_byte,
                clock=self._clock,
                sleep=self._sleep,
            )
            self._isotp_clients[key] = client
        elif self._last_isotp_key is not None and self._last_isotp_key != key:
            client.mark_hw_rx_dirty()
        self._last_isotp_key = key
        return client

    def _mark_all_isotp_clients_dirty(self) -> None:
        for client in self._isotp_clients.values():
            client.mark_hw_rx_dirty()

    def _parse_isotp_addressing(self, params: Mapping[str, Any]) -> tuple[int, int, bool]:
        extended_id = _req_bool(params, "extended_id")
        tx_id = _validate_can_id(params, "tx_id", extended_id=extended_id)
        rx_id = _validate_can_id(params, "rx_id", extended_id=extended_id)
        return tx_id, rx_id, extended_id

    def _op_isotp_request(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        self._require_mode("raw_can", "hw_isotp", op="isotp_request")
        tx_id, rx_id, extended_id = self._parse_isotp_addressing(params)
        payload = decode_b64(params.get("payload_b64"), field_name="payload_b64", allow_empty=False)
        timeout_s = _req_timeout_s(params, "timeout_ms", allow_zero=False)
        handle_nrc78 = _opt_bool(params, "handle_nrc78", default=True)
        pending_timeout_s = _opt_positive_seconds(params, "pending_timeout_s", default=5.0)
        max_pending = _opt_int(params, "max_pending", default=10, min_val=0)
        client = self._isotp_client(tx_id, rx_id, extended_id)
        resp = client.request(
            payload,
            timeout_s=timeout_s,
            pending_timeout_s=pending_timeout_s,
            handle_nrc78=handle_nrc78,
            max_pending=max_pending,
        )
        return BridgeRpcReply.success(req_id, data_b64=encode_b64(resp))

    def _op_isotp_send(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        self._require_mode("raw_can", "hw_isotp", op="isotp_send")
        tx_id, rx_id, extended_id = self._parse_isotp_addressing(params)
        payload = decode_b64(params.get("payload_b64"), field_name="payload_b64", allow_empty=False)
        timeout_s = _req_timeout_s(params, "timeout_ms", allow_zero=False)
        client = self._isotp_client(tx_id, rx_id, extended_id)
        client.send_only(payload, timeout_s=timeout_s)
        return BridgeRpcReply.success(req_id)

    def _op_isotp_recv(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        self._require_mode("raw_can", "hw_isotp", op="isotp_recv")
        tx_id, rx_id, extended_id = self._parse_isotp_addressing(params)
        timeout_s = _req_timeout_s(params, "timeout_ms", allow_zero=False)
        client = self._isotp_client(tx_id, rx_id, extended_id)
        resp = client.recv_only(timeout_s=timeout_s)
        return BridgeRpcReply.success(req_id, data_b64=encode_b64(resp))

    def _op_isotp_bulk_begin(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        del params
        self._require_mode("raw_can", "hw_isotp", op="isotp_bulk_begin")
        if self._bulk_stack is not None:
            return BridgeRpcReply.failure(
                req_id,
                "bulk_state_error",
                "ISO-TP bulk session is already active",
            )
        stack = contextlib.ExitStack()
        try:
            if self.capabilities.bus_mode == "hw_isotp":
                stack.enter_context(self.connection.bulk_isotp_session())
        except Exception:
            with contextlib.suppress(Exception):
                stack.close()
            raise
        self._bulk_stack = stack
        return BridgeRpcReply.success(req_id)

    def _op_isotp_bulk_end(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        del params
        self._require_mode("raw_can", "hw_isotp", op="isotp_bulk_end")
        if self._bulk_stack is None:
            return BridgeRpcReply.failure(
                req_id,
                "bulk_state_error",
                "no active ISO-TP bulk session to end",
            )
        stack = self._bulk_stack
        self._bulk_stack = None
        try:
            stack.close()
        finally:
            self._mark_all_isotp_clients_dirty()
        return BridgeRpcReply.success(req_id)

    def _op_can_send(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        self._require_mode("raw_can", op="can_send")
        extended_id = _opt_bool(params, "extended_id", default=False)
        can_id = _validate_can_id(params, "can_id", extended_id=extended_id)
        data = decode_b64(
            params.get("data_b64"),
            field_name="data_b64",
            allow_empty=True,
            max_bytes=_MAX_CAN_PAYLOAD_BYTES,
        )
        remote_frame = _opt_bool(params, "remote_frame", default=False)
        timeout_s = _opt_timeout_s(params, "timeout_ms", default_ms=100.0)
        self.connection.send_frame(
            can_id,
            data,
            is_extended_id=extended_id,
            is_remote_frame=remote_frame,
            timeout_s=timeout_s,
        )
        return BridgeRpcReply.success(req_id)

    def _op_can_recv(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        self._require_mode("raw_can", op="can_recv")
        timeout_s = _req_timeout_s(params, "timeout_ms", allow_zero=True)
        frame = self.connection.recv_frame(timeout_s=timeout_s)
        if frame is None:
            return BridgeRpcReply.success(req_id, frame=None)
        raw_ts = frame.timestamp
        ts = float(raw_ts) if raw_ts is not None and math.isfinite(float(raw_ts)) else 0.0
        return BridgeRpcReply.success(
            req_id,
            frame={
                "can_id": int(frame.arbitration_id),
                "data_b64": encode_b64(frame.data),
                "extended_id": bool(frame.is_extended_id),
                "remote_frame": bool(frame.is_remote_frame),
                "timestamp": ts,
            },
        )

    def _op_flush(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        del params
        self.connection.flush()
        if (
            self.capabilities.bus_mode == "raw_can"
            and not _overrides_method(self.connection, TransportConnection, "flush")
            and getattr(self.connection, "supports_nonblocking_burst_drain", True)
        ):
            deadline = self._clock() + _FLUSH_DRAIN_MAX_TIME_S
            for _ in range(_FLUSH_DRAIN_MAX_FRAMES):
                if self.connection.recv_frame(timeout_s=0.0) is None:
                    break
                if self._clock() >= deadline:
                    break
        return BridgeRpcReply.success(req_id)

    def _op_kline_write(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        self._require_mode("kline", op="kline_write")
        data = decode_b64(params.get("data_b64"), field_name="data_b64", allow_empty=True)
        strip_echo = _opt_bool(params, "strip_echo", default=True)
        written = int(self.connection.write_bytes(data, strip_echo=strip_echo))
        return BridgeRpcReply.success(req_id, written=written)

    def _op_kline_read(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        self._require_mode("kline", op="kline_read")
        size = _req_int(params, "size", min_val=0, max_val=_MAX_KLINE_READ_BYTES)
        timeout_s = _req_timeout_s(params, "timeout_ms", allow_zero=False)
        data = bytes(self.connection.read_bytes(size, timeout_s=timeout_s))
        return BridgeRpcReply.success(req_id, data_b64=encode_b64(data))

    def _op_kline_set_baudrate(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        self._require_mode("kline", op="kline_set_baudrate")
        baudrate = _req_int(params, "baudrate", min_val=1)
        self.connection.set_baudrate(baudrate)
        return BridgeRpcReply.success(req_id)

    def _op_kline_fast_init(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        self._require_mode("kline", op="kline_fast_init")
        raw_req = params.get("request_b64")
        req_bytes = (
            None
            if raw_req is None
            else decode_b64(raw_req, field_name="request_b64", allow_empty=True)
        )
        resp = self.connection.fast_init(req_bytes)
        return BridgeRpcReply.success(
            req_id,
            data_b64=None if resp is None else encode_b64(bytes(resp)),
        )

    def _op_kline_five_baud_init(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        self._require_mode("kline", op="kline_five_baud_init")
        address = _req_int(params, "address", min_val=0, max_val=0xFF)
        resp = bytes(self.connection.five_baud_init(address))
        return BridgeRpcReply.success(req_id, data_b64=encode_b64(resp))

    def _op_read_vbatt(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        del params
        if not self.capabilities.vbatt:
            return BridgeRpcReply.failure(
                req_id,
                "unsupported_op",
                "adapter does not support battery voltage readout",
            )
        volts = self.connection.read_battery_voltage()
        if volts is None:
            return BridgeRpcReply.success(req_id, volts=None)
        val = float(volts)
        if not math.isfinite(val):
            return BridgeRpcReply.failure(
                req_id,
                "transport_error",
                f"adapter returned non-finite battery voltage: {volts!r}",
            )
        return BridgeRpcReply.success(req_id, volts=val)

    def _op_set_prog_voltage(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        if not self.capabilities.prog_voltage:
            return BridgeRpcReply.failure(
                req_id,
                "unsupported_op",
                "adapter does not support programming voltage control",
            )
        pin = _req_int(params, "pin", min_val=0, max_val=_MAX_PROG_PIN)
        voltage_mv = _req_int(params, "voltage_mv", min_val=0, max_val=_MAX_PROG_VOLTAGE_MV)
        self._prog_voltage_active = True
        self.connection.set_programming_voltage(pin, voltage_mv)
        return BridgeRpcReply.success(req_id)

    def _op_disable_prog_voltage(self, req_id: int, params: Mapping[str, Any]) -> BridgeRpcReply:
        if not self.capabilities.prog_voltage:
            return BridgeRpcReply.failure(
                req_id,
                "unsupported_op",
                "adapter does not support programming voltage control",
            )
        pin = _opt_nullable_int(params, "pin", min_val=0, max_val=_MAX_PROG_PIN)
        self.connection.disable_programming_voltage(pin)
        if pin is None:
            self._prog_voltage_active = False
        return BridgeRpcReply.success(req_id)

    def dispatch(self, request: BridgeRpcRequest) -> BridgeRpcReply:
        """Execute one validated RPC request and always return a single ``BridgeRpcReply``."""
        handlers: dict[str, Callable[[int, Mapping[str, Any]], BridgeRpcReply]] = {
            "isotp_request": self._op_isotp_request,
            "isotp_send": self._op_isotp_send,
            "isotp_recv": self._op_isotp_recv,
            "isotp_bulk_begin": self._op_isotp_bulk_begin,
            "isotp_bulk_end": self._op_isotp_bulk_end,
            "can_send": self._op_can_send,
            "can_recv": self._op_can_recv,
            "flush": self._op_flush,
            "kline_write": self._op_kline_write,
            "kline_read": self._op_kline_read,
            "kline_set_baudrate": self._op_kline_set_baudrate,
            "kline_fast_init": self._op_kline_fast_init,
            "kline_five_baud_init": self._op_kline_five_baud_init,
            "read_vbatt": self._op_read_vbatt,
            "set_prog_voltage": self._op_set_prog_voltage,
            "disable_prog_voltage": self._op_disable_prog_voltage,
        }
        handler = handlers.get(request.op)
        if handler is None:
            return BridgeRpcReply.failure(
                request.id,
                "unknown_op",
                f"unknown transport bridge RPC operation: {request.op!r}",
            )
        with self._io_lock:
            try:
                return handler(request.id, request.params)
            except Exception as exc:  # noqa: BLE001
                code, detail = _classify_exception(exc)
                return BridgeRpcReply.failure(request.id, code, detail)

    def rollback(self) -> tuple[str, ...]:
        """Guarantee rollback of active bulk ISO-TP and programming voltage state on exit/crash."""
        errors: list[str] = []
        with self._io_lock:
            if self._bulk_stack is not None:
                stack = self._bulk_stack
                self._bulk_stack = None
                try:
                    stack.close()
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"bulk_isotp_session rollback failed: {exc}")
            self._mark_all_isotp_clients_dirty()
            self._last_isotp_key = None
            if self._prog_voltage_active:
                self._prog_voltage_active = False
                try:
                    self.connection.disable_programming_voltage(None)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"disable_programming_voltage rollback failed: {exc}")
        return tuple(errors)


__all__ = [
    "BridgeRpcDispatcher",
    "resolve_bridge_capabilities",
]
