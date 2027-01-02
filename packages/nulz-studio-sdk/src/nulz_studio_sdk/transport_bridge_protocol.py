"""Wire protocol v1 models, validation, framing, and contract vector loader for stdio bridge."""

from __future__ import annotations

import base64
import binascii
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, cast

TRANSPORT_BRIDGE_VERSION: int = 1
DEFAULT_MAX_LINE_BYTES: int = 1_048_576

BridgeBusMode = Literal["raw_can", "hw_isotp", "kline"]
VALID_BUS_MODES: tuple[BridgeBusMode, ...] = ("raw_can", "hw_isotp", "kline")

BridgeErrorCode = Literal[
    "invalid_request",
    "unknown_op",
    "invalid_params",
    "unsupported_mode",
    "unsupported_op",
    "timeout",
    "nrc78_limit",
    "isotp_error",
    "transport_error",
    "cancelled",
    "bulk_state_error",
    "internal_error",
]
VALID_ERROR_CODES: tuple[BridgeErrorCode, ...] = (
    "invalid_request",
    "unknown_op",
    "invalid_params",
    "unsupported_mode",
    "unsupported_op",
    "timeout",
    "nrc78_limit",
    "isotp_error",
    "transport_error",
    "cancelled",
    "bulk_state_error",
    "internal_error",
)

VALID_BRIDGE_OPS: tuple[str, ...] = (
    "isotp_request",
    "isotp_send",
    "isotp_recv",
    "isotp_bulk_begin",
    "isotp_bulk_end",
    "can_send",
    "can_recv",
    "flush",
    "kline_write",
    "kline_read",
    "kline_set_baudrate",
    "kline_fast_init",
    "kline_five_baud_init",
    "read_vbatt",
    "set_prog_voltage",
    "disable_prog_voltage",
)

VALID_EVENT_NAMES: tuple[str, ...] = ("stage", "progress", "result")

BridgeOutcomeKind = Literal[
    "ok",
    "invalid_args",
    "preflight_failed",
    "transport_error",
    "ecu_rejected",
    "verification_failed",
    "cancelled",
    "protocol_error",
    "crash",
    "failed",
]
VALID_OUTCOME_KINDS: tuple[BridgeOutcomeKind, ...] = (
    "ok",
    "invalid_args",
    "preflight_failed",
    "transport_error",
    "ecu_rejected",
    "verification_failed",
    "cancelled",
    "protocol_error",
    "crash",
    "failed",
)

_EMPTY_MAP: Mapping[str, Any] = MappingProxyType({})
_RESERVED_REPLY_KEYS: frozenset[str] = frozenset({"type", "id", "ok", "error_code", "error"})
_BUS_MODE_FLAGS: dict[BridgeBusMode, tuple[bool, bool, bool]] = {
    "raw_can": (True, False, False),
    "hw_isotp": (False, True, False),
    "kline": (False, False, True),
}


