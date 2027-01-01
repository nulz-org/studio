"""Loopback-only Streamable HTTP MCP server for the CAN telemetry dashboard."""

from __future__ import annotations

import contextlib
import json
import logging
import socketserver
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, NoReturn, cast
from urllib.parse import urlparse

from nulz import PRODUCT_NAME, PRODUCT_SLUG, __version__
from nulz import analytics as dashboard_analytics
from nulz.mcp._protocol_state import resolve_protocol_state
from nulz.mcp.bus_arbiter import bind_mcp_session_context
from nulz.mcp.connect_snippets import default_stdio_command
from nulz.mcp.grants import AgentGrants, AuthStore
from nulz.mcp.protocol import (
    CHAT_TOOL_NAMES,
    SERVER_INSTRUCTIONS,
    SUPPORTED_PROTOCOL_VERSIONS,
    McpProtocolHandler,
    ToolRegistry,
    is_tool_call_payload,
)
from nulz.mcp.read_result import ReadResults
from nulz.mcp.tools_can import register_can_tools
from nulz.mcp.tools_correlate import register_correlate_tools
from nulz.mcp.tools_diagnostics import register_diagnostics_tools
from nulz.mcp.tools_read import register_read_tools
from nulz.mcp.tools_write import register_write_tools
from nulz.plugins import default_plugin_host
from nulz.settings import DEFAULT_MCP_PORT

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.plugins.api import McpExtensionRegistry
    from nulz.settings import AgentSettings

_LOGGER = logging.getLogger(__name__)

LOOPBACK_HOST = "127.0.0.1"
MAX_BODY_BYTES = 10 * 1024 * 1024
CHAT_SLASH_COMMANDS: tuple[str, ...] = ("/compact", "/debug", "/selfcheck")


def _reject_json_constant(token: str) -> NoReturn:
    raise ValueError(f"Non-standard JSON constant {token!r} is not allowed")


def _parse_bearer_token(header: str | None) -> str:
    if header is None or not header:
        return ""
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return ""
    return parts[1].strip()


