"""Closed-vocabulary, non-PII ``error_kind`` classifiers for product analytics."""

from __future__ import annotations

import errno
import json
import re
from typing import TYPE_CHECKING

from nulz_studio_sdk.isotp_errors import IsoTpError, IsoTpTimeoutError
from nulz_studio_sdk.protocols import NegativeResponseError, ProtocolError
from nulz_studio_sdk.transport import TransportError, is_unsupported_protocol_error

if TYPE_CHECKING:
    from collections.abc import Iterator

_ERROR_KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,47}$")
_MAX_CAUSE_DEPTH = 6

# Standard SAE J2534-1 PassThru error codes (matches nulz.transport.j2534_defs).
_J2534_ERR_DEVICE_NOT_CONNECTED = 0x08
_J2534_ERR_TIMEOUT = 0x09
_J2534_ERR_DEVICE_IN_USE = 0x0E
_J2534_ERR_CHANNEL_IN_USE = 0x14

_ALLOWED_MCP_TOOL_ERROR_CODES = frozenset(
    {
        "validation_error",
        "not_found",
        "conflict",
        "safety_denied",
        "bridge_closed",
        "tool_error",
        "internal_error",
    }
)

_NRC_UNSUPPORTED = frozenset({0x11, 0x12, 0x7E, 0x7F})
_NRC_BUSY = frozenset({0x21, 0x23})

_SOURCE_DETAIL_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        (
            "does not support live",
            "does not support",
            "not_supported",
            "unsupported protocol",
            "invalid_protocol_id",
        ),
        "unsupported_protocol",
    ),
    (("not installed", "no module named", "pcan_error_nodriver"), "driver_missing"),
    (
        (
            "32-bit bridge",
            "bitness",
            "failed to load",
            "winerror 193",
            "passthrough dll",
            "j2534 dll",
        ),
        "driver_load_failed",
    ),
    (
        ("permission denied", "access denied", "errno 13", "operation not permitted"),
        "permission_denied",
    ),
    (
        ("device_in_use", "channel_in_use", "in use", "busy", "pcan_error_initialize"),
        "device_busy",
    ),
    (
        (
            "device_not_connected",
            "no such device",
            "not found",
            "no device",
            "no scanmatik",
            "no adapter",
            "channel is not available",
            "pcan_error_illhw",
        ),
        "device_not_found",
    ),
    (
        ("disconnected", "device removed", "bridge terminated", "bridge process is closed"),
        "device_disconnected",
    ),
    (("timeout", "timed out", "no response"), "timeout"),
    (
        ("receive failed", "read failed", "write failed", "input/output error", "errno 5"),
        "io_error",
    ),
    (("unknown provider", "unknown transport", "unknown protocol"), "unknown_provider"),
    (
        ("configuration failed", "unsupported mode", "empty channel", "no serial port"),
        "invalid_config",
    ),
)

_AGENT_ERROR_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("no cli agent engine selected", "unknown cli engine", "unknown agent engine"),
        "not_configured",
    ),
    (("wrapper", ".cmd", ".bat", "shim"), "wrapper_unsupported"),
    (("idle timeout",), "idle_timeout"),
    (("timed out", "timeout"), "timeout"),
    (("cancelled", "canceled"), "cancelled"),
    (("mcp", "session grant"), "mcp_unavailable"),
    (("unauthorized", "api key", "authentication", "not logged in", "login"), "auth_error"),
    (("rate limit", "quota", "429"), "rate_limited"),
    (
        (
            "exited with code",
            "terminated unexpectedly",
            "subprocess is not running",
            "closed during initialization",
            "app-server closed",
        ),
        "process_exited",
    ),
    (("json-rpc", "rpc error", "invalid response"), "rpc_error"),
)


def sanitize_error_kind(raw: str | None, *, default: str = "") -> str:
    """Return ``raw`` if it is a safe lowercase snake_case token, else ``default``."""
    token = (raw or "").strip().lower()
    if token and _ERROR_KIND_RE.match(token):
        return token
    return default


def _iter_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    cur: BaseException | None = exc
    depth = 0
    while cur is not None and id(cur) not in seen and depth < _MAX_CAUSE_DEPTH:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ if cur.__cause__ is not None else cur.__context__
        depth += 1


def _has_mro_name(exc: BaseException, name: str) -> bool:
    return any(cls.__name__ == name for cls in type(exc).__mro__)