class BridgeProtocolError(ValueError):
    """Raised when a transport bridge wire message violates protocol v1 framing or schema."""

    def __init__(
        self,
        message: str,
        *,
        error_code: BridgeErrorCode = "invalid_request",
        rpc_id: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code: BridgeErrorCode = error_code
        self.rpc_id: int | None = rpc_id


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise BridgeProtocolError(
            f"{name} must be a bool, got {type(value).__name__}",
            error_code="invalid_params",
        )
    return value


def _require_rpc_id(value: object, name: str = "id") -> int:
    if not _is_strict_int(value) or int(cast("int", value)) < 1:
        raise BridgeProtocolError(
            f"{name} must be an integer >= 1, got {value!r}",
            error_code="invalid_request",
        )
    return int(cast("int", value))


def _freeze_mapping(raw: Mapping[str, Any] | None, name: str) -> Mapping[str, Any]:
    if raw is None:
        return _EMPTY_MAP
    if not isinstance(raw, dict) and not hasattr(raw, "items"):
        raise BridgeProtocolError(
            f"{name} must be a JSON object, got {type(raw).__name__}",
            error_code="invalid_params",
        )
    copied: dict[str, Any] = {}
    for key, val in raw.items():
        if not isinstance(key, str):
            raise BridgeProtocolError(
                f"{name} keys must be strings, got {type(key).__name__}",
                error_code="invalid_params",
            )
        copied[key] = val
    return MappingProxyType(copied) if copied else _EMPTY_MAP


def encode_b64(data: bytes | bytearray | memoryview) -> str:
    """Encode raw bytes using standard RFC 4648 base64 ASCII text."""
    return base64.b64encode(bytes(data)).decode("ascii")


def decode_b64(
    raw: object,
    *,
    field_name: str,
    allow_empty: bool = True,
    max_bytes: int | None = None,
) -> bytes:
    """Strictly decode a standard RFC 4648 base64 string into bytes."""
    if not isinstance(raw, str):
        raise BridgeProtocolError(
            f"{field_name} must be a base64 string, got {type(raw).__name__}",
            error_code="invalid_params",
        )
    try:
        ascii_raw = raw.encode("ascii")
        decoded = base64.b64decode(ascii_raw, validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise BridgeProtocolError(
            f"{field_name} is not valid base64: {exc}",
            error_code="invalid_params",
        ) from exc
    if not allow_empty and not decoded:
        raise BridgeProtocolError(
            f"{field_name} cannot be empty",
            error_code="invalid_params",
        )
    if max_bytes is not None and len(decoded) > max_bytes:
        raise BridgeProtocolError(
            f"{field_name} length {len(decoded)} exceeds max {max_bytes} bytes",
            error_code="invalid_params",
        )
    return decoded


def encode_json_line(payload: Mapping[str, Any]) -> bytes:
    """Serialize one JSON object as a compact UTF-8 LF-terminated NDJSON line."""
    text = json.dumps(
        dict(payload),
        separators=(",", ":"),
        allow_nan=False,
        ensure_ascii=False,
    )
    return f"{text}\n".encode()


@dataclass(frozen=True)
class BridgeCapabilities:
    """Active bus mode, pad byte, and feature flags advertised in ``hello.capabilities``."""

    bus_mode: BridgeBusMode
    can_frames: bool
    isotp_native: bool
    kline_bytes: bool
    vbatt: bool = False
    prog_voltage: bool = False
    pad_byte: int | None = 0

    def __post_init__(self) -> None:
        if self.bus_mode not in VALID_BUS_MODES:
            raise BridgeProtocolError(
                f"bus_mode must be one of {VALID_BUS_MODES!r}, got {self.bus_mode!r}",
                error_code="invalid_request",
            )
        for attr in ("can_frames", "isotp_native", "kline_bytes", "vbatt", "prog_voltage"):
            if not isinstance(getattr(self, attr), bool):
                raise BridgeProtocolError(
                    f"capabilities.{attr} must be a bool",
                    error_code="invalid_request",
                )
        expected = _BUS_MODE_FLAGS[self.bus_mode]
        actual = (self.can_frames, self.isotp_native, self.kline_bytes)
        if actual != expected:
            raise BridgeProtocolError(
                f"capabilities flags (can_frames={self.can_frames}, "
                f"isotp_native={self.isotp_native}, kline_bytes={self.kline_bytes}) "
                f"violate mode isolation for bus_mode={self.bus_mode!r}",
                error_code="invalid_request",
            )
        if self.pad_byte is not None and (
            not _is_strict_int(self.pad_byte) or not (0 <= int(self.pad_byte) <= 0xFF)
        ):
            raise BridgeProtocolError(
                f"capabilities.pad_byte must be null or int in 0..255, got {self.pad_byte!r}",
                error_code="invalid_request",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "bus_mode": self.bus_mode,
            "can_frames": self.can_frames,
            "isotp_native": self.isotp_native,
            "kline_bytes": self.kline_bytes,
            "vbatt": self.vbatt,
            "prog_voltage": self.prog_voltage,
            "pad_byte": self.pad_byte,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> BridgeCapabilities:
        if not isinstance(raw, Mapping):
            raise BridgeProtocolError(
                f"capabilities must be a JSON object, got {type(raw).__name__}",
                error_code="invalid_request",
            )
        bus_mode = raw.get("bus_mode")
        if bus_mode not in VALID_BUS_MODES:
            raise BridgeProtocolError(
                f"capabilities.bus_mode must be one of {VALID_BUS_MODES!r}, got {bus_mode!r}",
                error_code="invalid_request",
            )
        if "pad_byte" not in raw:
            raise BridgeProtocolError(
                "capabilities requires 'pad_byte' (int 0..255 or null)",
                error_code="invalid_request",
            )
        return cls(
            bus_mode=cast("BridgeBusMode", bus_mode),
            can_frames=_require_bool(raw.get("can_frames"), "capabilities.can_frames"),
            isotp_native=_require_bool(raw.get("isotp_native"), "capabilities.isotp_native"),
            kline_bytes=_require_bool(raw.get("kline_bytes"), "capabilities.kline_bytes"),
            vbatt=_require_bool(raw.get("vbatt"), "capabilities.vbatt"),
            prog_voltage=_require_bool(raw.get("prog_voltage"), "capabilities.prog_voltage"),
            pad_byte=raw["pad_byte"],
        )


def encode_hello(capabilities: BridgeCapabilities) -> dict[str, Any]:
    """Build the Host -> Child ``hello`` handshake message for wire protocol v1."""
    return {
        "type": "hello",
        "bridge_version": TRANSPORT_BRIDGE_VERSION,
        "capabilities": capabilities.to_dict(),
    }


def parse_hello_message(raw: Mapping[str, Any]) -> BridgeCapabilities:
    """Validate a Host -> Child ``hello`` wire message and return ``BridgeCapabilities``."""
    if not isinstance(raw, Mapping):
        raise BridgeProtocolError("hello message must be a JSON object")
    if raw.get("type") != "hello":
        raise BridgeProtocolError(f"expected message type 'hello', got {raw.get('type')!r}")
    version = raw.get("bridge_version")
    if not _is_strict_int(version) or int(cast("int", version)) != TRANSPORT_BRIDGE_VERSION:
        raise BridgeProtocolError(
            f"unsupported bridge_version {version!r}; expected {TRANSPORT_BRIDGE_VERSION}"
        )
    caps_raw = raw.get("capabilities")
    if not isinstance(caps_raw, Mapping):
        raise BridgeProtocolError("hello.capabilities must be a JSON object")
    return BridgeCapabilities.from_dict(caps_raw)


def encode_cancel() -> dict[str, Any]:
    """Build the Host -> Child ``cancel`` notification message."""
    return {"type": "cancel"}


@dataclass(frozen=True)
class BridgeRpcRequest:
    """Validated Child -> Host RPC request message."""

    id: int
    op: str
    params: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAP)

    def __post_init__(self) -> None:
        req_id = _require_rpc_id(self.id, "rpc.id")
        if not isinstance(self.op, str) or not self.op.strip():
            raise BridgeProtocolError(
                f"rpc.op must be a non-empty string, got {self.op!r}",
                error_code="invalid_request",
                rpc_id=req_id,
            )
        frozen_params = _freeze_mapping(self.params, "rpc.params")
        object.__setattr__(self, "id", req_id)
        object.__setattr__(self, "op", self.op.strip())
        object.__setattr__(self, "params", frozen_params)

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "type": "rpc",
            "id": self.id,
            "op": self.op,
            "params": dict(self.params),
        }

    @classmethod
    def from_wire_dict(cls, raw: Mapping[str, Any]) -> BridgeRpcRequest:
        if raw.get("type") != "rpc":
            raise BridgeProtocolError(f"expected type 'rpc', got {raw.get('type')!r}")
        req_id = _require_rpc_id(raw.get("id"), "rpc.id")
        op = raw.get("op")
        if not isinstance(op, str) or not op.strip():
            raise BridgeProtocolError(
                f"rpc.op must be a non-empty string, got {op!r}",
                error_code="invalid_request",
                rpc_id=req_id,
            )
        raw_params = raw.get("params")
        if raw_params is None:
            params: Mapping[str, Any] = _EMPTY_MAP
        elif isinstance(raw_params, Mapping):
            params = raw_params
        else:
            raise BridgeProtocolError(
                f"rpc.params must be a JSON object, got {type(raw_params).__name__}",
                error_code="invalid_params",
                rpc_id=req_id,
            )
        return cls(id=req_id, op=op.strip(), params=params)


@dataclass(frozen=True)
class BridgeRpcReply:
    """Validated Host -> Child RPC reply message (exactly one per ``rpc.id``)."""

    id: int
    ok: bool
    result: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAP)
    error_code: BridgeErrorCode | None = None
    error: str = ""

    def __post_init__(self) -> None:
        req_id = _require_rpc_id(self.id, "reply.id")
        if not isinstance(self.ok, bool):
            raise BridgeProtocolError("reply.ok must be a bool", rpc_id=req_id)
        frozen_res = _freeze_mapping(self.result, "reply.result")
        overlap = _RESERVED_REPLY_KEYS.intersection(frozen_res.keys())
        if overlap:
            raise BridgeProtocolError(
                f"reply result cannot override reserved keys: {sorted(overlap)!r}",
                rpc_id=req_id,
            )
        if self.ok:
            if self.error_code is not None or self.error:
                raise BridgeProtocolError(
                    "successful reply cannot set error_code or error",
                    rpc_id=req_id,
                )
        else:
            if self.error_code not in VALID_ERROR_CODES:
                raise BridgeProtocolError(
                    f"failed reply error_code must be one of {VALID_ERROR_CODES!r}, "
                    f"got {self.error_code!r}",
                    rpc_id=req_id,
                )
            if not isinstance(self.error, str):
                raise BridgeProtocolError("failed reply error must be a string", rpc_id=req_id)
            if frozen_res:
                raise BridgeProtocolError(
                    "failed reply cannot include success result fields",
                    rpc_id=req_id,
                )
        object.__setattr__(self, "id", req_id)
        object.__setattr__(self, "result", frozen_res)

    def to_wire_dict(self) -> dict[str, Any]:
        if self.ok:
            out: dict[str, Any] = {"type": "reply", "id": self.id, "ok": True}
            out.update(self.result)
            return out
        return {
            "type": "reply",
            "id": self.id,
            "ok": False,
            "error_code": self.error_code,
            "error": self.error,
        }

    @classmethod
    def success(cls, rpc_id: int, **fields: Any) -> BridgeRpcReply:  # noqa: ANN401
        return cls(id=rpc_id, ok=True, result=fields)

    @classmethod
    def failure(
        cls,
        rpc_id: int,
        error_code: BridgeErrorCode,
        error: str,
    ) -> BridgeRpcReply:
        return cls(id=rpc_id, ok=False, error_code=error_code, error=str(error))

    @classmethod
    def from_wire_dict(cls, raw: Mapping[str, Any]) -> BridgeRpcReply:
        if raw.get("type") != "reply":
            raise BridgeProtocolError(f"expected type 'reply', got {raw.get('type')!r}")
        req_id = _require_rpc_id(raw.get("id"), "reply.id")
        ok = _require_bool(raw.get("ok"), "reply.ok")
        if ok:
            if "error_code" in raw or "error" in raw:
                raise BridgeProtocolError(
                    "successful reply cannot contain error_code or error",
                    rpc_id=req_id,
                )
            extra = {k: v for k, v in raw.items() if k not in _RESERVED_REPLY_KEYS}
            return cls(id=req_id, ok=True, result=extra)
        code = raw.get("error_code")
        err = raw.get("error")
        if code not in VALID_ERROR_CODES:
            raise BridgeProtocolError(
                f"invalid reply.error_code {code!r}",
                rpc_id=req_id,
            )
        if not isinstance(err, str):
            raise BridgeProtocolError("reply.error must be a string", rpc_id=req_id)
        return cls(
            id=req_id,
            ok=False,
            error_code=cast("BridgeErrorCode", code),
            error=err,
        )