class _LoopbackHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        owner: DashboardMcpServer,
    ) -> None:
        self.owner = owner
        super().__init__(server_address, handler_cls)

    def server_bind(self) -> None:
        # Bypass HTTPServer.server_bind's socket.getfqdn(host), which triggers a
        # blocking reverse DNS lookup for 127.0.0.1 on macOS .local/offline hosts.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class _McpRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # Keep stdout/stderr clean; errors are routed through dashboard logging.
        del format, args

    @property
    def _owner(self) -> DashboardMcpServer:
        server = self.server
        if not isinstance(server, _LoopbackHttpServer):
            raise RuntimeError("Unexpected HTTP server type")
        return server.owner

    def _send_json(
        self,
        status: int,
        body: object,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers is not None:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def _send_empty(
        self,
        status: int,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        if extra_headers is not None:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()

    def _read_json_body(self) -> tuple[bool, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return False, (HTTPStatus.LENGTH_REQUIRED, {"error": "Content-Length required"})
        try:
            length = int(raw_len)
        except ValueError:
            return False, (HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
        if length < 0 or length > MAX_BODY_BYTES:
            return False, (
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": "Request body too large"},
            )
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            return True, json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError):
            return False, (
                HTTPStatus.BAD_REQUEST,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                },
            )

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            token = _parse_bearer_token(self.headers.get("Authorization"))
            authenticated = self._owner.auth.verify(token)
            self._send_json(HTTPStatus.OK, self._owner.health_payload(authenticated=authenticated))
            return
        if path == "/mcp":
            token = _parse_bearer_token(self.headers.get("Authorization"))
            if not self._owner.auth.verify(token):
                self._send_json(
                    HTTPStatus.UNAUTHORIZED, {"error": "Invalid or missing bearer token"}
                )
                return
            # Stateless Streamable HTTP: SSE push streams are not required for tools/call.
            self._send_empty(HTTPStatus.METHOD_NOT_ALLOWED, extra_headers={"Allow": "POST, DELETE"})
            return
        if path.startswith("/agent-mcp/"):
            server_name = path[len("/agent-mcp/") :].strip("/")
            token = _parse_bearer_token(self.headers.get("Authorization"))
            if self._owner.grants.find(token) is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid agent grant token"})
                return
            if self._owner.resolve_agent_server(server_name) is None:
                self._send_json(
                    HTTPStatus.NOT_FOUND, {"error": f"Unknown MCP server {server_name!r}"}
                )
                return
            self._send_empty(HTTPStatus.METHOD_NOT_ALLOWED, extra_headers={"Allow": "POST, DELETE"})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path == "/mcp":
            token = _parse_bearer_token(self.headers.get("Authorization"))
            if not self._owner.auth.verify(token):
                self._send_json(
                    HTTPStatus.UNAUTHORIZED, {"error": "Invalid or missing bearer token"}
                )
                return
            self._send_empty(HTTPStatus.NO_CONTENT)
            return
        if path.startswith("/agent-mcp/"):
            token = _parse_bearer_token(self.headers.get("Authorization"))
            if self._owner.grants.find(token) is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid agent grant token"})
                return
            self._send_empty(HTTPStatus.NO_CONTENT)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        try:
            self._handle_post()
        except Exception as error:  # noqa: BLE001
            dashboard_analytics.capture_exception(error, source="mcp_server", handled=True)
            with contextlib.suppress(OSError):
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32603, "message": f"Internal server error: {error}"},
                    },
                )

    @staticmethod
    def _is_jsonrpc_notification(item: object) -> bool:
        return bool(
            isinstance(item, dict)
            and item.get("jsonrpc") == "2.0"
            and isinstance(item.get("method"), str)
            and "id" not in item
        )

    def _track_one_tool_call(
        self,
        item: object,
        item_response: object,
        *,
        is_dashboard: bool,
    ) -> None:
        if not isinstance(item, dict) or item.get("method") != "tools/call":
            return
        if self._is_jsonrpc_notification(item):
            return
        params = item.get("params")
        raw_name = params.get("name") if isinstance(params, dict) else ""
        if not isinstance(raw_name, str) or not raw_name.strip():
            return
        tool_name = (
            raw_name
            if (is_dashboard and raw_name in self._owner.tracked_builtin_tool_names)
            else "plugin_tool"
        )
        outcome = "ok"
        error_kind = ""
        if isinstance(item_response, dict):
            result = item_response.get("result")
            if "error" in item_response or (isinstance(result, dict) and result.get("isError")):
                outcome = "error"
                error_kind = dashboard_analytics.classify_mcp_error(item_response)
        props: dict[str, object] = {"tool_name": tool_name, "outcome": outcome}
        if error_kind:
            props["error_kind"] = error_kind
        dashboard_analytics.track("mcp_tool_called", props)

    def _track_tool_call(
        self,
        payload: object,
        response: object,
        *,
        is_dashboard: bool,
    ) -> None:
        if not is_tool_call_payload(payload):
            return
        if isinstance(payload, dict):
            self._track_one_tool_call(payload, response, is_dashboard=is_dashboard)
            return
        if isinstance(payload, list):
            resp_list = response if isinstance(response, list) else []
            resp_idx = 0
            for item in payload:
                if self._is_jsonrpc_notification(item):
                    continue
                item_resp = resp_list[resp_idx] if resp_idx < len(resp_list) else None
                resp_idx += 1
                self._track_one_tool_call(item, item_resp, is_dashboard=is_dashboard)

    def _send_protocol_response(self, response: object) -> None:
        if response is None:
            self._send_empty(HTTPStatus.ACCEPTED)
            return
        self._send_json(
            HTTPStatus.OK,
            response,
            extra_headers={"MCP-Protocol-Version": SUPPORTED_PROTOCOL_VERSIONS[0]},
        )

    def _handle_post_mcp(self, token: str) -> None:
        if not self._owner.auth.verify(token):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid or missing bearer token"})
            return
        ok, payload = self._read_json_body()
        if not ok:
            status, err_body = payload
            self._send_json(status, err_body)
            return
        with bind_mcp_session_context(None):
            response = self._owner.protocol.handle_payload(payload, read_only=False)
        self._track_tool_call(payload, response, is_dashboard=True)
        self._send_protocol_response(response)

    def _handle_post_agent_mcp(self, server_name: str, token: str) -> None:
        grant = self._owner.grants.find(token)
        if grant is None:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid agent grant token"})
            return
        handler = self._owner.resolve_agent_server(server_name)
        if handler is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown MCP server {server_name!r}"})
            return
        ok, payload = self._read_json_body()
        if not ok:
            status, err_body = payload
            self._send_json(status, err_body)
            return
        if is_tool_call_payload(payload) and not self._owner.grants.is_active(token):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "No active agent turn for tool call"})
            return
        with bind_mcp_session_context(grant.session_id):
            response = handler.handle_payload(
                payload,
                read_only=grant.read_only,
                on_activity=grant.on_activity,
            )
        self._track_tool_call(payload, response, is_dashboard=(handler is self._owner.protocol))
        self._send_protocol_response(response)

    def _handle_post(self) -> None:
        path = urlparse(self.path).path
        token = _parse_bearer_token(self.headers.get("Authorization"))
        if path == "/mcp":
            self._handle_post_mcp(token)
            return
        if path.startswith("/agent-mcp/"):
            server_name = path[len("/agent-mcp/") :].strip("/")
            self._handle_post_agent_mcp(server_name, token)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})


