"""Pure-stdlib JSON-RPC 2.0 MCP protocol dispatcher and tool registry."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import time
from typing import Any, Callable

from tools.can_dashboard import PRODUCT_NAME, PRODUCT_SLUG, __version__
from tools.can_dashboard.mcp.errors import McpToolError, SafetyDeniedError, ValidationError
from tools.can_dashboard.mcp.grants import ActivityListener, ToolActivity

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

SERVER_INSTRUCTIONS = (
    f"{PRODUCT_NAME} dashboard MCP server. Provides live and replay telemetry "
    "inspection, raw CAN bus monitoring, event/acceleration analytics, virtual "
    "channels, ROM calibration tables and live tracker state, and workbench UI "
    "state. Large responses return immutable paginated JSON snapshots with "
    "revision, nextOffset, and next continuation arguments."
)

READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

MUTATING_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}

MAX_ACTIVITY_JSON_CHARS = 8_000


@dataclass(frozen=True)
class ToolSpec:
    """Declarative specification of one MCP tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]
    read_only: bool = True
    annotations: dict[str, bool] | None = None
    activity_label: Callable[[dict[str, Any]], str] | None = None

    def to_mcp_dict(self) -> dict[str, Any]:
        annotations = (
            dict(self.annotations)
            if self.annotations is not None
            else dict(READ_ONLY_ANNOTATIONS if self.read_only else MUTATING_ANNOTATIONS)
        )
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": annotations,
        }