@dataclass(frozen=True)
class BridgeStageEvent:
    """Child -> Host ``stage`` event carrying monotonic ``point_of_no_return`` state."""

    stage: str
    point_of_no_return: bool
    message: str = ""
    extra: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAP)

    def __post_init__(self) -> None:
        if not isinstance(self.stage, str) or not self.stage.strip():
            raise BridgeProtocolError("stage event 'stage' must be a non-empty string")
        if not isinstance(self.point_of_no_return, bool):
            raise BridgeProtocolError("stage event 'point_of_no_return' must be a bool")
        if not isinstance(self.message, str):
            raise BridgeProtocolError("stage event 'message' must be a string")
        object.__setattr__(self, "stage", self.stage.strip())
        object.__setattr__(self, "extra", _freeze_mapping(self.extra, "stage.extra"))

    def to_wire_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": "event",
            "event": "stage",
            "stage": self.stage,
            "point_of_no_return": self.point_of_no_return,
        }
        if self.message:
            out["message"] = self.message
        for k, v in self.extra.items():
            out.setdefault(k, v)
        return out


@dataclass(frozen=True)
class BridgeProgressEvent:
    """Child -> Host ``progress`` event."""

    done: int
    total: int
    unit: str = "bytes"
    message: str = ""
    extra: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAP)

    def __post_init__(self) -> None:
        if not _is_strict_int(self.done) or self.done < 0:
            raise BridgeProtocolError(f"progress.done must be an int >= 0, got {self.done!r}")
        if not _is_strict_int(self.total) or self.total < 0:
            raise BridgeProtocolError(f"progress.total must be an int >= 0, got {self.total!r}")
        if not isinstance(self.unit, str) or not self.unit.strip():
            raise BridgeProtocolError("progress.unit must be a non-empty string")
        if not isinstance(self.message, str):
            raise BridgeProtocolError("progress.message must be a string")
        object.__setattr__(self, "unit", self.unit.strip())
        object.__setattr__(self, "extra", _freeze_mapping(self.extra, "progress.extra"))

    def to_wire_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": "event",
            "event": "progress",
            "done": self.done,
            "total": self.total,
            "unit": self.unit,
        }
        if self.message:
            out["message"] = self.message
        for k, v in self.extra.items():
            out.setdefault(k, v)
        return out