class DashboardMcpServer:
    """Lifecycle owner for the loopback Streamable HTTP MCP server."""

    def __init__(  # noqa: PLR0913
        self,
        bridge: WorkbenchBridge,
        *,
        auth: AuthStore | None = None,
        grants: AgentGrants | None = None,
        port: int = DEFAULT_MCP_PORT,
        read_results: ReadResults | None = None,
        write_runtime_file: bool = True,
        extra_agent_servers: dict[str, McpProtocolHandler] | None = None,
        auto_register_plugin_servers: bool | None = None,
        auto_register_repo_proxies: bool = True,
        mcp_extensions: McpExtensionRegistry | None = None,
    ) -> None:
        self.bridge = bridge
        self.auth = auth or AuthStore()
        self.grants = grants or AgentGrants()
        self.preferred_port = int(port)
        self.write_runtime_file = bool(write_runtime_file)
        self.read_results = read_results or ReadResults()
        self.registry = ToolRegistry()
        register_read_tools(self.registry, self.bridge, self.read_results)
        register_can_tools(self.registry, self.bridge)
        register_diagnostics_tools(self.registry, self.bridge)
        register_write_tools(self.registry, self.bridge)
        register_correlate_tools(self.registry, self.bridge, self.read_results)
        self.builtin_tool_names: frozenset[str] = frozenset(
            spec.name for spec in self.registry.list_specs()
        )
        self.registry.protect_names(self.builtin_tool_names)
        self._reserved_plugin_tool_names: frozenset[str] = self.builtin_tool_names | CHAT_TOOL_NAMES
        self.tracked_builtin_tool_names: frozenset[str] = self._reserved_plugin_tool_names
        if mcp_extensions is None:
            ctrl = bridge.controller()
            host = getattr(ctrl, "plugin_host", None)
            host_ext = getattr(host, "mcp_extensions", None)
            if host_ext is not None:
                mcp_extensions = cast("McpExtensionRegistry", host_ext)
            else:
                mcp_extensions = default_plugin_host().mcp_extensions
        self._mcp_extensions = mcp_extensions
        self._lock = threading.Lock()
        self._reload_lock = threading.Lock()
        self._plugin_tool_owners: set[str] = set()
        self.reload_plugin_tools(strict=False)
        self.protocol = McpProtocolHandler(
            self.registry,
            server_name=PRODUCT_SLUG,
            server_version=__version__,
            instructions=SERVER_INSTRUCTIONS,
        )
        self._auto_register_plugin_servers = (
            bool(auto_register_repo_proxies)
            if auto_register_plugin_servers is None
            else bool(auto_register_plugin_servers)
        )
        self._manual_extra_servers: dict[str, McpProtocolHandler] = (
            dict(extra_agent_servers) if extra_agent_servers is not None else {}
        )
        self._extra_servers: dict[str, McpProtocolHandler] = dict(self._manual_extra_servers)
        self._plugin_server_names: set[str] = set()
        if self._auto_register_plugin_servers:
            agent_cfg = bridge.controller().settings.agent
            self.reload_plugin_servers(agent_cfg)

        self._httpd: _LoopbackHttpServer | None = None
        self._thread: threading.Thread | None = None
        self._started_at: float | None = None
        self._bound_port: int | None = None

    def _stage_plugin_tools(self, *, strict: bool) -> dict[str, tuple[Any, ...]]:
        """Collect per-provider plugin tools in isolated staging registries before atomic swap."""
        specs_by_owner: dict[str, tuple[Any, ...]] = {}
        claimed_names: set[str] = set()
        with self._lock:
            previous_plugin_owners = frozenset(self._plugin_tool_owners)
        for provider in self._mcp_extensions.providers():
            eid = provider.extension_id.strip().lower()
            owner_id = f"plugin_ext:{eid}"
            staging = ToolRegistry()
            staging.protect_names(self._reserved_plugin_tool_names)
            try:
                provider.register_tools(staging, self.bridge)
            except Exception:
                if strict:
                    raise
                _LOGGER.warning(
                    "Skipping MCP tools from plugin extension %r after registration error",
                    eid,
                    exc_info=True,
                )
                continue
            staged_specs = staging.list_specs()
            collision_msg = self._find_plugin_tool_collision(
                owner_id,
                staged_specs,
                claimed_names=claimed_names,
                previous_plugin_owners=previous_plugin_owners,
            )
            if collision_msg:
                if strict:
                    raise ValueError(collision_msg)
                _LOGGER.warning(
                    "Skipping MCP tools from plugin extension %r: %s",
                    eid,
                    collision_msg,
                )
                continue
            specs_by_owner[owner_id] = staged_specs
            claimed_names.update(spec.name for spec in staged_specs)
        return specs_by_owner

    def _find_plugin_tool_collision(
        self,
        owner_id: str,
        staged_specs: tuple[Any, ...],
        *,
        claimed_names: set[str],
        previous_plugin_owners: frozenset[str],
    ) -> str:
        for spec in staged_specs:
            if spec.name in self._reserved_plugin_tool_names:
                return f"cannot register reserved MCP tool name: {spec.name!r}"
            if spec.name in claimed_names:
                return f"duplicate MCP tool name: {spec.name!r}"
            existing_owner = self.registry.owner_of(spec.name)
            if (
                existing_owner is not None
                and existing_owner not in previous_plugin_owners
                and existing_owner != owner_id
            ):
                return f"MCP tool name {spec.name!r} is already owned by {existing_owner!r}"
        return ""

    def _filter_staged_plugin_tools_unlocked(
        self,
        specs_by_owner: dict[str, tuple[Any, ...]],
        *,
        strict: bool,
    ) -> dict[str, tuple[Any, ...]]:
        previous_plugin_owners = frozenset(self._plugin_tool_owners)
        claimed_names: set[str] = set()
        filtered: dict[str, tuple[Any, ...]] = {}
        for owner_id, staged_specs in specs_by_owner.items():
            collision_msg = self._find_plugin_tool_collision(
                owner_id,
                staged_specs,
                claimed_names=claimed_names,
                previous_plugin_owners=previous_plugin_owners,
            )
            if collision_msg:
                if strict:
                    raise ValueError(collision_msg)
                _LOGGER.warning(
                    "Skipping MCP tools from plugin owner %r before commit: %s",
                    owner_id,
                    collision_msg,
                )
                continue
            filtered[owner_id] = staged_specs
            claimed_names.update(spec.name for spec in staged_specs)
        return filtered

    def reload_plugin_tools(self, *, strict: bool = False) -> tuple[str, ...]:
        """Atomically re-register all plugin MCP tools while preserving builtin and chat tools."""
        with self._reload_lock:
            specs_by_owner = self._stage_plugin_tools(strict=strict)
            with self._lock:
                validated = self._filter_staged_plugin_tools_unlocked(specs_by_owner, strict=strict)
                stale_owners = self._plugin_tool_owners - set(validated.keys())
                applied = self.registry.replace_owners_tools(
                    validated,
                    clear_owners=stale_owners,
                )
                self._plugin_tool_owners = set(validated.keys())
        return tuple(sorted(name for names in applied.values() for name in names))

    def _build_plugin_servers(self, agent_cfg: AgentSettings) -> dict[str, McpProtocolHandler]:
        built: dict[str, McpProtocolHandler] = {}
        for provider in self._mcp_extensions.providers():
            try:
                servers = provider.build_readonly_servers(agent_cfg) or {}
            except Exception:
                _LOGGER.warning(
                    "Skipping MCP readonly servers from plugin extension %r after build error",
                    provider.extension_id,
                    exc_info=True,
                )
                continue
            for name, handler in servers.items():
                if name and handler is not None:
                    built[str(name)] = cast("McpProtocolHandler", handler)
        return built

    def reload_plugin_servers(self, agent_cfg: AgentSettings | None = None) -> tuple[str, ...]:
        """Rebuild optional read-only plugin MCP servers from updated AgentSettings."""
        if not self._auto_register_plugin_servers:
            with self._lock:
                return tuple(sorted(self._extra_servers.keys()))
        cfg = agent_cfg if agent_cfg is not None else self.bridge.controller().settings.agent
        with self._reload_lock:
            built = self._build_plugin_servers(cfg)
            with self._lock:
                merged = dict(built)
                merged.update(self._manual_extra_servers)
                self._extra_servers = merged
                self._plugin_server_names = {
                    name for name in built if name not in self._manual_extra_servers
                }
                return tuple(sorted(self._extra_servers.keys()))

    def reload_repo_proxies(self, agent_cfg: AgentSettings | None = None) -> tuple[str, ...]:
        """Backward-compatible alias for ``reload_plugin_servers``."""
        return self.reload_plugin_servers(agent_cfg)

    def all_tool_names(self) -> frozenset[str]:
        """Return all registered tool names across the dashboard and extra MCP servers."""
        names = {spec.name for spec in self.registry.list_specs()}
        with self._lock:
            extras = list(self._extra_servers.values())
        for handler in extras:
            names.update(spec.name for spec in handler.registry.list_specs())
        return frozenset(names)

    def register_extra_server(self, name: str, handler: McpProtocolHandler) -> None:
        with self._lock:
            self._manual_extra_servers[name] = handler
            self._extra_servers[name] = handler
            self._plugin_server_names.discard(name)

    def available_extra_servers(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._extra_servers.keys()))

    def system_prompt_fragments(self, agent_cfg: AgentSettings | None = None) -> tuple[str, ...]:
        cfg = agent_cfg if agent_cfg is not None else self.bridge.controller().settings.agent
        return tuple(str(item) for item in self._mcp_extensions.system_prompt_fragments(cfg))

    def resolve_agent_server(self, name: str) -> McpProtocolHandler | None:
        if name == "dashboard":
            return self.protocol
        with self._lock:
            return self._extra_servers.get(name)

    @property
    def running(self) -> bool:
        with self._lock:
            return self._httpd is not None

    @property
    def port(self) -> int | None:
        with self._lock:
            return self._bound_port

    @property
    def base_url(self) -> str | None:
        port = self.port
        return None if port is None else f"http://{LOOPBACK_HOST}:{port}"

    def start(self, *, port: int | None = None) -> str:
        """Bind on 127.0.0.1:<preferred_port> (falling back to ephemeral port) and serve."""
        with self._lock:
            if self._httpd is not None and self._bound_port is not None:
                return f"http://{LOOPBACK_HOST}:{self._bound_port}"
            target_port = self.preferred_port if port is None else int(port)
            httpd = self._bind_loopback(target_port)
            bound_port = int(httpd.server_address[1])
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
                name="dashboard-mcp-http",
            )
            self._httpd = httpd
            self._thread = thread
            self._bound_port = bound_port
            self._started_at = time.time()
            thread.start()
            url = f"http://{LOOPBACK_HOST}:{bound_port}"
            if self.write_runtime_file:
                with contextlib.suppress(OSError):
                    self.auth.write_runtime(url=url, version=__version__)
            dashboard_analytics.track("mcp_server_started", {"transport": "http"})
            return url

    def _bind_loopback(self, target_port: int) -> _LoopbackHttpServer:
        try:
            return _LoopbackHttpServer((LOOPBACK_HOST, target_port), _McpRequestHandler, self)
        except OSError:
            if target_port == 0:
                raise
            return _LoopbackHttpServer((LOOPBACK_HOST, 0), _McpRequestHandler, self)

    def stop(self) -> None:
        with self._lock:
            httpd = self._httpd
            thread = self._thread
            self._httpd = None
            self._thread = None
            self._bound_port = None
            self._started_at = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                _LOGGER.debug("HTTP server shutdown raised", exc_info=True)
            try:
                httpd.server_close()
            except Exception:
                _LOGGER.debug("HTTP server close raised", exc_info=True)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        if self.write_runtime_file:
            self.auth.clear_runtime()

    def health_payload(self, *, authenticated: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": "ok",
            "product": PRODUCT_NAME,
            "version": __version__,
            "commands": list(CHAT_SLASH_COMMANDS),
        }
        if not authenticated:
            return payload
        base_url = self.base_url
        payload["url"] = base_url
        payload["mcpUrl"] = f"{base_url}/mcp" if base_url is not None else None
        payload["mcpStdioCommand"] = default_stdio_command()
        payload["tools"] = len(self.registry.list_specs())
        payload["extraServers"] = list(self.available_extra_servers())
        payload["canTxSessionGrants"] = [
            f"0x{cid:X}" for cid in self.bridge.can_tx_gate().granted_tx_ids()
        ]

        def _dashboard_health() -> dict[str, Any]:
            ctrl = self.bridge.controller()
            proto_state = resolve_protocol_state(ctrl)
            active_protocols = (
                list(ctrl.active_protocol_sessions())
                if hasattr(ctrl, "active_protocol_sessions")
                else []
            )
            rom_sess = self.bridge.rom_session()
            return {
                "neutral_model": proto_state.neutral_model,
                "protocol_version": proto_state.protocol_version,
                "schema_crc16": proto_state.schema_crc16,
                "active_protocols": active_protocols,
                "active_can_decoders": proto_state.active_can_decoders,
                "source_state": ctrl.source_state,
                "rom": rom_sess.definition.rom_id.xmlid if rom_sess is not None else None,
            }

        try:
            state = self.bridge.invoke(_dashboard_health, timeout_s=2.0)
            payload["dashboard"] = state
        except Exception:  # noqa: BLE001
            payload["dashboard"] = None
        return payload
