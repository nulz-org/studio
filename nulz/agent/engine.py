"""Abstract CLI engine contract and shared request/result dataclasses."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from tools.can_dashboard.agent.types import ContextUsage, ModelCatalog


class EngineError(RuntimeError):
    """Raised when a CLI engine fails to initialize, run, or compact."""

    def __init__(self, message: str, *, recoverable_thread: bool = False) -> None:
        super().__init__(message)
        self.recoverable_thread = recoverable_thread


@dataclass(frozen=True)
class McpServerEndpoint:
    """One local loopback MCP endpoint passed into a CLI engine."""

    name: str
    url: str
    bearer_token: str
    read_only: bool = False


@dataclass(frozen=True)
class ImageInput:
    """Image payload attached to a prompt turn."""

    path: Path
    mime_type: str = "image/png"
    base64_data: str = ""
    label: str = ""


@dataclass(frozen=True)
class EngineConfig:
    """Effective runtime configuration for one CLI engine instance."""

    engine: str
    binary_override: str = ""
    model: str = ""
    effort: str = ""
    fast: bool = False
    model_parameters: dict[str, str] = field(default_factory=dict)
    mcp_scope: str = "inherit_harness"  # "inherit_harness" | "dashboard_only"
    cli_tool_policy: str = "read_only"  # "read_only" | "full" | "mcp_only"
    cwd: Path | None = None
    session_dir: Path | None = None
    extra_env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class EngineTurnCallbacks:
    """Streaming callbacks invoked during a turn."""

    on_text_delta: Callable[[str], None] = lambda _s: None
    on_thinking_delta: Callable[[str], None] = lambda _s: None
    on_context_usage: Callable[[ContextUsage], None] = lambda _u: None
    on_tool_note: Callable[[dict[str, Any]], None] = lambda _d: None


@dataclass(frozen=True)
class EngineTurnRequest:
    """Input for one engine prompt turn."""

    prompt: str
    system_prompt: str = ""
    thread_id: str | None = None
    mcp_servers: tuple[McpServerEndpoint, ...] = ()
    images: tuple[ImageInput, ...] = ()
    read_only: bool = False
    idle_timeout_s: float = 300.0
    is_waiting_for_user: Callable[[], bool] = lambda: False


@dataclass(frozen=True)
class EngineTurnResult:
    """Outcome of one engine prompt turn."""

    text: str
    thinking: str = ""
    thread_id: str | None = None
    context_usage: ContextUsage | None = None
    stopped: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CompactionResult:
    """Outcome of a context compaction operation."""

    ok: bool
    thread_id: str | None = None
    summary: str = ""
    before_usage: ContextUsage | None = None
    after_usage: ContextUsage | None = None
    detail: str = ""


def is_mcp_tool_name(tool_name: str) -> bool:
    """Return True if a CLI tool name belongs to an MCP server."""
    lower = tool_name.strip().lower()
    return (
        lower.startswith("mcp__")
        or lower.startswith("mcp:")
        or lower.startswith("vq_dashboard")
        or lower.startswith("vq_kb")
        or lower.startswith("vq_consult")
    )


_READ_ONLY_LOCAL_TOOLS: frozenset[str] = frozenset({
    "read",
    "read_file",
    "view_file",
    "list_dir",
    "glob",
    "grep",
    "grep_search",
    "find_by_name",
    "ls",
    "cat",
    "search",
    "web_search",
    "fetch",
})


def is_tool_allowed_by_policy(
    tool_name: str,
    policy: str,
    *,
    read_only_turn: bool = False,
) -> bool:
    """Evaluate whether a CLI tool call is permitted under ``cli_tool_policy``."""
    if is_mcp_tool_name(tool_name):
        # MCP endpoints enforce their own read_only gate via AgentGrants.
        return True
    if policy == "mcp_only":
        return False
    if policy == "full" and not read_only_turn:
        return True
    # read_only policy (or read_only_turn): allow only known read-only local tools.
    lower = tool_name.strip().lower()
    if lower in _READ_ONLY_LOCAL_TOOLS:
        return True
    if any(token in lower for token in ("write", "edit", "delete", "remove", "bash", "shell", "exec", "run_command", "terminal")):
        return False
    return any(token in lower for token in ("read", "list", "glob", "grep", "search", "inspect", "view"))


def looks_like_missing_thread(message: str) -> bool:
    lower = message.lower()
    return any(
        needle in lower
        for needle in (
            "thread not found",
            "unknown thread",
            "missing thread",
            "session not found",
            "unknown session",
            "invalid session",
            "no such session",
            "conversation not found",
        )
    )


class AgentEngine(Protocol):
    """Unified interface implemented by all 6 local CLI engine adapters."""

    engine_name: str

    def list_models(self, config: EngineConfig) -> ModelCatalog:
        """Discover available models for this engine (lazy, explicit)."""
        ...

    def run_turn(
        self,
        config: EngineConfig,
        request: EngineTurnRequest,
        callbacks: EngineTurnCallbacks | None = None,
    ) -> EngineTurnResult:
        """Execute one assistant turn (reusing keep-alive CLI process when possible)."""
        ...

    def compact(
        self,
        config: EngineConfig,
        *,
        thread_id: str | None,
        mcp_servers: tuple[McpServerEndpoint, ...] = (),
        system_prompt: str = "",
        current_usage: ContextUsage | None = None,
    ) -> CompactionResult:
        """Compact conversation context for the active thread/session."""
        ...

    def cancel(self) -> None:
        """Interrupt any in-flight turn."""
        ...

    def close(self) -> None:
        """Terminate any live keep-alive subprocesses and release temp files."""
        ...