def _classify_j2534_error(exc: BaseException) -> str:
    status = getattr(exc, "status", None)
    if status == _J2534_ERR_TIMEOUT:
        return "timeout"
    if status == _J2534_ERR_DEVICE_NOT_CONNECTED:
        return "device_not_found"
    if status in {_J2534_ERR_DEVICE_IN_USE, _J2534_ERR_CHANNEL_IN_USE}:
        return "device_busy"
    return "transport_error"


def _classify_adapter_type_name(name: str) -> str:
    if name in {
        "Sm2DisconnectedError",
        "GsUsbDisconnectedError",
        "_GsUsbDisconnectedError",
        "UsbControlTransferHungError",
    }:
        return "device_disconnected"
    if name in {"Sm2TimeoutError", "GsUsbTimeoutError", "_GsUsbTimeoutError"}:
        return "timeout"
    if name == "Sm2UsbIoError":
        return "io_error"
    if name == "Sm2ProtocolError":
        return "protocol_error"
    return ""


def _classify_nrc(nrc: int) -> str:
    if nrc == 0x33:
        return "security_denied"
    if nrc in _NRC_UNSUPPORTED:
        return "unsupported"
    if nrc == 0x22:
        return "conditions_not_met"
    if nrc in _NRC_BUSY:
        return "ecu_busy"
    if nrc == 0x78:
        return "timeout"
    return "negative_response"


def _classify_os_error(exc: OSError) -> str:
    if isinstance(exc, PermissionError) or exc.errno in {errno.EACCES, errno.EPERM}:
        return "permission_denied"
    if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
        return "device_not_found"
    if exc.errno == errno.EBUSY:
        return "device_busy"
    if exc.errno == errno.ENODEV:
        return "device_disconnected"
    return "io_error"


def _classify_detail_text(detail: str) -> str:
    low = detail.strip().lower()
    if not low:
        return ""
    for markers, kind in _SOURCE_DETAIL_RULES:
        if any(marker in low for marker in markers):
            return kind
    return ""


def _classify_source_exc_node(cur: BaseException, *, stage: str) -> str:
    result = ""
    if isinstance(cur, NegativeResponseError):
        result = "negative_response"
    elif isinstance(cur, (IsoTpTimeoutError, TimeoutError)):
        result = "timeout"
    elif is_unsupported_protocol_error(cur):
        result = "unsupported_protocol"
    elif isinstance(cur, TransportError) and _has_mro_name(cur, "J2534Error"):
        result = _classify_j2534_error(cur)
    elif adapter_kind := _classify_adapter_type_name(type(cur).__name__):
        result = adapter_kind
    elif isinstance(cur, KeyError) and stage not in {"demo_init", "demo_step"}:
        result = "unknown_provider"
    elif isinstance(cur, ImportError):
        result = "driver_missing"
    elif isinstance(cur, OSError):
        result = _classify_os_error(cur)
    elif stage in {"demo_init", "demo_step"}:
        result = "invalid_config" if isinstance(cur, (ValueError, TypeError)) else "demo_error"
    return result


def _classify_source_exc_fallback(exc: BaseException, *, stage: str) -> str:
    for cur in _iter_exception_chain(exc):
        if isinstance(cur, ProtocolError):
            return "ecu_init_failed" if stage == "ecu_init" else "protocol_error"
        if isinstance(cur, IsoTpError):
            return "protocol_error"
        if isinstance(cur, TransportError):
            detail_kind = _classify_detail_text(str(cur))
            return detail_kind or "transport_error"
        if isinstance(cur, (ValueError, TypeError)):
            return "invalid_config"
    return ""


def _classify_source_exc_chain(exc: BaseException, *, stage: str) -> str:
    for cur in _iter_exception_chain(exc):
        if specific := _classify_source_exc_node(cur, stage=stage):
            return specific
    if stage in {"demo_init", "demo_step"}:
        return "demo_error"
    return _classify_detail_text(str(exc)) or _classify_source_exc_fallback(exc, stage=stage)


def classify_source_error(
    exc: BaseException | None = None,
    *,
    detail: str = "",
    stage: str = "",
    explicit_kind: str = "",
) -> str:
    """Map source connection/runtime errors to a closed non-PII ``error_kind``."""
    if safe_explicit := sanitize_error_kind(explicit_kind):
        return safe_explicit
    if exc is not None and (from_exc := _classify_source_exc_chain(exc, stage=stage)):
        return from_exc
    if detail_kind := _classify_detail_text(detail):
        return detail_kind
    return "demo_error" if stage in {"demo_init", "demo_step"} else "source_error"


