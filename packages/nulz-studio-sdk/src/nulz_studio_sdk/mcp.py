"""Pure-stdlib JSON-RPC 2.0 MCP protocol dispatcher, tool registry, and activity model."""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from nulz_studio_sdk.mcp_errors import McpToolError, SafetyDeniedError, ValidationError

_LOGGER = logging.getLogger(__name__)

SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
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
BUILTIN_TOOL_OWNER = "builtin"


@dataclass(frozen=True)
class ToolActivity:
    """Structured tool invocation event emitted for embedded chat activity logs."""

    tool: str
    text: str
    status: Literal["ok", "error"]
    duration_ms: float
    input_json: str | None = None
    output_json: str | None = None


ActivityListener = Callable[[ToolActivity], None]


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


def _normalize_owner_id(owner_id: str | None) -> str:
    if owner_id is None:
        return BUILTIN_TOOL_OWNER
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("owner_id must be a non-empty string")
    return owner_id.strip()


def _validate_tool_spec(spec: ToolSpec) -> str:
    if not spec.name or not isinstance(spec.name, str):
        raise ValueError("tool name must be a non-empty string")
    return spec.name


class ToolRegistry:
    """Thread-safe ordered registry of MCP tools with owner tracking and read-only filtering."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tools: dict[str, ToolSpec] = {}
        self._owners: dict[str, str] = {}
        self._snapshot: tuple[ToolSpec, ...] = ()
        self._protected_names: frozenset[str] = frozenset()

    def protect_names(self, names: Iterable[str]) -> None:
        """Mark ``names`` as protected builtin tool names immune to non-builtin mutation."""
        cleaned = {name for name in names if name}
        if not cleaned:
            return
        with self._lock:
            self._protected_names = self._protected_names | frozenset(cleaned)

    def protected_names(self) -> frozenset[str]:
        """Return the set of protected builtin MCP tool names."""
        return self._protected_names

    def owner_of(self, name: str) -> str | None:
        """Return the owner identifier currently holding ``name``, or ``None``."""
        return self._owners.get(name)

    def list_owners(self) -> tuple[str, ...]:
        """Return sorted owner identifiers currently holding at least one registered tool."""
        owners = self._owners
        return tuple(sorted(set(owners.values())))

    def register(
        self,
        spec: ToolSpec,
        *,
        replace: bool = False,
        owner_id: str | None = None,
    ) -> None:
        name = _validate_tool_spec(spec)
        owner = _normalize_owner_id(owner_id)
        with self._lock:
            if name in self._protected_names and owner != BUILTIN_TOOL_OWNER:
                raise ValueError(f"cannot register protected builtin MCP tool name: {name!r}")
            existing_owner = self._owners.get(name)
            if existing_owner is not None:
                if existing_owner != owner:
                    raise ValueError(
                        f"MCP tool name {name!r} is already owned by {existing_owner!r}"
                    )
                if not replace:
                    raise ValueError(f"duplicate MCP tool name: {name!r}")
            next_tools = dict(self._tools)
            next_owners = dict(self._owners)
            next_tools[name] = spec
            next_owners[name] = owner
            self._tools = next_tools
            self._owners = next_owners
            self._snapshot = tuple(next_tools.values())

    def unregister(self, name: str, *, owner_id: str | None = None) -> bool:
        """Remove a single tool by ``name`` atomically, honoring protection and ownership."""
        with self._lock:
            if name not in self._tools:
                return False
            existing_owner = self._owners.get(name)
            if owner_id is not None:
                owner = _normalize_owner_id(owner_id)
                if name in self._protected_names and owner != BUILTIN_TOOL_OWNER:
                    raise ValueError(f"cannot unregister protected builtin MCP tool name: {name!r}")
                if existing_owner != owner:
                    raise ValueError(
                        f"MCP tool {name!r} is owned by {existing_owner!r}, not {owner!r}"
                    )
            elif name in self._protected_names:
                raise ValueError(f"cannot unregister protected builtin MCP tool name: {name!r}")
            next_tools = dict(self._tools)
            next_owners = dict(self._owners)
            del next_tools[name]
            next_owners.pop(name, None)
            self._tools = next_tools
            self._owners = next_owners
            self._snapshot = tuple(next_tools.values())
            return True

    def unregister_owner(self, owner_id: str) -> tuple[str, ...]:
        """Atomically remove every tool owned by non-builtin ``owner_id``."""
        owner = _normalize_owner_id(owner_id)
        if owner == BUILTIN_TOOL_OWNER:
            raise ValueError("cannot bulk-unregister builtin MCP tools")
        with self._lock:
            removed = tuple(
                name
                for name, item_owner in self._owners.items()
                if item_owner == owner and name not in self._protected_names
            )
            if not removed:
                return ()
            removed_set = set(removed)
            next_tools = {k: v for k, v in self._tools.items() if k not in removed_set}
            next_owners = {k: v for k, v in self._owners.items() if k not in removed_set}
            self._tools = next_tools
            self._owners = next_owners
            self._snapshot = tuple(next_tools.values())
            return removed

    def replace_owner_tools(
        self,
        owner_id: str,
        specs: Iterable[ToolSpec],
    ) -> tuple[str, ...]:
        """Atomically replace all tools belonging to ``owner_id`` with ``specs``."""
        owner = _normalize_owner_id(owner_id)
        applied = self.replace_owners_tools({owner: specs})
        return applied.get(owner, ())

    @staticmethod
    def _normalize_owner_batch(
        specs_by_owner: Mapping[str, Iterable[ToolSpec]],
        clear_owners: Iterable[str],
    ) -> tuple[dict[str, tuple[ToolSpec, ...]], set[str]]:
        normalized_specs: dict[str, tuple[ToolSpec, ...]] = {}
        incoming_owner_by_name: dict[str, str] = {}
        for raw_owner, raw_specs in specs_by_owner.items():
            owner = _normalize_owner_id(raw_owner)
            if owner == BUILTIN_TOOL_OWNER:
                raise ValueError("cannot bulk-replace builtin MCP tools")
            validated: list[ToolSpec] = []
            for spec in raw_specs:
                name = _validate_tool_spec(spec)
                if name in incoming_owner_by_name:
                    raise ValueError(f"duplicate MCP tool name: {name!r}")
                incoming_owner_by_name[name] = owner
                validated.append(spec)
            normalized_specs[owner] = tuple(validated)

        normalized_clear: set[str] = set()
        for raw_owner in clear_owners:
            owner = _normalize_owner_id(raw_owner)
            if owner == BUILTIN_TOOL_OWNER:
                raise ValueError("cannot bulk-unregister builtin MCP tools")
            normalized_clear.add(owner)
        return normalized_specs, normalized_clear

    def _validate_batch_conflicts_unlocked(
        self,
        normalized_specs: Mapping[str, tuple[ToolSpec, ...]],
        affected_owners: set[str],
    ) -> None:
        for specs in normalized_specs.values():
            for spec in specs:
                if spec.name in self._protected_names:
                    raise ValueError(
                        f"cannot register protected builtin MCP tool name: {spec.name!r}"
                    )
                existing_owner = self._owners.get(spec.name)
                if existing_owner is not None and existing_owner not in affected_owners:
                    raise ValueError(
                        f"MCP tool name {spec.name!r} is already owned by {existing_owner!r}"
                    )

    def replace_owners_tools(
        self,
        specs_by_owner: Mapping[str, Iterable[ToolSpec]],
        *,
        clear_owners: Iterable[str] = (),
    ) -> dict[str, tuple[str, ...]]:
        """Atomically replace/clear tools across multiple non-builtin owners in one swap."""
        normalized_specs, normalized_clear = self._normalize_owner_batch(
            specs_by_owner, clear_owners
        )
        affected_owners = set(normalized_specs.keys()) | normalized_clear
        with self._lock:
            self._validate_batch_conflicts_unlocked(normalized_specs, affected_owners)
            next_tools: dict[str, ToolSpec] = {}
            next_owners: dict[str, str] = {}
            for name, spec in self._tools.items():
                existing_owner = self._owners.get(name, BUILTIN_TOOL_OWNER)
                if existing_owner in affected_owners and name not in self._protected_names:
                    continue
                next_tools[name] = spec
                next_owners[name] = existing_owner
            for owner, specs in normalized_specs.items():
                for spec in specs:
                    next_tools[spec.name] = spec
                    next_owners[spec.name] = owner
            self._tools = next_tools
            self._owners = next_owners
            self._snapshot = tuple(next_tools.values())
        return {
            owner: tuple(spec.name for spec in specs) for owner, specs in normalized_specs.items()
        }

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def list_specs(self, *, read_only: bool = False) -> tuple[ToolSpec, ...]:
        snap = self._snapshot
        if read_only:
            return tuple(spec for spec in snap if spec.read_only)
        return snap


def _jsonrpc_error(ident: object, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": ident,
        "error": {"code": code, "message": message},
    }


def _validate_finite_json(value: object, path: str = "arguments") -> None:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationError(f"{path} must be a finite number, got {value!r}")
    elif isinstance(value, dict):
        for k, v in value.items():
            _validate_finite_json(v, f"{path}.{k}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _validate_finite_json(item, f"{path}[{idx}]")


def _is_finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


_SCHEMA_TYPE_CHECKS: dict[str, Callable[[object], bool]] = {
    "null": lambda v: v is None,
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": _is_finite_number,
    "string": lambda v: isinstance(v, str),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def _matches_schema_type(value: object, expected: str) -> bool:
    checker = _SCHEMA_TYPE_CHECKS.get(expected)
    return True if checker is None else checker(value)


def _validate_schema_type_and_enum(value: object, schema: dict[str, Any], path: str) -> None:
    expected_type = schema.get("type")
    if isinstance(expected_type, str) and not _matches_schema_type(value, expected_type):
        raise ValidationError(
            f"{path} must be of type {expected_type!r}, got {type(value).__name__}"
        )
    if isinstance(expected_type, list) and not any(
        _matches_schema_type(value, t) for t in expected_type
    ):
        raise ValidationError(
            f"{path} must match one of {expected_type!r}, got {type(value).__name__}"
        )
    if "enum" in schema:
        allowed = schema["enum"]
        if not any(type(value) is type(opt) and value == opt for opt in allowed):
            raise ValidationError(f"{path} must be one of {allowed!r}")


def _validate_schema_bounds(value: object, schema: dict[str, Any], path: str) -> None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return
    min_val = schema.get("minimum")
    if isinstance(min_val, (int, float)) and value < min_val:
        raise ValidationError(f"{path} must be >= {min_val}, got {value}")
    max_val = schema.get("maximum")
    if isinstance(max_val, (int, float)) and value > max_val:
        raise ValidationError(f"{path} must be <= {max_val}, got {value}")


def _validate_value_against_schema(value: object, schema: dict[str, Any], path: str) -> None:
    _validate_schema_type_and_enum(value, schema, path)
    _validate_schema_bounds(value, schema, path)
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
                raise ValidationError(f"unexpected field(s) in {path}: {', '.join(unknown)}")
        for k, v in value.items():
            if k in props and isinstance(props[k], dict):
                _validate_value_against_schema(v, props[k], f"{path}.{k}")


def _validate_tool_arguments(schema: object, arguments: dict[str, Any]) -> None:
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
                raise ValidationError(f"unexpected argument(s): {', '.join(unknown)}")
        for k, v in arguments.items():
            if k in props and isinstance(props[k], dict):
                _validate_value_against_schema(v, props[k], k)


def _truncate_json(value: object, limit: int = MAX_ACTIVITY_JSON_CHARS) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(text) <= limit:
        return text
    return text[:limit] + f"... <truncated {len(text) - limit} chars>"


def _format_tool_result(result: object) -> dict[str, Any]:
    """Convert a Python tool return value into an MCP CallToolResult payload."""
    if isinstance(result, dict) and isinstance(result.get("content"), list) and "isError" in result:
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
        "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
        "isError": True,
    }


def _emit_activity(
    on_activity: ActivityListener | None,
    build_activity: Callable[[], ToolActivity],
) -> None:
    if on_activity is None:
        return
    try:
        activity = build_activity()
        on_activity(activity)
    except Exception:
        _LOGGER.debug("Activity listener failed", exc_info=True)


def _resolve_activity_label(spec: ToolSpec, arguments: dict[str, Any]) -> str:
    if spec.activity_label is None:
        return spec.name
    try:
        return spec.activity_label(arguments)
    except Exception:  # noqa: BLE001
        return spec.name


class McpProtocolHandler:
    """Stateless JSON-RPC 2.0 handler for MCP messages and batches."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        server_name: str = "nulz-mcp",
        server_version: str = "1.0.0",
        instructions: str = "",
    ) -> None:
        self.registry = registry
        self.server_name = server_name
        self.server_version = server_version
        self.instructions = instructions

    def handle_payload(
        self,
        payload: object,
        *,
        read_only: bool = False,
        on_activity: ActivityListener | None = None,
    ) -> object:
        """Process a single JSON-RPC message or batch; return None for notifications only."""
        if isinstance(payload, list):
            if not payload:
                return _jsonrpc_error(None, -32600, "Invalid Request")
            responses = []
            for item in payload:
                resp = self._handle_one(item, read_only=read_only, on_activity=on_activity)
                if resp is not None:
                    responses.append(resp)
            return responses or None
        return self._handle_one(payload, read_only=read_only, on_activity=on_activity)

    def _initialize_response(self, ident: object, params: dict[str, Any]) -> dict[str, Any]:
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

    def _handle_one(
        self,
        message: object,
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
            response = self._initialize_response(ident, params)
        elif method == "ping":
            response = {"jsonrpc": "2.0", "id": ident, "result": {}}
        elif method == "tools/list":
            specs = self.registry.list_specs(read_only=read_only)
            response = {
                "jsonrpc": "2.0",
                "id": ident,
                "result": {"tools": [spec.to_mcp_dict() for spec in specs]},
            }
        elif method == "tools/call":
            response = self._handle_tool_call(
                ident, params, read_only=read_only, on_activity=on_activity
            )
        else:
            response = _jsonrpc_error(ident, -32601, f"Method not found: {method}")
        return response

    def _execute_tool(
        self,
        spec: ToolSpec,
        arguments: dict[str, Any],
        *,
        on_activity: ActivityListener | None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        label = _resolve_activity_label(spec, arguments)
        try:
            _validate_tool_arguments(spec.input_schema, arguments)
            raw_result = spec.handler(arguments)
        except (McpToolError, ValidationError) as error:
            duration_ms = (time.perf_counter() - started) * 1000.0
            err_msg = str(error)
            err_code = error.code
            _emit_activity(
                on_activity,
                lambda: ToolActivity(
                    tool=spec.name,
                    text=f"{label}: {err_msg}",
                    status="error",
                    duration_ms=duration_ms,
                    input_json=_truncate_json(arguments),
                    output_json=_truncate_json({"error": err_msg, "code": err_code}),
                ),
            )
            return _format_tool_error(error)
        except Exception as error:  # noqa: BLE001
            duration_ms = (time.perf_counter() - started) * 1000.0
            err_text = f"{type(error).__name__}: {error}"
            _emit_activity(
                on_activity,
                lambda: ToolActivity(
                    tool=spec.name,
                    text=f"{label}: {err_text}",
                    status="error",
                    duration_ms=duration_ms,
                    input_json=_truncate_json(arguments),
                ),
            )
            return _format_tool_error(error)

        call_result = _format_tool_result(raw_result)
        duration_ms = (time.perf_counter() - started) * 1000.0
        _emit_activity(
            on_activity,
            lambda: ToolActivity(
                tool=spec.name,
                text=label,
                status="error" if call_result.get("isError") else "ok",
                duration_ms=duration_ms,
                input_json=_truncate_json(arguments),
                output_json=_truncate_json(raw_result),
            ),
        )
        return call_result

    def _handle_tool_call(
        self,
        ident: object,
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
            err = SafetyDeniedError(f"Tool {name!r} is mutating and disabled in read-only mode.")
            return {"jsonrpc": "2.0", "id": ident, "result": _format_tool_error(err)}

        call_result = self._execute_tool(spec, arguments, on_activity=on_activity)
        return {"jsonrpc": "2.0", "id": ident, "result": call_result}


def is_tool_call_payload(payload: object) -> bool:
    """Return True if a parsed JSON-RPC body contains any tools/call request."""
    if isinstance(payload, list):
        return any(is_tool_call_payload(item) for item in payload)
    return bool(isinstance(payload, dict) and payload.get("method") == "tools/call")


__all__ = [
    "BUILTIN_TOOL_OWNER",
    "MAX_ACTIVITY_JSON_CHARS",
    "MUTATING_ANNOTATIONS",
    "READ_ONLY_ANNOTATIONS",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "ActivityListener",
    "McpProtocolHandler",
    "ToolActivity",
    "ToolRegistry",
    "ToolSpec",
    "is_tool_call_payload",
]