@dataclass(frozen=True)
class BridgeResultEvent:
    """Child -> Host terminal ``result`` event surfacing ``ecu_modified: bool | null``."""

    ok: bool
    ecu_modified: bool | None
    summary: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAP)
    error_code: str = ""
    error: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool):
            raise BridgeProtocolError("result.ok must be a bool")
        if self.ecu_modified is not None and not isinstance(self.ecu_modified, bool):
            raise BridgeProtocolError("result.ecu_modified must be a bool or None")
        if not isinstance(self.error_code, str):
            raise BridgeProtocolError("result.error_code must be a string")
        if not isinstance(self.error, str):
            raise BridgeProtocolError("result.error must be a string")
        object.__setattr__(self, "summary", _freeze_mapping(self.summary, "result.summary"))

    def to_wire_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": "event",
            "event": "result",
            "ok": self.ok,
            "ecu_modified": self.ecu_modified,
            "summary": dict(self.summary),
        }
        if self.error_code:
            out["error_code"] = self.error_code
        if self.error:
            out["error"] = self.error
        return out


BridgeEvent = BridgeStageEvent | BridgeProgressEvent | BridgeResultEvent


@dataclass(frozen=True)
class BridgeLogRecord:
    """Structured JSON-line diagnostic log record received on child ``stderr``."""

    ts: float | None
    level: str
    msg: str
    fields: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAP)

    def __post_init__(self) -> None:
        if self.ts is not None and (
            isinstance(self.ts, bool)
            or not isinstance(self.ts, (int, float))
            or not math.isfinite(float(self.ts))
        ):
            raise BridgeProtocolError(f"log.ts must be a finite number or None, got {self.ts!r}")
        if not isinstance(self.level, str) or not self.level.strip():
            raise BridgeProtocolError("log.level must be a non-empty string")
        if not isinstance(self.msg, str):
            raise BridgeProtocolError("log.msg must be a string")
        object.__setattr__(self, "ts", None if self.ts is None else float(self.ts))
        object.__setattr__(self, "level", self.level.strip().lower())
        object.__setattr__(self, "fields", _freeze_mapping(self.fields, "log.fields"))