class ToolRegistry:
    """Ordered registry of MCP tools with read-only filtering."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec, *, replace: bool = False) -> None:
        if not spec.name or not isinstance(spec.name, str):
            raise ValueError("tool name must be a non-empty string")
        if spec.name in self._tools and not replace:
            raise ValueError(f"duplicate MCP tool name: {spec.name!r}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def list_specs(self, *, read_only: bool = False) -> tuple[ToolSpec, ...]:
        if read_only:
            return tuple(spec for spec in self._tools.values() if spec.read_only)
        return tuple(self._tools.values())


def _jsonrpc_error(ident: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": ident,
        "error": {"code": code, "message": message},
    }


def _validate_finite_json(value: Any, path: str = "arguments") -> None:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationError(f"{path} must be a finite number, got {value!r}")
    elif isinstance(value, dict):
        for k, v in value.items():
            _validate_finite_json(v, f"{path}.{k}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _validate_finite_json(item, f"{path}[{idx}]")


def _matches_schema_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        try:
            return math.isfinite(float(value))
        except OverflowError:
            return False
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def _validate_value_against_schema(
    value: Any, schema: dict[str, Any], path: str
) -> None:
    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _matches_schema_type(value, expected_type):
            raise ValidationError(
                f"{path} must be of type {expected_type!r}, got {type(value).__name__}"
            )
    elif isinstance(expected_type, list):
        if not any(_matches_schema_type(value, t) for t in expected_type):
            raise ValidationError(
                f"{path} must match one of {expected_type!r}, got {type(value).__name__}"
            )
    if "enum" in schema:
        allowed = schema["enum"]
        if not any(
            type(value) is type(opt) and value == opt
            for opt in allowed
        ):
            raise ValidationError(f"{path} must be one of {allowed!r}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        min_val = schema.get("minimum")
        if isinstance(min_val, (int, float)) and value < min_val:
            raise ValidationError(f"{path} must be >= {min_val}, got {value}")
        max_val = schema.get("maximum")
        if isinstance(max_val, (int, float)) and value > max_val:
            raise ValidationError(f"{path} must be <= {max_val}, got {value}")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        item_schema = schema["items"]
        for idx, item in enumerate(value):
            _validate_value_against_schema(item, item_schema, f"{path}[{idx}]")
    if isinstance(value, dict) and isinstance(schema.get("properties"), dict):
        props = schema["properties"]
        for req_key in schema.get("required", ()):
            if req_key not in value:
                raise ValidationError(f"missing required field {path}.{req_key}")
        if schema.get("additionalProperties") is False:
            unknown = sorted(k for k in value if k not in props)
            if unknown:
                raise ValidationError(
                    f"unexpected field(s) in {path}: {', '.join(unknown)}"
                )
        for k, v in value.items():
            if k in props and isinstance(props[k], dict):
                _validate_value_against_schema(v, props[k], f"{path}.{k}")


def _validate_tool_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    _validate_finite_json(arguments)
    if not isinstance(schema, dict):
        return
    for req_key in schema.get("required", ()):
        if req_key not in arguments:
            raise ValidationError(f"{req_key} is required (missing required argument)")
    props = schema.get("properties")
    if isinstance(props, dict):
        if schema.get("additionalProperties") is False:
            unknown = sorted(k for k in arguments if k not in props)
            if unknown:
                raise ValidationError(
                    f"unexpected argument(s): {', '.join(unknown)}"
                )
        for k, v in arguments.items():
            if k in props and isinstance(props[k], dict):
                _validate_value_against_schema(v, props[k], k)


def _truncate_json(value: Any, limit: int = MAX_ACTIVITY_JSON_CHARS) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(text) <= limit:
        return text
    return text[:limit] + f"... <truncated {len(text) - limit} chars>"


def _format_tool_result(result: Any) -> dict[str, Any]:
    """Convert a Python tool return value into an MCP CallToolResult payload."""
    if (
        isinstance(result, dict)
        and isinstance(result.get("content"), list)
        and "isError" in result
    ):
        return result
    text = (
        result
        if isinstance(result, str)
        else json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    )
    payload: dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
        "isError": False,
    }
    if isinstance(result, dict):
        payload["structuredContent"] = result
    return payload


def _format_tool_error(error: Exception) -> dict[str, Any]:
    code = getattr(error, "code", "internal_error")
    detail = str(error) or type(error).__name__
    body = {"error": detail, "code": code}
    return {
        "content": [
            {"type": "text", "text": json.dumps(body, ensure_ascii=False)}
        ],
        "isError": True,
    }


class McpProtocolHandler:
    """Stateless JSON-RPC 2.0 handler for MCP messages and batches."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        server_name: str = PRODUCT_SLUG,
        server_version: str = __version__,
        instructions: str = SERVER_INSTRUCTIONS,
    ) -> None:
        self.registry = registry
        self.server_name = server_name
        self.server_version = server_version
        self.instructions = instructions

    def handle_payload(
        self,
        payload: Any,
        *,
        read_only: bool = False,
        on_activity: ActivityListener | None = None,
    ) -> Any:
        """Process a single JSON-RPC message or batch; return None for notifications only."""
        if isinstance(payload, list):
            if not payload:
                return _jsonrpc_error(None, -32600, "Invalid Request")
            responses = []
            for item in payload:
                resp = self._handle_one(
                    item, read_only=read_only, on_activity=on_activity
                )
                if resp is not None:
                    responses.append(resp)
            return responses if responses else None
        return self._handle_one(payload, read_only=read_only, on_activity=on_activity)

    def _handle_one(
        self,
        message: Any,
        *,
        read_only: bool,
        on_activity: ActivityListener | None,
    ) -> dict[str, Any] | None:
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or not isinstance(message.get("method"), str)
        ):
            ident = message.get("id") if isinstance(message, dict) else None
            return _jsonrpc_error(ident, -32600, "Invalid Request")

        method = message["method"]
        if "id" not in message:
            return None
        ident = message.get("id")
        params = message.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _jsonrpc_error(ident, -32602, "params must be an object")

        if method == "initialize":
            requested = params.get("protocolVersion")
            negotiated = (
                requested
                if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS
                else SUPPORTED_PROTOCOL_VERSIONS[0]
            )
            return {
                "jsonrpc": "2.0",
                "id": ident,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": self.server_name,
                        "version": self.server_version,
                    },
                    "instructions": self.instructions,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": ident, "result": {}}

        if method == "tools/list":
            specs = self.registry.list_specs(read_only=read_only)
            return {
                "jsonrpc": "2.0",
                "id": ident,
                "result": {"tools": [spec.to_mcp_dict() for spec in specs]},
            }

        if method == "tools/call":
            return self._handle_tool_call(
                ident, params, read_only=read_only, on_activity=on_activity
            )

        return _jsonrpc_error(ident, -32601, f"Method not found: {method}")

    def _handle_tool_call(
        self,
        ident: Any,
        params: dict[str, Any],
        *,
        read_only: bool,
        on_activity: ActivityListener | None,
    ) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            return _jsonrpc_error(ident, -32602, "tool name must be a non-empty string")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _jsonrpc_error(ident, -32602, "arguments must be an object")

        spec = self.registry.get(name)
        if spec is None:
            return _jsonrpc_error(ident, -32602, f"Unknown tool: {name}")
        if read_only and not spec.read_only:
            err = SafetyDeniedError(
                f"Tool {name!r} is mutating and disabled in read-only mode."
            )
            return {"jsonrpc": "2.0", "id": ident, "result": _format_tool_error(err)}

        started = time.perf_counter()
        label = spec.name
        if spec.activity_label is not None:
            try:
                label = spec.activity_label(arguments)
            except Exception:
                label = spec.name

        try:
            _validate_tool_arguments(spec.input_schema, arguments)
            raw_result = spec.handler(arguments)
            call_result = _format_tool_result(raw_result)
            duration_ms = (time.perf_counter() - started) * 1000.0
            if on_activity is not None:
                try:
                    on_activity(
                        ToolActivity(
                            tool=spec.name,
                            text=label,
                            status="error" if call_result.get("isError") else "ok",
                            duration_ms=duration_ms,
                            input_json=_truncate_json(arguments),
                            output_json=_truncate_json(raw_result),
                        )
                    )
                except Exception:
                    pass
            return {"jsonrpc": "2.0", "id": ident, "result": call_result}
        except (McpToolError, ValidationError) as error:
            duration_ms = (time.perf_counter() - started) * 1000.0
            if on_activity is not None:
                try:
                    on_activity(
                        ToolActivity(
                            tool=spec.name,
                            text=f"{label}: {error}",
                            status="error",
                            duration_ms=duration_ms,
                            input_json=_truncate_json(arguments),
                            output_json=_truncate_json({"error": str(error), "code": error.code}),
                        )
                    )
                except Exception:
                    pass
            return {"jsonrpc": "2.0", "id": ident, "result": _format_tool_error(error)}
        except Exception as error:
            duration_ms = (time.perf_counter() - started) * 1000.0
            if on_activity is not None:
                try:
                    on_activity(
                        ToolActivity(
                            tool=spec.name,
                            text=f"{label}: {type(error).__name__}: {error}",
                            status="error",
                            duration_ms=duration_ms,
                            input_json=_truncate_json(arguments),
                        )
                    )
                except Exception:
                    pass
            return {"jsonrpc": "2.0", "id": ident, "result": _format_tool_error(error)}


def is_tool_call_payload(payload: Any) -> bool:
    """Return True if a parsed JSON-RPC body contains any tools/call request."""
    if isinstance(payload, list):
        return any(is_tool_call_payload(item) for item in payload)
    return isinstance(payload, dict) and payload.get("method") == "tools/call"
