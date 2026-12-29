"""Abstract CLI engine contract and shared request/result dataclasses."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from nulz.brand import MCP_DASHBOARD_SERVER_NAME

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from nulz.agent.types import ContextUsage, ModelCatalog

NON_MCP_PATH_PREFIXES: frozenset[str] = frozenset(
    {"usr", "bin", "etc", "tmp", "var", "opt", "home", "users", "tools", "defs", "patches"}
)
FILE_AND_EXEC_KINDS: frozenset[str] = frozenset({"read", "edit", "delete", "move", "execute"})
EXECUTE_TOOL_ALIASES: frozenset[str] = frozenset(
    {
        "bash",
        "sh",
        "zsh",
        "fish",
        "pwsh",
        "powershell",
        "cmd",
        "shell",
        "terminal",
        "run_command",
        "exec_command",
    }
)
_CANONICAL_KIND_TOOLS: dict[str, str] = {
    "read": "read_file",
    "edit": "edit_file",
    "delete": "delete_file",
    "move": "move_file",
    "execute": "run_command",
}
_CLEAN_TOOL_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:/@-]{0,63}$")
MAX_TOOL_LABEL_CHARS = 120


def sanitize_single_line(text: str, *, max_len: int = MAX_TOOL_LABEL_CHARS) -> str:
    """Collapse multiline or whitespace-heavy text into one concise single-line string."""
    if not text:
        return ""
    lines = [
        " ".join(raw.split()) for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ]
    non_empty = [line for line in lines if line]
    if not non_empty:
        return ""
    headline = non_empty[0]
    remaining_start = 1
    if headline.endswith(":") and len(non_empty) > 1:
        headline = f"{headline} {non_empty[1]}"
        remaining_start = 2
    has_more = len(non_empty) > remaining_start
    if has_more and not headline.endswith("..."):
        headline = f"{headline} ..."
    if max_len > 3 and len(headline) > max_len:
        return headline[: max_len - 3].rstrip() + "..."
    return headline[:max_len]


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
    # "allow_all" | "read_only" | "ask" | "mcp_only" (legacy alias: "full")
    cli_tool_policy: str = "read_only"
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
class ToolPermissionRequest:
    """Interactive operator approval request for an external MCP or CLI tool."""

    tool_name: str
    server_name: str = ""
    kind: str = ""
    title: str = ""
    arguments_preview: str = ""
    is_mcp: bool = False
    request_id: str = ""
    tool_call_id: str = ""

    @property
    def scope_key(self) -> str:
        if self.is_mcp and self.server_name:
            return f"mcp:{self.server_name.strip().lower()}"
        ident = sanitize_single_line(
            self.tool_name or self.title or self.kind or "tool", max_len=64
        )
        return f"tool:{(ident or 'tool').lower()}"

    @property
    def display_label(self) -> str:
        if self.server_name and self.tool_name and self.server_name not in self.tool_name:
            return sanitize_single_line(f"{self.server_name}/{self.tool_name}")
        return sanitize_single_line(self.title or self.tool_name or self.server_name or "tool")

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "server_name": self.server_name,
            "kind": self.kind,
            "title": self.title,
            "arguments_preview": self.arguments_preview,
            "is_mcp": self.is_mcp,
            "scope_key": self.scope_key,
            "display_label": self.display_label,
        }


@dataclass(frozen=True)
class ToolPermissionDecision:
    """Operator decision returned for a ToolPermissionRequest."""

    decision: str  # "deny" | "allow_once" | "allow_scope_session" | "allow_all_session"
    note: str = ""

    @property
    def allowed(self) -> bool:
        return self.decision in {"allow_once", "allow_scope_session", "allow_all_session"}


@dataclass(frozen=True)
class EngineTurnRequest:
    """Input for one engine prompt turn."""

    prompt: str
    system_prompt: str = ""
    thread_id: str | None = None
    mcp_servers: tuple[McpServerEndpoint, ...] = ()
    known_mcp_tools: frozenset[str] = field(default_factory=frozenset)
    images: tuple[ImageInput, ...] = ()
    read_only: bool = False
    idle_timeout_s: float = 300.0
    is_waiting_for_user: Callable[[], bool] = lambda: False
    on_permission_request: Callable[[ToolPermissionRequest], ToolPermissionDecision] | None = None
    is_cancelled: Callable[[], bool] | None = None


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


def is_dashboard_mcp_tool(
    tool_name: str,
    *,
    known_mcp_tools: frozenset[str] | tuple[str, ...] = (),
    mcp_server_names: frozenset[str] | tuple[str, ...] = (),
) -> bool:
    """Return True if ``tool_name`` belongs to the local workbench MCP servers."""
    lower = tool_name.strip().lower()
    if not lower:
        return False
    all_servers: set[str] = {MCP_DASHBOARD_SERVER_NAME.strip().lower()}
    for srv in mcp_server_names:
        s = srv.strip().lower()
        if s:
            all_servers.add(s)
    for s in all_servers:
        if (
            lower == s
            or lower.startswith((f"{s}/", f"{s}:"))
            or f"mcp__{s}__" in lower
            or f" {s}" in lower
        ):
            return True
    if known_mcp_tools:
        if lower in known_mcp_tools:
            return True
        tokens = set(re.findall(r"[a-z0-9_]+", lower))
        if tokens & set(known_mcp_tools):
            return True
    return False


def is_mcp_tool_name(
    tool_name: str,
    *,
    known_mcp_tools: frozenset[str] | tuple[str, ...] = (),
    mcp_server_names: frozenset[str] | tuple[str, ...] = (),
) -> bool:
    """Return True if a CLI tool identifier refers to any MCP server or known MCP tool."""
    lower = tool_name.strip().lower()
    if not lower:
        return False
    if is_dashboard_mcp_tool(
        tool_name,
        known_mcp_tools=known_mcp_tools,
        mcp_server_names=mcp_server_names,
    ):
        return True
    if lower.startswith(("mcp__", "mcp:")) or "mcp__" in lower or "mcp:" in lower:
        return True
    if re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", lower):
        prefix = lower.split("/", 1)[0]
        if prefix not in NON_MCP_PATH_PREFIXES:
            return True
    return False


def _extract_server_and_tool(
    t_name: str,
    t_title: str,
    s_name: str,
    *,
    allow_slash_mcp: bool = True,
) -> tuple[str, str]:
    for cand in (t_name, t_title):
        if not cand:
            continue
        m_dunder = re.match(r"^mcp__([^_][^/]*?)__(.+)$", cand, flags=re.IGNORECASE)
        if m_dunder:
            return s_name or str(m_dunder.group(1)), str(m_dunder.group(2))
        if allow_slash_mcp:
            m_slash = re.match(
                r"^([a-zA-Z0-9][a-zA-Z0-9._-]*)/([a-zA-Z0-9][a-zA-Z0-9._-]*)$",
                cand,
            )
            if m_slash and str(m_slash.group(1)).lower() not in NON_MCP_PATH_PREFIXES:
                return s_name or str(m_slash.group(1)), str(m_slash.group(2))
    return s_name, t_name


def _has_explicit_mcp_prefix(value: str) -> bool:
    low = value.strip().lower()
    return low.startswith(("mcp__", "mcp:"))


def _resolve_permission_tool_name(
    t_name: str,
    t_kind: str,
    clean_title: str,
    s_name: str,
) -> str:
    if t_name and ("\n" in t_name or "\r" in t_name or not _CLEAN_TOOL_ID_RE.fullmatch(t_name)):
        t_name = ""
    if t_name:
        return t_name
    kind_lower = t_kind.lower()
    title_lower = clean_title.lower()
    if kind_lower == "execute":
        return title_lower if title_lower in EXECUTE_TOOL_ALIASES else "run_command"
    if kind_lower == "edit":
        return "write_file" if ("write" in title_lower or "create" in title_lower) else "edit_file"
    if kind_lower in _CANONICAL_KIND_TOOLS:
        return _CANONICAL_KIND_TOOLS[kind_lower]
    return clean_title or t_kind or s_name or "tool"


def _is_permission_tool_mcp(  # noqa: PLR0913
    *,
    raw_tool: str,
    t_name: str,
    s_name: str,
    t_kind_lower: str,
    clean_title: str,
    known_mcp_tools: frozenset[str] | tuple[str, ...],
    mcp_server_names: frozenset[str] | tuple[str, ...],
) -> bool:
    if s_name or t_kind_lower == "mcp":
        return True
    if t_kind_lower in FILE_AND_EXEC_KINDS:
        if _has_explicit_mcp_prefix(raw_tool) or _has_explicit_mcp_prefix(clean_title):
            return True
        if raw_tool and _CLEAN_TOOL_ID_RE.fullmatch(raw_tool):
            known_lower = {t.strip().lower() for t in known_mcp_tools if t.strip()}
            return raw_tool.lower() in known_lower
        return False
    return any(
        is_mcp_tool_name(
            cand,
            known_mcp_tools=known_mcp_tools,
            mcp_server_names=mcp_server_names,
        )
        for cand in (t_name, clean_title, s_name)
        if cand
    )


def _format_args_preview(raw_input: object) -> str:
    if raw_input is None:
        return ""
    if isinstance(raw_input, str):
        args_preview = raw_input.strip()
    else:
        try:
            args_preview = json.dumps(raw_input, ensure_ascii=False, separators=(",", ":"))
        except Exception:  # noqa: BLE001
            args_preview = str(raw_input)
    if len(args_preview) > 400:
        return args_preview[:397] + "..."
    return args_preview


def parse_tool_permission_request(  # noqa: PLR0913
    *,
    tool_name: str = "",
    server_name: str = "",
    kind: str = "",
    title: str = "",
    raw_input: Any = None,  # noqa: ANN401
    known_mcp_tools: frozenset[str] | tuple[str, ...] = (),
    mcp_server_names: frozenset[str] | tuple[str, ...] = (),
    tool_call_id: str = "",
) -> ToolPermissionRequest:
    """Normalize raw engine permission metadata into a ToolPermissionRequest."""
    t_kind = kind.strip()
    t_kind_lower = t_kind.lower()
    raw_tool = tool_name.strip()
    raw_title = title.strip()
    clean_title = sanitize_single_line(raw_title)
    allow_slash_mcp = t_kind_lower not in FILE_AND_EXEC_KINDS
    s_name, extracted_tool = _extract_server_and_tool(
        raw_tool,
        clean_title,
        server_name.strip(),
        allow_slash_mcp=allow_slash_mcp,
    )
    t_name = _resolve_permission_tool_name(extracted_tool, t_kind, clean_title, s_name)
    is_mcp = _is_permission_tool_mcp(
        raw_tool=raw_tool,
        t_name=t_name,
        s_name=s_name,
        t_kind_lower=t_kind_lower,
        clean_title=clean_title,
        known_mcp_tools=known_mcp_tools,
        mcp_server_names=mcp_server_names,
    )

    effective_input: object = raw_input
    if effective_input is None and raw_title and raw_title != clean_title:
        effective_input = raw_title

    return ToolPermissionRequest(
        tool_name=t_name,
        server_name=s_name,
        kind=t_kind,
        title=clean_title or (f"{s_name}/{t_name}" if s_name else t_name),
        arguments_preview=_format_args_preview(effective_input),
        is_mcp=is_mcp,
        tool_call_id=tool_call_id.strip(),
    )


_READ_ONLY_LOCAL_TOOLS: frozenset[str] = frozenset(
    {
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
    }
)


def is_tool_allowed_by_policy(
    tool_name: str,
    policy: str,
    *,
    read_only_turn: bool = False,
    known_mcp_tools: frozenset[str] | tuple[str, ...] = (),
    mcp_server_names: frozenset[str] | tuple[str, ...] = (),
) -> bool:
    """Evaluate whether a CLI tool call is auto-approved under ``cli_tool_policy``."""
    if is_dashboard_mcp_tool(
        tool_name,
        known_mcp_tools=known_mcp_tools,
        mcp_server_names=mcp_server_names,
    ):
        return True
    if policy in {"allow_all", "full"} and not read_only_turn:
        return True
    if policy in {"ask", "mcp_only"}:
        return False
    lower = tool_name.strip().lower()
    if lower in _READ_ONLY_LOCAL_TOOLS:
        return True
    if any(
        token in lower
        for token in (
            "write",
            "edit",
            "delete",
            "remove",
            "bash",
            "shell",
            "exec",
            "run_command",
            "terminal",
        )
    ) or is_mcp_tool_name(tool_name):
        return False
    return any(
        token in lower for token in ("read", "list", "glob", "grep", "search", "inspect", "view")
    )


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

    def compact(  # noqa: PLR0913
        self,
        config: EngineConfig,
        *,
        thread_id: str | None,
        mcp_servers: tuple[McpServerEndpoint, ...] = (),
        system_prompt: str = "",
        current_usage: ContextUsage | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> CompactionResult:
        """Compact conversation context for the active thread/session."""
        ...

    def cancel(self) -> None:
        """Interrupt any in-flight turn."""
        ...

    def close(self) -> None:
        """Terminate any live keep-alive subprocesses and release temp files."""
        ...