@dataclass(frozen=True)
class BridgeRawStderrLine:
    """Non-JSON plain-text diagnostic line preserved verbatim from child ``stderr``."""

    text: str


BridgeStderrEntry = BridgeLogRecord | BridgeRawStderrLine


@dataclass(frozen=True)
class BridgeSessionResult:
    """Complete outcome of one ``TransportBridgeServer`` subprocess or stream session."""

    returncode: int
    outcome_kind: BridgeOutcomeKind
    result: BridgeResultEvent | None = None
    ecu_modified: bool | None = None
    point_of_no_return: bool = False
    cancel_requested: bool = False
    cancel_sent: bool = False
    events: tuple[BridgeEvent, ...] = ()
    stderr_logs: tuple[BridgeLogRecord, ...] = ()
    stderr_raw_lines: tuple[str, ...] = ()
    stderr_entries: tuple[BridgeStderrEntry, ...] = ()
    protocol_errors: tuple[str, ...] = ()
    rpc_count: int = 0

    @property
    def ok(self) -> bool:
        return self.outcome_kind == "ok"


from nulz_studio_sdk._transport_bridge_codecs import (  # noqa: E402
    classify_bridge_outcome,
    load_transport_bridge_v1_vectors,
    parse_child_stdout_message,
    parse_stderr_line,
)

__all__ = [
    "DEFAULT_MAX_LINE_BYTES",
    "TRANSPORT_BRIDGE_VERSION",
    "VALID_BRIDGE_OPS",
    "VALID_BUS_MODES",
    "VALID_ERROR_CODES",
    "VALID_EVENT_NAMES",
    "VALID_OUTCOME_KINDS",
    "BridgeBusMode",
    "BridgeCapabilities",
    "BridgeErrorCode",
    "BridgeEvent",
    "BridgeLogRecord",
    "BridgeOutcomeKind",
    "BridgeProgressEvent",
    "BridgeProtocolError",
    "BridgeRawStderrLine",
    "BridgeResultEvent",
    "BridgeRpcReply",
    "BridgeRpcRequest",
    "BridgeSessionResult",
    "BridgeStageEvent",
    "BridgeStderrEntry",
    "classify_bridge_outcome",
    "decode_b64",
    "encode_b64",
    "encode_cancel",
    "encode_hello",
    "encode_json_line",
    "load_transport_bridge_v1_vectors",
    "parse_child_stdout_message",
    "parse_hello_message",
    "parse_stderr_line",
]