def _classify_diagnostic_exc_node(cur: BaseException) -> str:
    result = ""
    if isinstance(cur, NegativeResponseError):
        result = _classify_nrc(int(cur.nrc))
    elif isinstance(cur, (IsoTpTimeoutError, TimeoutError)):
        result = "timeout"
    elif isinstance(cur, ProtocolError) and _has_mro_name(cur, "ConfirmationRequiredError"):
        result = "confirmation_required"
    elif is_unsupported_protocol_error(cur):
        result = "unsupported_protocol"
    elif isinstance(cur, TransportError) and _has_mro_name(cur, "J2534Error"):
        result = _classify_j2534_error(cur)
    elif adapter_kind := _classify_adapter_type_name(type(cur).__name__):
        result = adapter_kind
    elif isinstance(cur, PermissionError):
        result = "permission_denied"
    elif isinstance(cur, FileNotFoundError):
        result = "not_found"
    elif isinstance(cur, OSError):
        result = "io_error"
    return result


def classify_diagnostic_error(exc: BaseException) -> str:
    """Map DTC and ECU Tools exceptions to a closed non-PII ``error_kind``."""
    for cur in _iter_exception_chain(exc):
        specific = _classify_diagnostic_exc_node(cur)
        if specific:
            return specific
    for cur in _iter_exception_chain(exc):
        if isinstance(cur, TransportError):
            return "transport_error"
        if isinstance(cur, IsoTpError):
            return "isotp_error"
        if isinstance(cur, ProtocolError):
            return "protocol_error"
        if isinstance(cur, (ValueError, TypeError)):
            return "invalid_input"
    return "unexpected_error"


def _extract_mcp_tool_error_code(result: dict[str, object]) -> str:
    content = result.get("content")
    if not isinstance(content, list) or not content:
        return "tool_error"
    first = content[0]
    if not isinstance(first, dict):
        return "tool_error"
    raw_text = first.get("text")
    if not isinstance(raw_text, str) or not raw_text:
        return "tool_error"
    try:
        parsed = json.loads(raw_text)
    except (ValueError, TypeError):
        return "tool_error"
    if isinstance(parsed, dict):
        code = sanitize_error_kind(str(parsed.get("code", "")))
        if code in _ALLOWED_MCP_TOOL_ERROR_CODES:
            return code
    return "tool_error"


_JSONRPC_CODE_KINDS: dict[int, str] = {
    -32600: "invalid_request",
    -32601: "method_not_found",
    -32603: "internal_error",
}


def classify_mcp_error(response: object) -> str:
    """Map an MCP JSON-RPC error or tool ``isError`` response to a closed ``error_kind``."""
    if not isinstance(response, dict):
        return ""
    err = response.get("error")
    if isinstance(err, dict):
        code = err.get("code")
        msg = str(err.get("message", "") or "")
        if code == -32602:
            return "unknown_tool" if msg.startswith("Unknown tool:") else "invalid_params"
        return (
            _JSONRPC_CODE_KINDS.get(code, "jsonrpc_error")
            if isinstance(code, int)
            else "jsonrpc_error"
        )
    result = response.get("result")
    if isinstance(result, dict) and result.get("isError"):
        return _extract_mcp_tool_error_code(result)
    return ""


def _classify_engine_error(exc: BaseException) -> str:
    if bool(getattr(exc, "recoverable_thread", False)):
        return "thread_missing"
    low = str(exc).strip().lower()
    for markers, kind in _AGENT_ERROR_RULES:
        if any(marker in low for marker in markers):
            return kind
    if "not found" in low and ("binary" in low or "cli" in low or "executable" in low):
        return "binary_not_found"
    return "engine_error"


def classify_agent_error(exc: BaseException) -> str:
    """Map chat agent turn failures to a closed non-PII ``error_kind``."""
    kind = "unexpected_error"
    if isinstance(exc, TimeoutError):
        kind = "timeout"
    elif isinstance(exc, PermissionError):
        kind = "permission_denied"
    elif isinstance(exc, FileNotFoundError):
        kind = "binary_not_found"
    elif _has_mro_name(exc, "EngineError"):
        kind = _classify_engine_error(exc)
    elif isinstance(exc, OSError):
        kind = "io_error"
    elif isinstance(exc, (ValueError, TypeError)):
        kind = "invalid_input"
    return kind


__all__ = [
    "classify_agent_error",
    "classify_diagnostic_error",
    "classify_mcp_error",
    "classify_source_error",
    "sanitize_error_kind",
]
