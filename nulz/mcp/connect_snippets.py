"""External MCP client configuration snippet generator (HTTP and stdio)."""

from __future__ import annotations

import json
import shlex
import sys
from typing import Literal

from nulz.brand import MCP_DASHBOARD_SERVER_NAME
from nulz.mcp.grants import MCP_TOKEN_ENV, MCP_URL_ENV

AgentClient = Literal["codex", "claude", "antigravity", "cursor", "opencode", "kimi"]
ClientMode = Literal["cli", "desktop"]
McpTransport = Literal["http", "stdio"]

AGENT_CLIENTS: tuple[AgentClient, ...] = (
    "codex",
    "claude",
    "antigravity",
    "cursor",
    "opencode",
    "kimi",
)

AGENT_CLIENT_LABELS: dict[AgentClient, str] = {
    "codex": "Codex",
    "claude": "Claude",
    "antigravity": "Antigravity",
    "cursor": "Cursor",
    "opencode": "OpenCode",
    "kimi": "Kimi",
}

MCP_SERVER_KEY = MCP_DASHBOARD_SERVER_NAME


def default_stdio_command() -> list[str]:
    """Return argv to launch the --mcp-stdio proxy for the current runtime."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--mcp-stdio"]
    return [sys.executable, "-m", "nulz.app", "--mcp-stdio"]


def effective_transport(client: AgentClient, mode: ClientMode, transport: McpTransport) -> McpTransport:
    """Claude Desktop requires local stdio transport."""
    if client == "claude" and mode == "desktop":
        return "stdio"
    return transport


def snippet_filename(client: AgentClient, mode: ClientMode) -> str:
    if client == "claude" and mode == "desktop":
        return "claude_desktop_config.json"
    if client == "antigravity":
        return "~/.gemini/antigravity-cli/mcp_config.json"
    if client == "cursor":
        return ".cursor/mcp.json" if mode == "cli" else "~/.cursor/mcp.json"
    if client == "opencode":
        return "opencode.json"
    if client == "kimi":
        return "~/.kimi/mcp.json"
    if client == "codex" and mode == "desktop":
        return "~/.codex/config.toml"
    return "shell"


def snippet_language(client: AgentClient, mode: ClientMode) -> str:
    name = snippet_filename(client, mode)
    if name.endswith(".json"):
        return "json"
    if name.endswith(".toml"):
        return "toml"
    return "bash"


def _quote_cmd(parts: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in parts)


def _stdio_json_entry(
    url: str,
    token: str,
    stdio_cmd: list[str],
) -> dict[str, object]:
    return {
        "command": stdio_cmd[0],
        "args": stdio_cmd[1:],
        "env": {
            MCP_URL_ENV: url,
            MCP_TOKEN_ENV: token,
        },
    }


def _http_json_entry(url: str, token: str, *, include_type: bool = False) -> dict[str, object]:
    entry: dict[str, object] = {
        "url": f"{url.rstrip('/')}/mcp",
        "headers": {
            "Authorization": f"Bearer {token}",
        },
    }
    if include_type:
        entry["type"] = "http"
    return entry


def build_connect_snippet(
    client: AgentClient,
    *,
    base_url: str,
    token: str,
    mode: ClientMode = "cli",
    transport: McpTransport = "http",
    stdio_command: list[str] | None = None,
) -> str:
    """Build a ready-to-paste configuration snippet or CLI command."""
    url = base_url.rstrip("/")
    mcp_url = f"{url}/mcp"
    cmd = list(stdio_command) if stdio_command else default_stdio_command()
    chosen = effective_transport(client, mode, transport)

    if client == "codex":
        if mode == "desktop":
            if chosen == "stdio":
                args_toml = json.dumps(cmd[1:])
                return (
                    f"[mcp_servers.{MCP_SERVER_KEY}]\n"
                    f"command = {json.dumps(cmd[0])}\n"
                    f"args = {args_toml}\n\n"
                    f"[mcp_servers.{MCP_SERVER_KEY}.env]\n"
                    f"{MCP_URL_ENV} = {json.dumps(url)}\n"
                    f"{MCP_TOKEN_ENV} = {json.dumps(token)}\n"
                )
            return (
                f"[mcp_servers.{MCP_SERVER_KEY}]\n"
                f"url = {json.dumps(mcp_url)}\n"
                f"http_headers = {{ Authorization = {json.dumps(f'Bearer {token}')} }}\n"
            )
        if chosen == "stdio":
            return (
                f"{MCP_URL_ENV}={shlex.quote(url)} "
                f"{MCP_TOKEN_ENV}={shlex.quote(token)} \\\n"
                f"  codex -c mcp_servers.{MCP_SERVER_KEY}.command={shlex.quote(json.dumps(cmd[0]))} "
                f"-c mcp_servers.{MCP_SERVER_KEY}.args={shlex.quote(json.dumps(cmd[1:]))}"
            )
        return (
            f"{MCP_TOKEN_ENV}={shlex.quote(token)} \\\n"
            f"  codex -c mcp_servers.{MCP_SERVER_KEY}.url={shlex.quote(json.dumps(mcp_url))} "
            f"-c mcp_servers.{MCP_SERVER_KEY}.bearer_token_env_var={shlex.quote(json.dumps(MCP_TOKEN_ENV))}"
        )

    if client == "claude":
        if mode == "desktop":
            return json.dumps(
                {"mcpServers": {MCP_SERVER_KEY: _stdio_json_entry(url, token, cmd)}},
                indent=2,
            )
        if chosen == "stdio":
            return (
                f"claude mcp add --transport stdio {MCP_SERVER_KEY} "
                f"-e {MCP_URL_ENV}={shlex.quote(url)} "
                f"-e {MCP_TOKEN_ENV}={shlex.quote(token)} -- "
                f"{_quote_cmd(cmd)}"
            )
        return (
            f"claude mcp add --transport http {MCP_SERVER_KEY} {shlex.quote(mcp_url)} "
            f"--header {shlex.quote(f'Authorization: Bearer {token}')}"
        )

    if client == "antigravity":
        entry = (
            _stdio_json_entry(url, token, cmd)
            if chosen == "stdio"
            else {"serverUrl": mcp_url, "headers": {"Authorization": f"Bearer {token}"}}
        )
        return json.dumps({"mcpServers": {MCP_SERVER_KEY: entry}}, indent=2)

    if client == "cursor":
        entry = (
            _stdio_json_entry(url, token, cmd)
            if chosen == "stdio"
            else _http_json_entry(url, token)
        )
        return json.dumps({"mcpServers": {MCP_SERVER_KEY: entry}}, indent=2)

    if client == "opencode":
        if chosen == "stdio":
            entry: dict[str, object] = {
                "type": "local",
                "command": cmd,
                "environment": {
                    MCP_URL_ENV: url,
                    MCP_TOKEN_ENV: token,
                },
            }
        else:
            entry = {
                "type": "remote",
                "url": mcp_url,
                "headers": {"Authorization": f"Bearer {token}"},
            }
        return json.dumps({"mcp": {MCP_SERVER_KEY: entry}}, indent=2)

    # kimi
    entry = (
        _stdio_json_entry(url, token, cmd)
        if chosen == "stdio"
        else _http_json_entry(url, token, include_type=True)
    )
    return json.dumps({"mcpServers": {MCP_SERVER_KEY: entry}}, indent=2)


def client_hint(client: AgentClient, mode: ClientMode, transport: McpTransport) -> str:
    chosen = effective_transport(client, mode, transport)
    if client == "claude" and mode == "desktop":
        return (
            "Add this server in Claude Desktop: Settings -> Developer -> Edit Config, "
            "then restart Claude Desktop."
        )
    if client == "codex" and mode == "cli":
        return (
            "Runs Codex with the dashboard MCP server attached without modifying your "
            "saved Codex configuration."
        )
    if client == "claude" and mode == "cli":
        return (
            "Adds the dashboard MCP server to Claude Code for the current workspace directory."
        )
    if chosen == "stdio":
        return (
            "Add this server to the configuration file above. The client launches a lightweight "
            "--mcp-stdio proxy connected to this running dashboard."
        )
    return (
        "Add this server to the configuration file above while keeping your existing MCP servers."
    )
