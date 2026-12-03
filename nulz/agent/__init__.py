"""Toolkit-free embedded chat agent core and 6 local CLI engine adapters."""

from tools.can_dashboard.agent.acp_engine import ACP_ENGINES, AcpEngine, create_engine
from tools.can_dashboard.agent.chat_agent import (
    KNOWN_SLASH_COMMANDS,
    ChatAgent,
    ChatQueue,
    parse_slash_command,
)
from tools.can_dashboard.agent.claude_engine import ClaudeEngine
from tools.can_dashboard.agent.cli_discovery import (
    ENGINE_BINARIES,
    ENGINE_ENV_VARS,
    augmented_path,
    resolve_engine_binary,
)
from tools.can_dashboard.agent.codex_engine import CodexEngine
from tools.can_dashboard.agent.cursor_context import (
    decode_token_details_proto,
    read_cursor_context_usage,
)
from tools.can_dashboard.agent.engine import (
    AgentEngine,
    CompactionResult,
    EngineConfig,
    EngineError,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
    ImageInput,
    McpServerEndpoint,
    is_tool_allowed_by_policy,
)
from tools.can_dashboard.agent.opencode_context import OpenCodeHttpHelper
from tools.can_dashboard.agent.selfcheck import SelfCheckReport, SelfCheckStep, run_selfcheck
from tools.can_dashboard.agent.session_store import SessionStore, default_sessions_dir
from tools.can_dashboard.agent.system_prompt import (
    BASE_SYSTEM_PROMPT,
    build_dynamic_context_snapshot,
    build_system_prompt,
)
from tools.can_dashboard.agent.types import (
    AgentEvent,
    ChatMessage,
    ChatQuestion,
    ChatQuestionOption,
    ContextUsage,
    ModelCatalog,
    ModelOption,
    ModelParameterSpec,
    QueuedMessage,
    QuestionRequest,
    QuestionResponse,
    SessionAgreement,
    SessionMetadata,
    ToolActivityRecord,
    UiAttachment,
    new_agent_id,
)

__all__ = [
    "ACP_ENGINES",
    "AcpEngine",
    "AgentEngine",
    "AgentEvent",
    "BASE_SYSTEM_PROMPT",
    "ChatAgent",
    "ChatMessage",
    "ChatQuestion",
    "ChatQuestionOption",
    "ChatQueue",
    "ClaudeEngine",
    "CodexEngine",
    "CompactionResult",
    "ContextUsage",
    "ENGINE_BINARIES",
    "ENGINE_ENV_VARS",
    "EngineConfig",
    "EngineError",
    "EngineTurnCallbacks",
    "EngineTurnRequest",
    "EngineTurnResult",
    "ImageInput",
    "KNOWN_SLASH_COMMANDS",
    "McpServerEndpoint",
    "ModelCatalog",
    "ModelOption",
    "ModelParameterSpec",
    "OpenCodeHttpHelper",
    "QuestionRequest",
    "QuestionResponse",
    "QueuedMessage",
    "SelfCheckReport",
    "SelfCheckStep",
    "SessionAgreement",
    "SessionMetadata",
    "SessionStore",
    "ToolActivityRecord",
    "UiAttachment",
    "augmented_path",
    "build_dynamic_context_snapshot",
    "build_system_prompt",
    "create_engine",
    "decode_token_details_proto",
    "default_sessions_dir",
    "is_tool_allowed_by_policy",
    "new_agent_id",
    "parse_slash_command",
    "read_cursor_context_usage",
    "resolve_engine_binary",
    "run_selfcheck",
]
