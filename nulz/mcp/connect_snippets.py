"""External MCP client configuration snippet generator (HTTP and stdio)."""

from __future__ import annotations

import json
import shlex
import sys
from dataclasses import dataclass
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


def effective_transport(
    client: AgentClient,
    mode: ClientMode,
    transport: McpTransport,
) -> McpTransport:
    """Claude Desktop requires local stdio transport."""
    if client == "claude" and mode == "desktop":
        return "stdio"
    return transport


_SNIPPET_FILENAMES: dict[tuple[AgentClient, ClientMode], str] = {
    ("claude", "desktop"): "claude_desktop_config.json",
    ("antigravity", "cli"): "~/.gemini/antigravity-cli/mcp_config.json",
    ("antigravity", "desktop"): "~/.gemini/antigravity-cli/mcp_config.json",
    ("cursor", "cli"): ".cursor/mcp.json",
    ("cursor", "desktop"): "~/.cursor/mcp.json",
    ("opencode", "cli"): "opencode.json",
    ("opencode", "desktop"): "opencode.json",
    ("kimi", "cli"): "~/.kimi/mcp.json",
    ("kimi", "desktop"): "~/.kimi/mcp.json",
    ("codex", "desktop"): "~/.codex/config.toml",
}


def snippet_filename(client: AgentClient, mode: ClientMode) -> str:
    return _SNIPPET_FILENAMES.get((client, mode), "shell")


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


@dataclass(frozen=True)
class _SnippetContext:
    url: str
    mcp_url: str
    token: str
    mode: ClientMode
    chosen: McpTransport
    cmd: list[str]


def _build_codex_snippet(ctx: _SnippetContext) -> str:
    if ctx.mode == "desktop":
        if ctx.chosen == "stdio":
            args_toml = json.dumps(ctx.cmd[1:])
            return (
                f"[mcp_servers.{MCP_SERVER_KEY}]\n"
                f"command = {json.dumps(ctx.cmd[0])}\n"
                f"args = {args_toml}\n\n"
                f"[mcp_servers.{MCP_SERVER_KEY}.env]\n"
                f"{MCP_URL_ENV} = {json.dumps(ctx.url)}\n"
                f"{MCP_TOKEN_ENV} = {json.dumps(ctx.token)}\n"
            )
        return (
            f"[mcp_servers.{MCP_SERVER_KEY}]\n"
            f"url = {json.dumps(ctx.mcp_url)}\n"
            f"http_headers = {{ Authorization = {json.dumps(f'Bearer {ctx.token}')} }}\n"
        )
    if ctx.chosen == "stdio":
        cmd_val = shlex.quote(json.dumps(ctx.cmd[0]))
        args_val = shlex.quote(json.dumps(ctx.cmd[1:]))
        return (
            f"{MCP_URL_ENV}={shlex.quote(ctx.url)} "
            f"{MCP_TOKEN_ENV}={shlex.quote(ctx.token)} \\\n"
            f"  codex -c mcp_servers.{MCP_SERVER_KEY}.command={cmd_val} "
            f"-c mcp_servers.{MCP_SERVER_KEY}.args={args_val}"
        )
    url_val = shlex.quote(json.dumps(ctx.mcp_url))
    env_val = shlex.quote(json.dumps(MCP_TOKEN_ENV))
    return (
        f"{MCP_TOKEN_ENV}={shlex.quote(ctx.token)} \\\n"
        f"  codex -c mcp_servers.{MCP_SERVER_KEY}.url={url_val} "
        f"-c mcp_servers.{MCP_SERVER_KEY}.bearer_token_env_var={env_val}"
    )


def _build_claude_snippet(ctx: _SnippetContext) -> str:
    if ctx.mode == "desktop":
        return json.dumps(
            {"mcpServers": {MCP_SERVER_KEY: _stdio_json_entry(ctx.url, ctx.token, ctx.cmd)}},
            indent=2,
        )
    if ctx.chosen == "stdio":
        return (
            f"claude mcp add --transport stdio {MCP_SERVER_KEY} "
            f"-e {MCP_URL_ENV}={shlex.quote(ctx.url)} "
            f"-e {MCP_TOKEN_ENV}={shlex.quote(ctx.token)} -- "
            f"{_quote_cmd(ctx.cmd)}"
        )
    return (
        f"claude mcp add --transport http {MCP_SERVER_KEY} {shlex.quote(ctx.mcp_url)} "
        f"--header {shlex.quote(f'Authorization: Bearer {ctx.token}')}"
    )


def _build_json_client_snippet(client: AgentClient, ctx: _SnippetContext) -> str:
    if client == "opencode":
        if ctx.chosen == "stdio":
            opencode_entry: dict[str, object] = {
                "type": "local",
                "command": ctx.cmd,
                "environment": {MCP_URL_ENV: ctx.url, MCP_TOKEN_ENV: ctx.token},
            }
        else:
            opencode_entry = {
                "type": "remote",
                "url": ctx.mcp_url,
                "headers": {"Authorization": f"Bearer {ctx.token}"},
            }
        return json.dumps({"mcp": {MCP_SERVER_KEY: opencode_entry}}, indent=2)

    if ctx.chosen == "stdio":
        entry = _stdio_json_entry(ctx.url, ctx.token, ctx.cmd)
    elif client == "antigravity":
        entry = {"serverUrl": ctx.mcp_url, "headers": {"Authorization": f"Bearer {ctx.token}"}}
    elif client == "cursor":
        entry = _http_json_entry(ctx.url, ctx.token)
    else:
        entry = _http_json_entry(ctx.url, ctx.token, include_type=True)
    return json.dumps({"mcpServers": {MCP_SERVER_KEY: entry}}, indent=2)


def build_connect_snippet(  # noqa: PLR0913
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
    ctx = _SnippetContext(
        url=url,
        mcp_url=f"{url}/mcp",
        token=token,
        mode=mode,
        chosen=effective_transport(client, mode, transport),
        cmd=list(stdio_command) if bool(stdio_command) else default_stdio_command(),
    )
    if client == "codex":
        return _build_codex_snippet(ctx)
    if client == "claude":
        return _build_claude_snippet(ctx)
    return _build_json_client_snippet(client, ctx)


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
        return "Adds the dashboard MCP server to Claude Code for the current workspace directory."
    if chosen == "stdio":
        return (
            "Add this server to the configuration file above. The client launches a lightweight "
            "--mcp-stdio proxy connected to this running dashboard."
        )
    return (
        "Add this server to the configuration file above while keeping your existing MCP servers."
    )
