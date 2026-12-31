"""Engine configuration, MCP endpoint, and image attachment helpers for ChatAgent."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import MCP_DASHBOARD_SERVER_NAME
from nulz.agent.engine import EngineConfig, EngineError, ImageInput, McpServerEndpoint

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.agent.chat_agent import ChatAgent
    from nulz.agent.types import UiAttachment


def build_agent_engine_config(
    agent: ChatAgent,
    engine_override: str | None = None,
    *,
    binary_override: str | None = None,
    session_id: str | None = None,
) -> EngineConfig:
    """Build an ``EngineConfig`` for the target session from current agent settings."""
    agent_cfg = agent.bridge.controller().settings.agent
    eng_name = (engine_override or agent_cfg.engine).strip().lower()
    if not eng_name:
        raise EngineError(
            "No CLI agent engine selected. Open Agent Settings to choose one of the 6 local CLIs."
        )
    repo_root = (
        Path(agent_cfg.repo_root).expanduser().resolve() if agent_cfg.repo_root.strip() else None
    )
    if repo_root is not None and not repo_root.is_dir():
        repo_root = None
    sid = session_id or agent.active_session_id
    sdir = agent.store.session_dir(sid)
    resolved_binary = (
        binary_override.strip()
        if binary_override is not None
        else agent_cfg.cli_paths.get(eng_name, "").strip()
    )
    return EngineConfig(
        engine=eng_name,
        binary_override=resolved_binary,
        model=agent_cfg.model,
        effort=agent_cfg.effort,
        fast=bool(agent_cfg.fast),
        model_parameters=dict(agent_cfg.model_parameters),
        mcp_scope=agent_cfg.mcp_scope,
        cli_tool_policy=agent_cfg.cli_tool_policy,
        cwd=repo_root or sdir,
        session_dir=sdir,
    )


def build_agent_mcp_endpoints(
    agent: ChatAgent,
    token: str,
    *,
    read_only: bool = False,
) -> tuple[McpServerEndpoint, ...]:
    """Build dashboard and plugin MCP server endpoints for an agent turn."""
    base = agent.server.base_url
    if base is None or not base:
        raise EngineError("Local MCP server must be running to launch an agent turn.")
    endpoints = [
        McpServerEndpoint(
            name=MCP_DASHBOARD_SERVER_NAME,
            url=f"{base}/agent-mcp/dashboard",
            bearer_token=token,
            read_only=read_only,
        )
    ]
    for server_name in agent.server.available_extra_servers():
        if not server_name or server_name == MCP_DASHBOARD_SERVER_NAME:
            continue
        endpoints.append(
            McpServerEndpoint(
                name=server_name,
                url=f"{base}/agent-mcp/{server_name}",
                bearer_token=token,
                read_only=True,
            )
        )
    return tuple(endpoints)


def resolve_attachment_images(
    agent: ChatAgent,
    session_id: str,
    attachments: Sequence[UiAttachment],
) -> tuple[ImageInput, ...]:
    """Load and base64-encode image attachments for an agent turn."""
    images: list[ImageInput] = []
    for att in attachments:
        if att.asset_id is None or not att.asset_id:
            continue
        path = agent.store.resolve_asset_path(session_id, att.asset_id)
        if path is None:
            continue
        mime = att.mime_type or ""
        if mime.startswith("image/") or path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            raw = path.read_bytes()
            images.append(
                ImageInput(
                    path=path,
                    mime_type=mime or "image/png",
                    base64_data=base64.b64encode(raw).decode("ascii"),
                    label=att.label,
                )
            )
    return tuple(images)
